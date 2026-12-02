import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ezremember.local_model import CHUNK_BYTES, chunks


def test_chunk_offsets_cover_original_text():
    body = "记忆的第一段。\n\n" + "🌊" * CHUNK_BYTES + "\n后续讨论 PostgreSQL。"
    parts = list(chunks(body))
    assert "".join(text for _, _, text in parts) == body
    assert all(body[start:end] == text and len(text.encode()) <= CHUNK_BYTES for start, end, text in parts)
    assert parts[0][2] == "记忆的第一段。\n\n"


def test_local_embedding_retrieval():
    url = os.environ.get("EZREMEMBER_TEST_HUB")
    if not url:
        pytest.skip("设置 EZREMEMBER_TEST_HUB 后测试实际 Ollama 和 PostgreSQL")
    with httpx.Client(base_url=url, timeout=25, headers={
        "Authorization": "Bearer " + os.environ["EZREMEMBER_TOKEN"],
    }) as client:
        def call(operation, **request):
            response = client.post(f"/api/{operation}", json=request)
            assert response.is_success, response.text
            return response.json()

        def wait_ready():
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                response = client.get("/health/embedding")
                if response.is_success and response.json()["index_ready"]:
                    return
                time.sleep(1)
            pytest.fail(f"向量索引未就绪：{response.text}")

        key = uuid4().hex
        scope = f"project:embedding:{key}"
        branch = call("branch", key=key, label="历史与模型验收")["id"]

        def record(text, turn, **fields):
            evidence = call("evidence", source=key, locator=turn, text=text)["id"]
            payload = {
                "branch": branch, "agent": "codex", "session_id": key, "turn_id": turn,
                "items": [{"body": text, "evidence_ids": [evidence], "status": "active", **fields}],
            }
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, retry = pool.map(lambda _: call("turn", **payload), range(2))
            assert first == retry
            revision = first["revisions"][0]
            if fields.get("status") != "working":
                call("merge", branch=branch, revisions=[revision["id"]])
            return revision, evidence

        legacy, legacy_evidence = record(
            "历史归档包括 463 个文件，Codex 压缩记录使用 Zstandard。", "1", scope=scope,
        )
        before, _ = record(
            "曾提议将数据写入 SQLite。", "2", scope=scope, decision_key="primary_database",
            effective_at="2026-01-01T00:00:00Z",
        )
        after, _ = record(
            "记忆中枢使用 PostgreSQL 保存结构化记忆。", "3", scope=scope,
            memory_id=before["memory_id"], expected_revision=before["id"], effective_at="2026-02-01T00:00:00Z",
        )
        foreign, _ = record("另一个项目使用 SQLite。", "4", scope=f"{scope}:other")
        working, reason = record("计划修改采样频率以录制天气声音。", "5", scope=scope, status="working")
        call("abandon", branch=branch, evidence_id=reason, reason="用户取消录音计划")
        wait_ready()

        def search(query, **parameters):
            return call("search", **({"scope": scope, "retrieval": "semantic"} | parameters), query=query)

        recalled = search("How many files are in the old conversation archives?")
        assert recalled["retrieval"] == "semantic" and not recalled["index_pending"]
        assert recalled["results"][0]["id"] == legacy["id"]
        assert recalled["results"][0]["evidence_ids"] == [legacy_evidence]
        assert call("read_evidence", id=legacy_evidence)["text"].endswith("使用 Zstandard。")

        async def recall_with_mcp():
            async with httpx.AsyncClient(headers=client.headers) as transport:
                async with streamable_http_client(f"{url.rstrip('/')}/mcp/", http_client=transport) as (reader, writer, _):
                    async with ClientSession(reader, writer) as agent:
                        await agent.initialize()
                        hit = await agent.call_tool("search", {"request": {
                            "query": "What compression format did Codex use for past sessions?",
                            "scope": scope, "retrieval": "semantic",
                        }})
                        assert not hit.isError and hit.structuredContent["results"][0]["id"] == legacy["id"]
                        source = await agent.call_tool("read_evidence", {"request": {"id": legacy_evidence}})
                        assert not source.isError and source.structuredContent["text"].endswith("使用 Zstandard。")

        asyncio.run(recall_with_mcp())
        assert search("primary_database", retrieval="hybrid")["results"][0]["id"] == after["id"]
        assert search("记忆系统以前考虑过哪一种数据库？", as_of="2026-01-20T00:00:00Z")["results"][0]["id"] == before["id"]
        current = search("使用什么数据库？")
        assert after["id"] in {row["id"] for row in current["results"]}
        assert not {before["id"], foreign["id"]} & {row["id"] for row in current["results"]}
        historical = search("如何录制天气声音？", mode="history", branch=branch)
        assert working["id"] in {row["id"] for row in historical["results"]}
        assert working["id"] not in {row["id"] for row in search("如何录制天气声音？", branch=branch)["results"]}
