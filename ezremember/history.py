import hashlib
import io
import json
import sqlite3
from contextlib import closing
from itertools import islice
from pathlib import Path

import ijson
import zstandard

SQLITE_READERS = {
    "thread_history_1.sqlite": {
        "thread_turns": ("thread_id", "turn_id"),
        "thread_items": ("thread_id", "turn_id", "item_id"),
    },
    "state_5.sqlite": {
        "threads": ("id",),
        "thread_spawn_edges": ("child_thread_id",),
        "thread_attachments": ("id",),
        "projects": ("id",),
    },
    "goals_1.sqlite": {"thread_goals": ("thread_id",)},
    "opencode.db": {
        "session": ("id",),
        "message": ("session_id", "id"),
        "part": ("session_id", "message_id", "id"),
    },
}


def within(root, relative):
    path = (root / relative.replace("\\", "/")).resolve()
    if not path.is_relative_to(root):
        raise ValueError("来源位置必须在历史目录内")
    return path


def manifest(root, verify=False):
    root = Path(root).resolve()
    data = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if not verify:
        return data
    failures = []
    for entry in data["files"]:
        path = within(root, entry["path"])
        if not path.is_file():
            failures.append({"path": entry["path"], "reason": "文件不存在"})
            continue
        with path.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest().lower() != entry["sha256"].lower():
                failures.append({"path": entry["path"], "reason": "SHA-256 不一致"})
    return {"files": len(data["files"]), "failures": failures, "scope": data["scope"]}


def _sqlite(path, table, cursor, limit, session):
    tables = SQLITE_READERS.get(path.name, {})
    if table not in tables:
        raise ValueError(f"请选择可读取的表：{', '.join(tables)}")
    keys = tables[table]
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        options = [cursor]
        conditions = ["rowid > ?"]
        if session:
            column = next((name for name in ("thread_id", "session_id") if name in keys), None)
            if not column and table in {"threads", "session"}:
                column = "id"
            if not column:
                raise ValueError("这张表不支持会话筛选")
            conditions.append(f"{column} = ?")
            options.append(session)
        rows = db.execute(
            f"SELECT rowid AS source_rowid, * FROM {table} WHERE {' AND '.join(conditions)} "
            "ORDER BY rowid LIMIT ?", [*options, limit + 1],
        ).fetchall()
    return [{
        "position": row["source_rowid"],
        "locator": table + "/" + "/".join(str(row[key]) for key in keys),
        "record": {key: row[key] for key in row.keys() if key != "source_rowid"},
    } for row in rows]


def read(root, relative, *, cursor=0, limit=30, table=None, session=None):
    if not 1 <= limit <= 200 or cursor < 0:
        raise ValueError("limit 必须在 1 到 200 之间，cursor 不可小于零")
    path = within(Path(root).resolve(), relative)
    if path.suffix in {".jsonl", ".zst"}:
        rows, next_cursor = [], None
        with path.open("rb") as file:
            raw = zstandard.ZstdDecompressor().stream_reader(file, read_across_frames=True) if path.suffix == ".zst" else file
            with io.TextIOWrapper(raw, encoding="utf-8-sig") as stream:
                lines = islice(enumerate(stream, 1), cursor, None)
                for number, line in lines:
                    if not line.strip():
                        continue
                    if len(rows) == limit:
                        next_cursor = rows[-1]["position"]
                        break
                    try:
                        record = json.loads(line)
                    except (json.JSONDecodeError, ValueError) as error:
                        raise ValueError(f"{relative}:{number} JSONL 读取失败") from error
                    rows.append({"position": number, "locator": str(number), "record": record})
    elif path.suffix in {".sqlite", ".db"}:
        rows = _sqlite(path, table, cursor, limit, session)
        next_cursor = rows[limit - 1]["position"] if len(rows) > limit else None
    elif path.suffix == ".json":
        with path.open("rb") as file:
            pairs = islice(enumerate(ijson.kvitems(file, "", use_float=True), 1), cursor, cursor + limit + 1)
            rows = [{"position": number, "locator": key, "record": raw} for number, (key, raw) in pairs]
        next_cursor = rows[limit - 1]["position"] if len(rows) > limit else None
    else:
        raise ValueError("附件可通过 attach 保存，或通过原生文件工具读取")
    return {"file": relative.replace("\\", "/"), "records": rows[:limit], "next_cursor": next_cursor}
