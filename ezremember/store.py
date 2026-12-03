import base64
import hashlib
import json
import os
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .indexer import active_index, invalidate, prepare_index
from .lexical import backfill_search, index_revision, initialize_lexical, normalized, search_terms
from .local_model import QUERY_MAX_DISTANCE, SPEC, LocalModel, ModelInvalid, ModelUnavailable
from .models import Abandon, Branch, Evidence, Item, ListMemories, Merge, ReadEvidence, Receipt, Retract, Search, Turn
from .ranking import rrf

LOCK = 712480330
BLOB_LIMIT = 8 * 1024 * 1024


class Error(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def digest(content):
    return hashlib.sha256(content).hexdigest()


def fingerprint(model):
    value = json.dumps(model.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    return digest(value.encode())


def now():
    return datetime.now(UTC)


def require(row, message):
    if row is None:
        raise Error(404, message)
    return row


class Store:
    def __init__(self, data_dir, dsn="", model_url=None):
        self.root = Path(data_dir).resolve()
        self.dsn = dsn
        self.model = LocalModel(model_url) if model_url else None

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("EZREMEMBER_DATA_DIR", ".ezremember/data/memory"),
                   os.environ.get("EZREMEMBER_DSN", ""), os.environ.get("EZREMEMBER_EMBEDDING_URL"))

    @property
    def blobs(self):
        return self.root / "objects"

    def connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def initialize(self):
        self.blobs.mkdir(parents=True, exist_ok=True)
        initialize_lexical(self.root)
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self.connect() as db:
            self.lock(db)
            db.execute(schema)
            db.execute(Path(__file__).with_name("lexical_schema.sql").read_text(encoding="utf-8"))
            backfill_search(db)
            if db.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'").fetchone():
                db.execute("CREATE EXTENSION IF NOT EXISTS vector")
                db.execute(Path(__file__).with_name("vector_schema.sql").read_text(encoding="utf-8"))
                if self.model:
                    prepare_index(db)
            elif self.model:
                raise ValueError("本地文本向量化需要 PostgreSQL 安装 pgvector")

    @staticmethod
    def lock(db):
        db.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))

    @staticmethod
    def vector_available(db):
        return db.execute("SELECT to_regclass('embeddings') AS table_name").fetchone()["table_name"]

    def branch(self, value: Branch):
        with self.connect() as db:
            self.lock(db)
            return self._branch(db, value)

    @staticmethod
    def _branch(db, value):
        row = db.execute("""
            INSERT INTO branches (id, branch_key, label, predecessor) VALUES (%s, %s, %s, %s)
            ON CONFLICT (branch_key) DO NOTHING RETURNING *
        """, (uuid4(), value.key, value.label, value.predecessor)).fetchone()
        if row is None:
            row = db.execute("SELECT * FROM branches WHERE branch_key = %s", (value.key,)).fetchone()
            if row["predecessor"] != value.predecessor:
                raise Error(409, "分支标识已存在，前序分支不同")
        return row

    def evidence(self, value: Evidence):
        if (value.text is None) == (value.content_base64 is None):
            raise Error(422, "需要提供 text 或 content_base64")
        if value.text is not None:
            content = value.text.encode()
        else:
            try:
                content = base64.b64decode(value.content_base64, validate=True)
            except ValueError as error:
                raise Error(422, "证据内容不是有效的 Base64") from error
        if len(content) > BLOB_LIMIT:
            raise Error(413, "单个证据超过 8 MiB，请按来源位置分段")
        sha = digest(content)
        identity = digest(json.dumps([value.source, value.locator], ensure_ascii=False).encode())
        with self.connect() as db:
            self.lock(db)
            row = db.execute("SELECT * FROM evidence WHERE id = %s", (identity,)).fetchone()
            if row is not None:
                if row["digest"] != sha:
                    raise Error(409, "该证据位置已有不同内容，请使用包含修订标识的位置")
                return row
            path = self.blobs / sha
            if not path.exists():
                staging = self.root / f".object-{uuid4().hex}"
                with staging.open("xb") as file:
                    file.write(content)
                    file.flush()
                    os.fsync(file.fileno())
                staging.replace(path)
            return db.execute("""
                INSERT INTO evidence (id, source, locator, kind, media_type, event_at, metadata, digest, size)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *
            """, (
                identity, value.source, value.locator, value.kind, value.media_type, value.event_at,
                Jsonb(value.metadata), sha, len(content),
            )).fetchone()

    def read_evidence(self, value: ReadEvidence):
        with self.connect() as db:
            row = require(db.execute(
                "SELECT * FROM evidence WHERE id = %s", (value.id,),
            ).fetchone(), "证据不存在")
        data = (self.blobs / row["digest"]).read_bytes()
        if digest(data) != row["digest"]:
            raise Error(500, "证据校验失败")
        if value.binary:
            part = data[value.offset:value.offset + value.max_chars]
            row["content_base64"] = base64.b64encode(part).decode()
            length = len(data)
        elif row["media_type"].startswith("text/") or row["media_type"] == "application/json":
            decoded = data.decode("utf-8")
            part = decoded[value.offset:value.offset + value.max_chars]
            row["text"] = part
            length = len(decoded)
        else:
            row["next_offset"] = None
            return row
        next_offset = value.offset + len(part)
        row["next_offset"] = next_offset if next_offset < length else None
        return row

    @staticmethod
    def _receipt(db, value):
        return db.execute("""
            SELECT fingerprint, result FROM receipts
            WHERE branch = %s AND agent = %s AND session_id = %s AND turn_id = %s
        """, (value.branch, value.agent, value.session_id, value.turn_id)).fetchone()

    def receipt(self, value: Receipt):
        with self.connect() as db:
            if value.branch:
                row = self._receipt(db, value)
            else:
                row = db.execute("""
                    SELECT result FROM receipts WHERE agent = %s AND session_id = %s AND turn_id = %s
                    ORDER BY (result->>'status' = 'submitted') DESC, id LIMIT 1
                """, (value.agent, value.session_id, value.turn_id)).fetchone()
            return row["result"] if row else {"status": "missing"}

    def turn(self, value: Turn):
        with self.connect() as db:
            self.lock(db)
            checksum = fingerprint(value)
            existing = self._retry(db, value, checksum)
            if existing is not None:
                return existing
            return self._submit(db, value, checksum, value.items)

    def retract(self, value: Retract):
        with self.connect() as db:
            self.lock(db)
            checksum = fingerprint(value)
            existing = self._retry(db, value, checksum)
            if existing is not None:
                return existing
            head = self._head(db, value.memory_id, value.branch)
            if head is None or head["id"] != value.expected_revision:
                latest = head["id"] if head else None
                raise Error(409, f"记忆版本冲突，最新版本为 {latest}")
            if head["status"] == "retracted":
                raise Error(409, "当前版本已经撤回")
            item = Item(
                memory_id=value.memory_id, expected_revision=value.expected_revision, status="retracted",
                body=head["body"], kind=head["kind"], contexts=head["contexts"],
                reason=value.reason, evidence_ids=value.evidence_ids,
            )
            return self._submit(db, value, checksum, [item])

    def _retry(self, db, value, checksum):
        existing = self._receipt(db, value)
        if existing is not None:
            if existing["fingerprint"] != checksum:
                raise Error(409, "该轮次已提交不同内容，请使用单独的修订轮次")
            return existing["result"]
        return None

    def _submit(self, db, value, checksum, items):
        self._active_branch(db, value.branch)
        identity = uuid4()
        result = {"id": str(identity), "status": "submitted" if items else "no_changes"}
        db.execute("""
            INSERT INTO receipts (id, branch, agent, session_id, turn_id, fingerprint, result)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (identity, value.branch, value.agent, value.session_id, value.turn_id, checksum, Jsonb(result)))
        result["revisions"] = [self._revision(db, value.branch, identity, item) for item in items]
        db.execute("UPDATE receipts SET result = %s WHERE id = %s", (Jsonb(result), identity))
        return result

    @staticmethod
    def _active_branch(db, branch):
        row = require(db.execute("SELECT * FROM branches WHERE id = %s", (branch,)).fetchone(), "分支不存在")
        if row["abandoned_at"]:
            raise Error(409, "该分支已经结束")
        return row

    @staticmethod
    def _head(db, memory, branch=None):
        return db.execute("""
            SELECT * FROM revisions
            WHERE memory_id = %s AND (published_at IS NOT NULL OR branch = %s)
            ORDER BY recorded_at DESC, id DESC LIMIT 1
        """, (memory, branch)).fetchone()

    def _revision(self, db, branch, receipt, item: Item):
        evidence_ids = sorted(set(item.evidence_ids))
        count = db.execute("SELECT count(*) AS n FROM evidence WHERE id = ANY(%s)", (evidence_ids,)).fetchone()
        if count["n"] != len(evidence_ids):
            raise Error(422, "存在未登记的证据引用")
        memory = None
        if item.memory_id:
            memory = require(db.execute(
                "SELECT * FROM memories WHERE id = %s", (item.memory_id,),
            ).fetchone(), "记忆条目不存在")
            if (item.scope is not None and item.scope != memory["scope"]) or (
                item.decision_key is not None and item.decision_key != memory["decision_key"]
            ):
                raise Error(422, "记忆的范围和事项标识与原条目不同")
        elif item.decision_key:
            memory = db.execute(
                "SELECT * FROM memories WHERE scope = %s AND decision_key = %s",
                (item.scope or "personal", item.decision_key),
            ).fetchone()
        memory_id = memory["id"] if memory else uuid4()
        head = self._head(db, memory_id, branch) if memory else None
        if item.expected_revision != (head["id"] if head else None):
            latest = head["id"] if head else None
            raise Error(409, f"记忆版本冲突，最新版本为 {latest}")
        if memory is None:
            db.execute("INSERT INTO memories VALUES (%s, %s, %s)", (
                memory_id, item.scope or "personal", item.decision_key,
            ))
        identity = uuid4()
        db.execute("""
            INSERT INTO revisions (
                id, memory_id, branch, previous, receipt, body, kind, status,
                contexts, evidence_ids, reason, effective_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (
            identity, memory_id, branch, item.expected_revision, receipt, item.body, item.kind, item.status,
            sorted(set(item.contexts)), evidence_ids, item.reason, item.effective_at or now(),
        ))
        index_revision(db, identity, item.body, item.contexts, memory["decision_key"] if memory else item.decision_key)
        if item.embedding:
            if not self.vector_available(db):
                raise Error(422, "当前 PostgreSQL 未启用 pgvector")
            db.execute("INSERT INTO embeddings VALUES (%s, %s, %s::vector)", (
                identity, item.embedding.model, json.dumps(item.embedding.values),
            ))
        return {"id": str(identity), "memory_id": str(memory_id)}

    def merge(self, value: Merge):
        with self.connect() as db:
            self.lock(db)
            self._active_branch(db, value.branch)
            pending = db.execute("""
                SELECT * FROM revisions WHERE id = ANY(%s) AND branch = %s ORDER BY recorded_at, id
            """, (value.revisions, value.branch)).fetchall()
            if len(pending) != len(set(value.revisions)):
                raise Error(422, "所选版本必须属于当前分支")
            published = now()
            for row in pending:
                if row["published_at"]:
                    continue
                head = self._head(db, row["memory_id"])
                if row["previous"] != (head["id"] if head else None):
                    latest = head["id"] if head else None
                    raise Error(409, f"主记忆已有其他修改，最新版本为 {latest}")
                db.execute("UPDATE revisions SET published_at = %s WHERE id = %s", (published, row["id"]))
            return {"published": [row["id"] for row in pending]}

    def abandon(self, value: Abandon):
        with self.connect() as db:
            self.lock(db)
            branch = require(db.execute(
                "SELECT * FROM branches WHERE id = %s", (value.branch,),
            ).fetchone(), "分支不存在")
            require(db.execute("SELECT 1 FROM evidence WHERE id = %s", (value.evidence_id,)).fetchone(), "证据不存在")
            if branch["abandoned_at"]:
                if (branch["reason"], branch["reason_source"]) != (value.reason, value.evidence_id):
                    raise Error(409, "该分支已有不同的结束记录")
                lesson_id = db.execute("""
                    SELECT id FROM revisions WHERE branch = %s AND kind = 'abandonment'
                    ORDER BY recorded_at DESC LIMIT 1
                """, (value.branch,)).fetchone()["id"]
            else:
                ended = now()
                db.execute("""
                    UPDATE branches SET abandoned_at = %s, reason = %s, reason_source = %s WHERE id = %s
                """, (ended, value.reason, value.evidence_id, value.branch))
                contexts = db.execute("""
                    SELECT DISTINCT unnest(contexts) AS context FROM revisions WHERE branch = %s LIMIT 40
                """, (value.branch,)).fetchall()
                lesson = Item(
                    body=value.reason, kind="abandonment", status="historical",
                    contexts=[row["context"] for row in contexts], evidence_ids=[value.evidence_id],
                )
                lesson_id = self._revision(db, value.branch, None, lesson)["id"]
                db.execute("UPDATE revisions SET published_at = %s WHERE id = %s", (ended, lesson_id))
            successor = None
            if value.successor:
                successor = self._branch(db, value.successor.model_copy(update={"predecessor": value.branch}))
            return {"branch": value.branch, "lesson_revision": lesson_id, "successor": successor}

    def query_embedding(self, query):
        if self.model is None:
            return None, "本地模型服务未配置"
        with self.connect() as db:
            index = active_index(db)
        if not index or index["specification"] != SPEC:
            return None, "本地向量索引配置尚未启用"
        if index["error"]:
            return None, index["error"]
        try:
            return self.model.query(query), None
        except ModelInvalid as error:
            with self.connect() as db:
                invalidate(db, str(error))
            return None, str(error)
        except ModelUnavailable as error:
            return None, str(error)

    def search(self, value: Search):
        query = value.query
        phrase = normalized(query)
        pattern = phrase.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        instant = now()
        values = {
            "branch": value.branch, "scope": value.scope or "personal", "broader": value.broader,
            "as_of": value.as_of or instant, "known": value.known_at or instant, "contexts": value.contexts,
            "phrase": phrase, "pattern": "%" + pattern + "%", "terms": search_terms(query),
            "history": value.mode == "history", "limit_history_as_of": value.as_of is not None, "predecessor": None,
            "candidate_limit": value.limit * 4, "max_distance": QUERY_MAX_DISTANCE,
        }
        vector, reason = None, None
        if value.retrieval in ("hybrid", "semantic") and value.embedding is None:
            vector, reason = self.query_embedding(query)
            if reason and value.retrieval == "semantic":
                raise Error(503, reason)
        lexical = value.retrieval != "semantic"
        semantic = False
        pending = None
        lists = []
        with self.connect() as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            if value.branch:
                branch = require(db.execute("SELECT * FROM branches WHERE id = %s", (value.branch,)).fetchone(), "分支不存在")
                values["predecessor"] = branch["predecessor"]
            if lexical:
                lists.append(db.execute(SEARCH_CTE + TEXT_SEARCH, values).fetchall())
                if value.retrieval == "auto" and value.embedding is None:
                    if not any(row["exact_field"] for row in lists[0]):
                        vector, reason = self.query_embedding(query)
            if value.embedding and value.retrieval != "lexical":
                if not self.vector_available(db):
                    raise Error(422, "当前 PostgreSQL 未启用 pgvector")
                supplied = value.embedding
                values.update(model=supplied.model, vector=json.dumps(supplied.values), dimensions=len(supplied.values))
                lists.append(db.execute(SEARCH_CTE + VECTOR_SEARCH, values).fetchall())
                semantic = True
            elif self.model:
                index = active_index(db)
                if index:
                    pending = not index["backfilled"] or db.execute("""
                        SELECT EXISTS (
                            SELECT 1 FROM embedding_jobs WHERE index_id = %s AND NOT complete
                        ) AS pending
                    """, (index["id"],)).fetchone()["pending"]
                if vector is not None:
                    if not index or index["error"] or index["specification"] != SPEC:
                        reason = "本地向量索引配置已停用"
                        if value.retrieval == "semantic":
                            raise Error(503, reason)
                    else:
                        values.update(index_id=index["id"], vector=json.dumps(vector))
                        neighbors = db.execute(SEARCH_CTE + LOCAL_VECTOR_SEARCH, values).fetchall()
                        lists.append([row for row in neighbors if row["distance"] <= values["max_distance"]])
                        semantic = True
        primary = ranked_revisions(lists, unmerged=False)
        clues = ranked_revisions(lists, unmerged=True)
        selected = [row for pair in zip_longest(primary, clues) for row in pair if row is not None][:value.limit]
        rendered = render_revisions(selected, value.max_chars)
        method = ("hybrid" if lexical else "semantic") if semantic else "lexical"
        return {
            "results": [item for row, item in zip(selected, rendered, strict=True) if not row["unmerged"]],
            "related_unmerged": [item for row, item in zip(selected, rendered, strict=True) if row["unmerged"]],
            "suggest_broader": not value.broader and len(rendered) < 2,
            "retrieval": method, "index_pending": pending, "degraded_reason": reason,
        }

    def list_memories(self, value: ListMemories):
        params = value.model_dump()
        cursor = params.pop("cursor")
        params.update(cursor_at=cursor["recorded_at"] if cursor else None, cursor_id=cursor["id"] if cursor else None)
        params["limit"] += 1
        with self.connect() as db:
            rows = db.execute(LIST_MEMORIES, params).fetchall()
        page = rows[:value.limit]
        next_cursor = {key: page[-1][key] for key in ("recorded_at", "id")} if len(rows) > value.limit else None
        return {"results": render_revisions(page, value.max_chars, excerpt_chars=300), "next_cursor": next_cursor}

    def storage_status(self):
        with self.connect() as db:
            self.lock(db)
            report = db.execute("""
                SELECT pg_database_size(current_database()) AS database_bytes,
                       count(*) AS evidence_count, count(DISTINCT digest) AS referenced_objects
                FROM evidence
            """).fetchone()
            report.update(db.execute("""
                SELECT COALESCE(sum(pg_table_size(oid)), 0)::bigint AS vector_table_bytes,
                       COALESCE(sum(pg_indexes_size(oid)), 0)::bigint AS vector_index_bytes
                FROM pg_class WHERE oid IN (
                    to_regclass('embeddings'), to_regclass('embedding_chunks'),
                    to_regclass('embedding_jobs'), to_regclass('embedding_indexes')
                )
            """).fetchone())
            sizes = [path.stat().st_size for path in self.blobs.iterdir() if path.is_file()]
            return report | {"object_files": len(sizes), "object_bytes": sum(sizes)}


def ranked_revisions(lists, *, unmerged):
    rows_by_id = {}
    rankings = []
    for rows in lists:
        ranking = []
        for row in rows:
            if row["unmerged"] == unmerged:
                key = str(row["id"])
                ranking.append(key)
                rows_by_id[key] = rows_by_id.get(key, {}) | row
        rankings.append(ranking)
    ids, _ = rrf(rankings, rank_const=60)
    ids.sort(key=lambda key: (-rows_by_id[key].get("exact_field", 0), not rows_by_id[key]["in_context"]))
    return [rows_by_id[key] for key in ids]


def render_revisions(rows, max_chars, *, excerpt_chars=None):
    fields = ("id", "memory_id", "previous", "branch", "kind", "status", "scope", "decision_key",
              "contexts", "evidence_ids", "effective_at", "recorded_at", "published_at", "abandoned_at")
    output = []
    left = max_chars
    for index, row in enumerate(rows):
        budget = left // (len(rows) - index)
        if excerpt_chars is not None:
            budget = min(budget, excerpt_chars)
        reason = row["reason"]
        shown_reason = reason[:budget // 2] if reason is not None else None
        body = row["body"][:budget - len(shown_reason or "")]
        left -= len(body) + len(shown_reason or "")
        item = {field: row[field] for field in fields}
        if row.get("unmerged") or excerpt_chars is not None:
            item["branch_label"] = row["branch_label"]
        for field in ("matched_fields", "matched_terms", "distance"):
            if field in row:
                item[field] = row[field]
        output.append(item | {
            "body": body, "reason": shown_reason,
            "truncated": len(body) < len(row["body"]) or shown_reason != reason,
        })
    return output


SEARCH_CTE = """
WITH scoped AS (
    SELECT r.*, m.scope, m.decision_key, b.abandoned_at, b.label AS branch_label,
           (r.published_at <= %(known)s) IS TRUE AS published_visible,
           (r.branch = %(branch)s OR r.branch = %(predecessor)s OR r.contexts && %(contexts)s) IS TRUE AS in_context
    FROM revisions r JOIN memories m ON m.id = r.memory_id JOIN branches b ON b.id = r.branch
    WHERE r.recorded_at <= %(known)s
      AND (m.scope IN ('personal', %(scope)s) OR %(broader)s)
      AND (r.effective_at <= %(as_of)s OR (%(history)s AND NOT %(limit_history_as_of)s))
      AND (%(history)s OR r.status <> 'draft')
), visibility AS (
    SELECT *,
           (published_visible OR (%(history)s AND %(broader)s) OR (branch = %(branch)s AND (
               %(history)s OR decision_key IS NULL OR NOT bool_or(published_visible) OVER (PARTITION BY memory_id)
           ))) IS TRUE AS primary_visible
    FROM scoped
), primary_versions AS (
    SELECT *, max(recorded_at) FILTER (WHERE status = 'retracted') OVER (PARTITION BY memory_id) AS withdrawn_at
    FROM visibility WHERE primary_visible AND (
        %(history)s OR status <> 'working' OR
        (branch = %(branch)s AND (abandoned_at IS NULL OR abandoned_at > LEAST(%(known)s, %(as_of)s)))
    )
), primary_latest AS (
    SELECT DISTINCT ON (memory_id) * FROM primary_versions
    WHERE withdrawn_at IS NULL OR recorded_at >= withdrawn_at
    ORDER BY memory_id, effective_at DESC, recorded_at DESC, id DESC
), branch_versions AS (
    SELECT *, max(recorded_at) FILTER (WHERE status = 'retracted')
               OVER (PARTITION BY memory_id, branch) AS withdrawn_at
    FROM visibility WHERE NOT %(history)s
), branch_latest AS (
    SELECT DISTINCT ON (memory_id, branch) * FROM branch_versions
    WHERE withdrawn_at IS NULL OR recorded_at >= withdrawn_at
    ORDER BY memory_id, branch, effective_at DESC, recorded_at DESC, id DESC
), visible AS (
    SELECT *, false AS unmerged FROM primary_versions WHERE %(history)s
    UNION ALL
    SELECT *, false AS unmerged FROM primary_latest
    WHERE NOT %(history)s AND (status IN ('active', 'working') OR
          (status = 'historical' AND (in_context OR %(broader)s)))
    UNION ALL
    SELECT *, true AS unmerged FROM branch_latest
    WHERE NOT primary_visible AND (
        status IN ('active', 'historical') OR
        (status = 'working' AND (abandoned_at IS NULL OR abandoned_at > LEAST(%(known)s, %(as_of)s)))
    )
), candidates AS (
    SELECT * FROM visible
    WHERE %(broader)s OR in_context OR cardinality(contexts) = 0 OR cardinality(%(contexts)s::text[]) = 0
)
"""

TEXT_SEARCH = """
, matches AS (
    SELECT f.revision,
           max(CASE WHEN f.content = %(phrase)s AND f.field = 'decision_key' THEN 2
                    WHEN f.content = %(phrase)s AND f.field = 'contexts' THEN 1 ELSE 0 END) AS exact_field,
           bool_or(f.content LIKE %(pattern)s) AS phrase_match,
           max(CASE f.field WHEN 'decision_key' THEN 3 WHEN 'contexts' THEN 2 ELSE 1 END) AS field_weight,
           count(DISTINCT term) AS coverage,
           array_agg(DISTINCT f.field ORDER BY f.field) AS matched_fields,
           (array_agg(DISTINCT term ORDER BY term) FILTER (WHERE term IS NOT NULL))[1:12] AS matched_terms
    FROM revision_search_fields f JOIN candidates c ON c.id = f.revision
    LEFT JOIN LATERAL (
        SELECT term FROM unnest(%(terms)s::text[]) AS term WHERE term = ANY(f.terms)
    ) AS hits ON true
    WHERE f.terms && %(terms)s::text[] OR f.content LIKE %(pattern)s
    GROUP BY f.revision
), ranked AS (
    SELECT c.*, m.exact_field, m.matched_fields, COALESCE(m.matched_terms, ARRAY[]::text[]) AS matched_terms,
           row_number() OVER (PARTITION BY c.unmerged ORDER BY m.exact_field DESC, c.in_context DESC,
               m.phrase_match DESC, m.coverage DESC, m.field_weight DESC, c.effective_at DESC, c.id) AS rank
    FROM candidates c JOIN matches m ON m.revision = c.id
)
SELECT * FROM ranked WHERE rank <= %(candidate_limit)s ORDER BY unmerged, rank
"""

VECTOR_SEARCH = """
, ranked AS (
    SELECT candidates.*, row_number() OVER (PARTITION BY unmerged ORDER BY in_context DESC,
        CASE WHEN vector_dims(e.values) = %(dimensions)s THEN e.values <=> %(vector)s::vector END,
        candidates.id) AS rank
    FROM candidates JOIN embeddings e ON e.revision = candidates.id
    WHERE e.model = %(model)s AND vector_dims(e.values) = %(dimensions)s
)
SELECT * FROM ranked WHERE rank <= %(candidate_limit)s ORDER BY unmerged, rank
"""

LOCAL_VECTOR_SEARCH = """
, ranked AS (
    SELECT candidates.*, score.distance,
           row_number() OVER (PARTITION BY unmerged ORDER BY score.distance, candidates.id) AS rank
    FROM candidates
    JOIN LATERAL (
        SELECT min(e.values <=> %(vector)s::vector) AS distance
        FROM embedding_chunks e
        WHERE e.index_id = %(index_id)s AND e.revision = candidates.id
    ) score ON score.distance IS NOT NULL
)
SELECT * FROM ranked WHERE rank <= %(candidate_limit)s ORDER BY unmerged, rank
"""

LIST_MEMORIES = """
SELECT r.*, m.scope, m.decision_key, b.abandoned_at, b.label AS branch_label
FROM revisions r JOIN memories m ON m.id = r.memory_id JOIN branches b ON b.id = r.branch
WHERE (%(scope)s::text IS NULL OR m.scope = %(scope)s)
  AND (cardinality(%(contexts)s::text[]) = 0 OR r.contexts @> %(contexts)s::text[])
  AND (%(branch)s::uuid IS NULL OR r.branch = %(branch)s)
  AND (%(status)s::text IS NULL OR r.status = %(status)s)
  AND (%(published)s::boolean IS NULL OR (r.published_at IS NOT NULL) = %(published)s)
  AND (%(recorded_from)s::timestamptz IS NULL OR r.recorded_at >= %(recorded_from)s)
  AND (%(recorded_before)s::timestamptz IS NULL OR r.recorded_at < %(recorded_before)s)
  AND (%(cursor_at)s::timestamptz IS NULL OR (r.recorded_at, r.id) < (%(cursor_at)s, %(cursor_id)s))
ORDER BY r.recorded_at DESC, r.id DESC
LIMIT %(limit)s
"""
