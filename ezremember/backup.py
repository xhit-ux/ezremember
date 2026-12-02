import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import psycopg

from .store import LOCK


def file_digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def pg_command(database, command, *arguments):
    result = subprocess.run([command, "--dbname", database, *arguments], check=False)
    if result.returncode:
        raise RuntimeError(f"{command} 退出，状态码 {result.returncode}")


def backup(store, dest):
    dest = Path(dest).resolve()
    dest.mkdir()
    objects = dest / "objects"
    objects.mkdir()
    database = dest / "postgres.dump"
    with store.connect() as db:
        store.lock(db)
        objects_in_db = db.execute("SELECT DISTINCT digest FROM evidence ORDER BY digest").fetchall()
        pg_command(store.dsn or db.info.dbname, "pg_dump", "--format=custom", "--no-owner", "--no-acl",
                   "--file", str(database))
        checksums = [file_digest(database)]
        for row in objects_in_db:
            sha = row["digest"]
            target = objects / sha
            shutil.copyfile(store.blobs / sha, target)
            if file_digest(target) != sha:
                raise ValueError(f"证据校验失败：{sha}")
            checksums.append(sha)
        (dest / "manifest.json").write_text(json.dumps({
            "format": 1, "database": checksums[0], "objects": checksums[1:],
        }, indent=2), encoding="utf-8")
    return {"objects": len(objects_in_db), "path": str(dest)}


def validate_backup(source):
    source = Path(source).resolve()
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    database = source / "postgres.dump"
    if manifest["format"] != 1 or file_digest(database) != manifest["database"]:
        raise ValueError("备份版本或 PostgreSQL 文件校验失败")
    for sha in manifest["objects"]:
        if len(sha) != 64 or any(character not in "0123456789abcdef" for character in sha):
            raise ValueError("备份对象名称无效")
        if file_digest(source / "objects" / sha) != sha:
            raise ValueError(f"证据校验失败：{sha}")
    return manifest


def restore(store, source):
    source = Path(source).resolve()
    manifest = validate_backup(source)
    database = source / "postgres.dump"
    store.blobs.mkdir(parents=True, exist_ok=True)
    with store.connect() as db:
        store.lock(db)
        tables = db.execute("""
            SELECT tablename FROM pg_tables WHERE schemaname = 'public'
        """).fetchall()
        if tables:
            raise ValueError("请在尚未启动记忆服务的空 PostgreSQL 数据库恢复")
        for sha in manifest["objects"]:
            shutil.copyfile(source / "objects" / sha, store.blobs / sha)
        pg_command(store.dsn or db.info.dbname, "pg_restore", "--single-transaction", "--exit-on-error",
                   "--no-owner", "--no-acl", str(database))
    # 恢复前验证全部文件，恢复后核对数据库实际引用。
    with store.connect() as db:
        rows = db.execute("SELECT DISTINCT digest FROM evidence").fetchall()
        if {row["digest"] for row in rows} != set(manifest["objects"]):
            raise ValueError("备份清单与数据库引用不一致")
    return {"objects": len(manifest["objects"]), "path": str(source)}
