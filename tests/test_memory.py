import asyncio
import os
import shutil
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from psycopg import sql
from psycopg.conninfo import make_conninfo

from ezremember.backup import backup, restore
from ezremember.hooks import run_hook
from ezremember.server import create_app
from ezremember.store import Store

TOKEN = "test-local-ezremember-memory-token"


@pytest.fixture
def runtime(monkeypatch):
    admin = os.environ.get("EZREMEMBER_TEST_DSN")
    if not admin:
        pytest.skip("设置 EZREMEMBER_TEST_DSN 后运行真实 PostgreSQL 测试")
    name = "memory_test_" + uuid4().hex
    root = Path(".ezremember/tests") / name
    root.mkdir(parents=True)
    with psycopg.connect(admin, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = make_conninfo(admin, dbname=name)
    monkeypatch.setenv("EZREMEMBER_TOKEN", TOKEN)
    monkeypatch.setenv("EZREMEMBER_DSN", dsn)
    monkeypatch.setenv("EZREMEMBER_DATA_DIR", str(root / "host_a"))
    try:
        yield admin, dsn, root
    finally:
        with psycopg.connect(admin, autocommit=True) as db:
            db.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
        assert root.resolve().is_relative_to(Path(".ezremember/tests").resolve())
        shutil.rmtree(root)


def invoke(client, operation, **value):
    result = client.post(f"/api/{operation}", json=value)
    assert result.is_success, result.text
    return result.json()


def record(client, branch, index, text, **fields):
    source = invoke(client, "evidence", source="chat:original", locator=f"msg:{index}", text=text)
    payload = {
        "branch": branch, "agent": "codex", "session_id": "chat-1", "turn_id": str(index),
        "items": [{"body": text, "status": "active", "evidence_ids": [source["id"]], **fields}],
    }
    return payload, source["id"]


def test_general_memory_gate_history_and_restore(runtime):
    admin, dsn, root = runtime
    with TestClient(create_app(), headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        branch = invoke(client, "branch", key="chat:original", label="随手想法")["id"]
        assert invoke(client, "search", query="潮汐")["results"] == []
        assert client.post("/api/search", headers={"Authorization": "Bearer invalid"}, json={"query": "潮汐"}).status_code == 401
        receipt = {"branch": branch, "agent": "codex", "session_id": "chat-1", "turn_id": "absent"}
        assert invoke(client, "receipt", **receipt)["status"] == "missing"
        assert invoke(client, "turn", **receipt)["status"] == "no_changes"
        assert invoke(client, "receipt", **receipt)["status"] == "no_changes"
        payload, evidence = record(
            client, branch, 1, "用旧收音机记录潮汐和雨声",
            contexts=["idea:sound"], effective_at="2026-01-01T12:00:00Z",
        )
        original = invoke(client, "turn", **payload)
        assert original == invoke(client, "turn", **payload)
        first = original["revisions"][0]
        assert invoke(client, "search", query="潮汐")["results"] == []
        assert invoke(client, "search", query="潮汐", branch=branch)["results"][0]["id"] == first["id"]
        invoke(client, "merge", branch=branch, revisions=[first["id"]])
        assert invoke(client, "search", query="潮汐", contexts=["other"])["results"] == []
        hit = invoke(client, "search", query="潮汐", contexts=["other"], broader=True)["results"][0]
        assert hit["evidence_ids"] == [evidence]
        excerpt = invoke(client, "read_evidence", id=evidence, max_chars=4)
        assert excerpt["text"] == "用旧收音" and excerpt["next_offset"] == 4
        update, _ = record(
            client, branch, 2, "现在使用手机记录潮汐", memory_id=first["memory_id"],
            expected_revision=first["id"], contexts=["idea:sound"], effective_at="2026-02-01T12:00:00Z",
        )
        newer = invoke(client, "turn", **update)["revisions"][0]
        invoke(client, "merge", branch=branch, revisions=[newer["id"]])
        assert invoke(client, "search", query="潮汐", as_of="2026-01-15T00:00:00Z")["results"][0]["id"] == first["id"]
        assert invoke(client, "search", query="潮汐")["results"][0]["id"] == newer["id"]
    source = Store(root / "host_a", dsn)
    backup(source, root / "bundle")
    restored = "memory_test_" + uuid4().hex
    with psycopg.connect(admin, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(restored)))
    try:
        target = Store(root / "host_b", make_conninfo(admin, dbname=restored))
        restore(target, root / "bundle")
        with pytest.MonkeyPatch.context() as env:
            env.setenv("EZREMEMBER_DSN", target.dsn)
            env.setenv("EZREMEMBER_DATA_DIR", str(target.root))
            with TestClient(create_app(), headers={"Authorization": f"Bearer {TOKEN}"}) as client:
                assert invoke(client, "search", query="潮汐")["results"][0]["id"] == newer["id"]
                assert invoke(client, "read_evidence", id=evidence)["text"] == "用旧收音机记录潮汐和雨声"
    finally:
        with psycopg.connect(admin, autocommit=True) as db:
            db.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(restored)))


def test_concurrent_merge_and_abandoned_history(runtime):
    with TestClient(create_app(), headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        first = invoke(client, "branch", key="one", label="第一次尝试")["id"]
        second = invoke(client, "branch", key="two", label="其他 Agent")["id"]
        left, _ = record(client, first, 1, "使用 PostgreSQL", scope="project:ezremember", decision_key="storage.primary")
        right, _ = record(client, second, 2, "曾考虑使用 SQLite", scope="project:ezremember", decision_key="storage.primary")
        with ThreadPoolExecutor(max_workers=2) as pool:
            copies = list(pool.map(lambda _: invoke(client, "turn", **left), range(2)))
        assert copies[0] == copies[1]
        a = copies[0]["revisions"][0]["id"]
        b = invoke(client, "turn", **right)["revisions"][0]["id"]
        invoke(client, "merge", branch=first, revisions=[a])
        conflicting = client.post("/api/merge", json={"branch": second, "revisions": [b]})
        assert conflicting.status_code == 409
        assert invoke(client, "search", query="storage.primary", scope="project:ezremember")["results"][0]["id"] == a
        assert invoke(client, "search", query="SQLite", scope="project:ezremember", mode="history", broader=True)["results"][0]["id"] == b
        todo, why = record(client, first, 3, "原尝试的临时修改计划", status="working", contexts=["topic:trial"])
        invoke(client, "turn", **todo)
        ended = invoke(client, "abandon", branch=first, evidence_id=why, reason="范围扩大，停止原尝试",
                       successor={"key": "restart", "label": "重新开始"})
        assert invoke(client, "search", query="临时修改", branch=first)["results"] == []
        assert invoke(client, "search", query="临时修改", mode="history", branch=first)["results"]
        lesson = invoke(client, "search", query="范围扩大", branch=ended["successor"]["id"])["results"][0]
        assert lesson["id"] == ended["lesson_revision"]


def test_mcp_transport(runtime):
    server = uvicorn.Server(uvicorn.Config(create_app(), log_level="error"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()

        async def exercise():
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}) as http:
                for _ in range(120):
                    if server.started:
                        break
                    await asyncio.sleep(0.05)
                assert server.started
                url = f"http://127.0.0.1:{port}/mcp/"
                async with streamable_http_client(url, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        assert {"search", "turn", "receipt"} <= {tool.name for tool in tools.tools}
                        result = await session.call_tool("branch", {"request": {"key": "mcp", "label": "MCP 会话"}})
                        assert not result.isError and result.structuredContent is not None
                        branch = result.structuredContent["id"]
                        original = await session.call_tool("evidence", {"request": {
                            "source": "codex:mcp", "locator": "user:1", "text": "记住市图书馆周三闭馆",
                        }})
                        submitted = await session.call_tool("turn", {"request": {
                            "branch": branch, "agent": "codex", "session_id": "mcp", "turn_id": "1",
                            "items": [{"body": "市图书馆周三闭馆", "status": "active",
                                       "evidence_ids": [original.structuredContent["id"]]}],
                        }})
                        revision = submitted.structuredContent["revisions"][0]["id"]
                async with streamable_http_client(url, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as another:
                        await another.initialize()
                        hit = await another.call_tool("search", {"request": {"branch": branch, "query": "周三闭馆"}})
                        assert hit.structuredContent["results"][0]["id"] == revision
                hook_event = {"hook_event_name": "Stop", "session_id": "mcp", "turn_id": "1"}

                def receipt_call(operation, request):
                    response = httpx.post(
                        f"http://127.0.0.1:{port}/api/{operation}",
                        headers={"Authorization": f"Bearer {TOKEN}"}, json=request,
                    )
                    response.raise_for_status()
                    return response.json()

                assert run_hook(hook_event, "codex", receipt_call) == {}
                assert run_hook(hook_event | {"turn_id": "2"}, "codex", receipt_call)["decision"] == "block"
        try:
            asyncio.run(exercise())
        finally:
            server.should_exit = True
            thread.join(timeout=10)
