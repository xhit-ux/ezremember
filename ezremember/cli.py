import argparse
import base64
import json
import mimetypes
import os
import sys
from functools import partial
from pathlib import Path

import httpx

from .backup import backup, restore
from .bundle import bundle_export, bundle_load
from .history import manifest, read
from .hooks import run_hook
from .indexer import rebuild, run_indexer, status
from .models import OPERATIONS
from .store import BLOB_LIMIT, Store


def call(operation, request, *, timeout=90):
    url = os.environ.get("EZREMEMBER_URL", "http://127.0.0.1:8400")
    headers = {"Authorization": "Bearer " + os.environ["EZREMEMBER_TOKEN"]}
    value = OPERATIONS[operation].model_validate(request)
    response = httpx.post(
        f"{url.rstrip('/')}/api/{operation}", headers=headers,
        json=value.model_dump(mode="json"), timeout=timeout,
    )
    if not response.is_success:
        raise ValueError(f"{response.status_code} {response.text}")
    return response.json()


def main():
    parser = argparse.ArgumentParser(prog="ezremember")
    commands = parser.add_subparsers(dest="command", required=True)
    rpc = commands.add_parser("call", help="通过 HTTP 调用与 MCP 相同的操作")
    rpc.add_argument("operation", choices=OPERATIONS)
    rpc.add_argument("input", nargs="?", default="-", help="JSON 文件路径，或以 - 从标准输入读取")
    listing = commands.add_parser("manifest", help="读取或核对本地备份清单")
    listing.add_argument("root")
    listing.add_argument("--verify", action="store_true")
    history = commands.add_parser("history", help="分页读取本地原生会话")
    history.add_argument("root")
    history.add_argument("file")
    history.add_argument("--table")
    history.add_argument("--session")
    history.add_argument("--cursor", type=int, default=0)
    history.add_argument("--limit", type=int, default=30)
    attach = commands.add_parser("attach", help="将本地文件登记为通用证据")
    attach.add_argument("file", type=Path)
    attach.add_argument("--source", required=True)
    attach.add_argument("--locator", required=True)
    attach.add_argument("--offset", type=int, default=0)
    hook = commands.add_parser("hook", help="处理 Codex 压缩事件或其他客户端的收据检查")
    hook.add_argument("--agent", choices=("codex", "claude-code", "opencode"), required=True)
    index = commands.add_parser("index", help="管理本地文本向量索引")
    index.add_argument("action", choices=("status", "rebuild", "run"))
    storage = commands.add_parser("storage", help="查看数据库、向量索引和原始证据的使用量")
    storage.add_argument("action", choices=("status",))
    bundle = commands.add_parser("bundle", help="导出或加载离线迁移包")
    bundle_actions = bundle.add_subparsers(dest="action", required=True)
    export = bundle_actions.add_parser("export")
    export.add_argument("data_dir")
    export.add_argument("backup")
    export.add_argument("destination")
    load = bundle_actions.add_parser("load")
    load.add_argument("source")
    load.add_argument("data_dir")
    for name in ("backup", "restore"):
        command = commands.add_parser(name)
        command.add_argument("path")
    args = parser.parse_args()

    if args.command == "call":
        if args.input == "-":
            request = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        else:
            request = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
        result = call(args.operation, request)
    elif args.command == "hook":
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        result = run_hook(payload, args.agent, partial(call, timeout=2) if args.agent == "codex" else call)
        sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
        return 0
    elif args.command == "manifest":
        result = manifest(args.root, args.verify)
    elif args.command == "history":
        result = read(args.root, args.file, cursor=args.cursor, limit=args.limit, table=args.table, session=args.session)
    elif args.command == "attach":
        size = args.file.stat().st_size
        if not 0 <= args.offset <= size:
            parser.error("offset 超出文件范围")
        with args.file.open("rb") as file:
            file.seek(args.offset)
            raw = file.read(BLOB_LIMIT)
        locator = f"{args.locator}@{args.offset}" if size > BLOB_LIMIT else args.locator
        media_type, _ = mimetypes.guess_type(args.file.name)
        result = call("evidence", {
            "source": args.source, "locator": locator, "kind": "attachment",
            "media_type": media_type or "application/octet-stream",
            "content_base64": base64.b64encode(raw).decode(),
            "metadata": {"name": args.file.name, "offset": args.offset, "file_size": size},
        })
        end = args.offset + len(raw)
        result["next_offset"] = end if end < size else None
    elif args.command == "bundle":
        result = bundle_export(args.data_dir, args.backup, args.destination) if args.action == "export" else (
            bundle_load(args.source, args.data_dir)
        )
    elif args.command == "index":
        store = Store.from_env()
        if store.model is None:
            parser.error("需要设置 EZREMEMBER_EMBEDDING_URL")
        if args.action == "run":
            run_indexer(store)
        if args.action == "rebuild":
            store.initialize()
        result = (status if args.action == "status" else rebuild)(store)
    elif args.command == "storage":
        result = Store.from_env().storage_status()
    else:
        result = (backup if args.command == "backup" else restore)(Store.from_env(), args.path)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if args.command == "manifest" and args.verify and result["failures"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
