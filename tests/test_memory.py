import asyncio
import json
import os
import shutil
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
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
from ezremember.cli import call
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
        search = invoke(client, "search", query="潮汐")
        assert search["results"] == []
        assert [row["id"] for row in search["related_unmerged"]] == [first["id"]]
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
        search = invoke(client, "search", query="storage.primary", scope="project:ezremember")
        assert search["results"][0]["id"] == a
        assert search["related_unmerged"][0]["id"] == b
        own_branch = invoke(client, "search", query="storage.primary", scope="project:ezremember", branch=second)
        assert own_branch["results"][0]["id"] == a and own_branch["related_unmerged"][0]["id"] == b
        assert not invoke(client, "search", query="storage.primary")["related_unmerged"]
        assert invoke(client, "search", query="SQLite", scope="project:ezremember", mode="history", broader=True)["results"][0]["id"] == b
        todo, why = record(client, first, 3, "原尝试的临时修改计划", status="working", contexts=["topic:trial"])
        invoke(client, "turn", **todo)
        ended = invoke(client, "abandon", branch=first, evidence_id=why, reason="范围扩大，停止原尝试",
                       successor={"key": "restart", "label": "重新开始"})
        assert invoke(client, "search", query="临时修改", branch=first)["results"] == []
        assert invoke(client, "search", query="临时修改")["related_unmerged"] == []
        assert invoke(client, "search", query="临时修改", mode="history", branch=first)["results"]
        lesson = invoke(client, "search", query="范围扩大", branch=ended["successor"]["id"])["results"][0]
        assert lesson["id"] == ended["lesson_revision"]


def test_chinese_label_search_list_and_retraction(runtime):
    _, dsn, _ = runtime
    open_client = lambda: TestClient(create_app(), headers={"Authorization": f"Bearer {TOKEN}"})
    with open_client() as client:
        branch = invoke(client, "branch", key="interview", label="面试笔记")["id"]
        label = "Nimbus FDE 面试准备"
        baseline = datetime.now(UTC).isoformat()
        earlier, _ = record(client, branch, 1, "面试准备可以参考公开题目", contexts=["参考资料"])
        target, evidence = record(
            client, branch, 2, "技术面试的准备进度已经记录，下周完成第二次演练",
            contexts=[label], decision_key="interview.prepStatus",
        )
        for payload in (earlier, target):
            submitted = invoke(client, "turn", **payload)
            invoke(client, "merge", branch=branch, revisions=[submitted["revisions"][0]["id"]])
        current = submitted["revisions"][0]
        with psycopg.connect(dsn) as db:
            db.execute("DELETE FROM revision_search_fields WHERE revision = %s", (current["id"],))
            db.execute("UPDATE revisions SET recorded_at = %s", (baseline,))

    # 使用同一数据库重启，检验已有版本补建文本索引。
    with open_client() as client:
        for query in ("面试准备", "面试 准备", "面试准备 进度", label, "prep status"):
            rows = invoke(client, "search", query=query, retrieval="lexical")["results"]
            assert any(evidence in row["evidence_ids"] for row in rows), query
            if "进度" in query or query == label:
                assert rows[0]["id"] == current["id"], query
        exact = invoke(client, "search", query=label)
        assert exact["retrieval"] == "lexical" and exact["degraded_reason"] is None
        assert "contexts" in exact["results"][0]["matched_fields"]
        assert not invoke(client, "search", query="费马大定理", retrieval="lexical")["results"]

        filters = {"scope": "personal", "branch": branch, "status": "active", "published": True,
                   "recorded_from": baseline, "limit": 1}
        page = invoke(client, "list_memories", **filters)
        following = invoke(client, "list_memories", **filters, cursor=page["next_cursor"])
        assert len({page["results"][0]["id"], following["results"][0]["id"]}) == 2
        assert not following["next_cursor"]
        assert not invoke(client, "list_memories", **filters, recorded_before=baseline)["results"]
        assert invoke(client, "list_memories", **filters, contexts=[label])["results"][0]["id"] == current["id"]

        before = datetime.now(UTC).isoformat()
        why = invoke(client, "evidence", source="interview", locator="withdrawal", text="这条进度需要撤回")["id"]
        request = {"branch": branch, "agent": "codex", "session_id": "chat-1", "turn_id": "withdrawal",
                   "memory_id": current["memory_id"], "expected_revision": current["id"],
                   "reason": "进度记录有误", "evidence_ids": [why]}
        withdrawn = invoke(client, "retract", **request)
        assert invoke(client, "retract", **request) == withdrawn
        assert client.post("/api/retract", json=request | {"turn_id": "stale"}).status_code == 409
        assert invoke(client, "search", query="interview.prepStatus")["results"][0]["id"] == current["id"]
        retraction = withdrawn["revisions"][0]["id"]
        invoke(client, "merge", branch=branch, revisions=[retraction])
        assert not invoke(client, "search", query="interview.prepStatus")["results"]
        assert invoke(client, "search", query="interview.prepStatus", as_of=before)["results"][0]["id"] == current["id"]
        history = invoke(client, "search", query="interview.prepStatus", mode="history")["results"]
        assert {row["id"] for row in history} == {current["id"], retraction}
        assert next(row for row in history if row["id"] == retraction)["reason"] == request["reason"]
        assert invoke(client, "read_evidence", id=evidence)["text"] == target["items"][0]["body"]
        report = Store.from_env().storage_status()
        assert report["evidence_count"] == report["object_files"] == report["referenced_objects"] == 3
        assert report["object_bytes"] > 0 and report["database_bytes"] > 0


def test_codex_only_checks_compaction():
    for event, source in [
        ("UserPromptSubmit", None), ("Stop", None),
        ("SessionStart", "startup"), ("SessionStart", "resume"), ("SessionStart", "clear"),
    ]:
        payload = {"hook_event_name": event, "source": source, "session_id": "chat", "turn_id": "1"}
        assert run_hook(payload, "codex", None) == {}

    compact = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "chat"}
    assert "缺少会话记录" in run_hook(compact, "codex", None)["systemMessage"]


def test_compaction_progress(runtime, monkeypatch):
    _, _, root = runtime
    transcript = root / "会话.jsonl"
    payload = {"hook_event_name": "SessionStart", "source": "compact",
               "session_id": "chat-1", "transcript_path": str(transcript)}

    def append(kind, **data):
        with transcript.open("a", encoding="utf-8") as file:
            print(json.dumps({"type": kind, "payload": data}), file=file)

    def api(operation, request):
        return invoke(client, operation, **request)

    with TestClient(create_app(), headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        branch = invoke(client, "branch", key="codex:chat-1", label="压缩整理")["id"]
        identity = {"branch": branch, "session_id": "chat-1", "agent": "codex"}
        append("session_meta", id="chat-1")
        append("turn_context", turn_id="same-turn")
        assert "未找到压缩记录" in run_hook(payload, "codex", api)["systemMessage"]
        append("compacted", compaction_response_id="first", message="摘要不应重复注入")
        first = run_hook(payload, "codex", api)["hookSpecificOutput"]
        assert first["hookEventName"] == "SessionStart"
        assert "compact:first" in first["additionalContext"]
        assert "摘要不应重复注入" not in first["additionalContext"]
        assert invoke(client, "turn", **identity, turn_id="compact:first")["status"] == "no_changes"
        assert run_hook(payload, "codex", api) == {}

        immediate, _ = record(client, branch, "same-turn", "记住周末去图书馆")
        receipt = invoke(client, "turn", **immediate)
        append("event_msg", type="item_completed", item={
            "type": "McpToolCall", "server": "ezremember", "tool": "turn",
            "arguments": {"request": immediate}, "result": {"structuredContent": receipt},
        })
        append("compacted", window_id="second", message="")
        with socket.socket() as offline:
            offline.bind(("127.0.0.1", 0))
            monkeypatch.setenv("EZREMEMBER_URL", f"http://127.0.0.1:{offline.getsockname()[1]}")
            assert "下次压缩" in run_hook(payload, "codex", call)["systemMessage"]
        assert run_hook(payload | {"source": "resume"}, "codex", None) == {}
        assert invoke(client, "receipt", **identity, turn_id="compact:second")["status"] == "missing"
        assert "compact:second" in run_hook(payload, "codex", api)["hookSpecificOutput"]["additionalContext"]

        append("compacted", compaction_response_id="third", message="整理所有未完成内容")
        context = run_hook(payload, "codex", api)["hookSpecificOutput"]["additionalContext"]
        assert "compact:third" in context and branch in context
        assert '"start": 4' in context and '"end": 6' in context
        assert '"summaries": [5, 6]' in context and '"saved": [4]' in context
        assert "记住周末去图书馆" not in context
        new, _ = record(client, branch, "compact:third", "图书馆周日提前闭馆")
        submitted = invoke(client, "turn", **new)
        assert submitted["status"] == "submitted"
        assert run_hook(payload, "codex", api) == {}
        assert invoke(client, "turn", **new) == submitted
        assert len(invoke(client, "list_memories", branch=branch)["results"]) == 2

        pending, source = record(client, branch, "before-close", "以后改去社区书屋")
        assert invoke(client, "turn", **pending)["status"] == "submitted"
        append("event_msg", type="item_completed", item={
            "type": "McpToolCall", "server": "ezremember", "tool": "turn",
            "arguments": {"request": pending},
        })
        ended = invoke(client, "abandon", branch=branch, reason="调整阅读地点", evidence_id=source,
                       successor={"key": "codex:chat-1:reading", "label": "社区书屋"})
        append("event_msg", type="item_completed", item={
            "type": "McpToolCall", "server": "ezremember", "tool": "abandon",
            "result": {"structuredContent": ended},
        })
        append("compacted", message="只有摘要")
        context = run_hook(payload, "codex", api)["hookSpecificOutput"]["additionalContext"]
        assert ended["successor"]["id"] in context
        assert '"saved": [7]' in context and "compact:line:9" in context
        assert '"start": 7' in context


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
                        assert {"search", "turn", "receipt", "list_memories", "retract"} <= {tool.name for tool in tools.tools}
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
                        listing = await another.call_tool("list_memories", {"request": {"branch": branch}})
                        assert listing.structuredContent["results"][0]["id"] == revision
                hook_event = {"hook_event_name": "Stop", "session_id": "mcp", "turn_id": "1"}

                def receipt_call(operation, request):
                    response = httpx.post(
                        f"http://127.0.0.1:{port}/api/{operation}",
                        headers={"Authorization": f"Bearer {TOKEN}"}, json=request,
                    )
                    response.raise_for_status()
                    return response.json()

                assert run_hook(hook_event, "codex", receipt_call) == {}
                assert run_hook(hook_event | {"turn_id": "2"}, "codex", receipt_call) == {}
                assert run_hook(hook_event, "claude-code", receipt_call)["decision"] == "block"
                assert "systemMessage" in run_hook(hook_event | {"stop_hook_active": True}, "claude-code", receipt_call)
        try:
            asyncio.run(exercise())
        finally:
            server.should_exit = True
            thread.join(timeout=10)
