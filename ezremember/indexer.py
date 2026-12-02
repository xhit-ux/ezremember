import json
import time

from psycopg.types.json import Jsonb

from .local_model import SPEC, ModelInvalid, ModelUnavailable, chunks

WORKER_LOCK = 712480331
BATCH_SIZE = 4
BACKFILL_SIZE = 250


def active_index(db):
    return db.execute("SELECT * FROM embedding_indexes WHERE state = 'active'").fetchone()


def prepare_index(db):
    if active_index(db) is None:
        db.execute("INSERT INTO embedding_indexes (state, specification) VALUES ('active', %s)", (Jsonb(SPEC),))


def invalidate(db, message):
    db.execute("""
        UPDATE embedding_indexes SET error = %s
        WHERE state IN ('active', 'building') AND specification = %s
    """, (message, Jsonb(SPEC)))


def status(store):
    with store.connect() as db:
        indexes = db.execute("""
            SELECT i.id, i.state, i.specification, i.backfilled, i.error,
                   count(j.revision) FILTER (WHERE j.complete) AS indexed,
                   count(j.revision) FILTER (WHERE NOT j.complete) AS pending,
                   count(j.revision) FILTER (WHERE NOT j.complete AND j.error IS NOT NULL) AS retrying,
                   (SELECT count(*) FROM revisions) - count(j.revision) AS awaiting_backfill
            FROM embedding_indexes i LEFT JOIN embedding_jobs j ON i.id = j.index_id
            WHERE i.state IN ('active', 'building')
            GROUP BY i.id ORDER BY i.id
        """).fetchall()
    return {"indexes": indexes}


def rebuild(store):
    with store.connect() as db:
        store.lock(db)
        db.execute("""
            DELETE FROM embedding_indexes
            WHERE state = 'retired' OR (state = 'building' AND (error IS NOT NULL OR specification <> %s))
        """, (Jsonb(SPEC),))
        building = db.execute("SELECT id FROM embedding_indexes WHERE state = 'building'").fetchone()
        if building is None:
            building = db.execute("""
                INSERT INTO embedding_indexes (state, specification)
                VALUES ('building', %s) RETURNING id
            """, (Jsonb(SPEC),)).fetchone()
        return building


def advance(store, db):
    with db.transaction():
        store.lock(db)
        indexes = db.execute("""
            SELECT * FROM embedding_indexes
            WHERE state IN ('active', 'building') AND specification = %s AND error IS NULL
            ORDER BY id
        """, (Jsonb(SPEC),)).fetchall()
        for index in indexes:
            if not index["backfilled"]:
                backfill(db, index)
            elif index["state"] == "building":
                pending = db.execute("""
                    SELECT 1 FROM embedding_jobs WHERE index_id = %s AND NOT complete LIMIT 1
                """, (index["id"],)).fetchone()
                if pending is None:
                    db.execute("UPDATE embedding_indexes SET state = 'retired' WHERE state = 'active'")
                    db.execute("UPDATE embedding_indexes SET state = 'active' WHERE id = %s", (index["id"],))


def backfill(db, index):
    rows = db.execute("""
        SELECT id FROM revisions WHERE %s::uuid IS NULL OR id > %s
        ORDER BY id LIMIT %s
    """, (index["backfill_after"], index["backfill_after"], BACKFILL_SIZE)).fetchall()
    if rows:
        db.execute("""
            INSERT INTO embedding_jobs (index_id, revision)
            SELECT %s, unnest(%s::uuid[]) ON CONFLICT DO NOTHING
        """, (index["id"], [row["id"] for row in rows]))
    db.execute("""
        UPDATE embedding_indexes
        SET backfilled = %s, backfill_after = COALESCE(%s, backfill_after)
        WHERE id = %s
    """, (len(rows) < BACKFILL_SIZE, rows[-1]["id"] if rows else None, index["id"]))


def complete(db, job, parts, vectors):
    with db.transaction():
        updated = db.execute("""
            UPDATE embedding_jobs SET complete = true, error = NULL
            WHERE index_id = %s AND revision = %s AND NOT complete
        """, (job["index_id"], job["revision"]))
        if updated.rowcount:
            with db.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO embedding_chunks (index_id, revision, position, start_offset, end_offset, values)
                    VALUES (%s, %s, %s, %s, %s, %s::vector)
                """, [
                    (job["index_id"], job["revision"], position, start, end, json.dumps(vector))
                    for position, ((start, end, _), vector) in enumerate(zip(parts, vectors, strict=True))
                ])


def work(store, db):
    advance(store, db)
    jobs = db.execute("""
        SELECT j.index_id, j.revision, r.body
        FROM embedding_jobs j JOIN revisions r ON j.revision = r.id
        JOIN embedding_indexes i ON i.id = j.index_id
        WHERE NOT j.complete AND j.retry_at <= clock_timestamp()
          AND i.state IN ('active', 'building') AND i.specification = %s AND i.error IS NULL
        ORDER BY j.retry_at, j.revision, j.index_id LIMIT %s
    """, (Jsonb(SPEC), BATCH_SIZE)).fetchall()
    if not jobs:
        return False
    parts = [[part for part in chunks(job["body"]) if part[2].strip()] for job in jobs]
    texts = [text for items in parts for _, _, text in items]
    vectors = []
    try:
        for offset in range(0, len(texts), BATCH_SIZE):
            vectors.extend(store.model.embed(texts[offset:offset + BATCH_SIZE], timeout=60))
    except ModelInvalid as error:
        invalidate(db, str(error))
        return False
    except ModelUnavailable as error:
        with db.transaction():
            for job in jobs:
                db.execute("""
                    UPDATE embedding_jobs
                    SET attempts = attempts + 1, error = %s,
                        retry_at = clock_timestamp() + make_interval(secs => LEAST(60, 2 ^ LEAST(attempts, 6)))
                    WHERE index_id = %s AND revision = %s
                """, (str(error), job["index_id"], job["revision"]))
        return False
    offset = 0
    for job, items in zip(jobs, parts, strict=True):
        complete(db, job, items, vectors[offset:offset + len(items)])
        offset += len(items)
    return True


def run_indexer(store):
    store.initialize()
    with store.connect() as db:
        db.autocommit = True
        # PostgreSQL 在连接终止时释放锁，其他进程可以立即接续。
        while not db.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (WORKER_LOCK,)).fetchone()["acquired"]:
            time.sleep(2)
        while True:
            if not work(store, db):
                time.sleep(1)
