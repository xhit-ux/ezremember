import argparse
import asyncio
import json
import math
import os
import statistics
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ezremember.local_model import MODEL

EXAMPLES = [
    ("archive", "历史归档有 463 个文件，包含 Codex、Claude Code 与 OpenCode 的会话。",
     "How many files are in the conversation archive?"),
    ("backup", "更换宿主机目录后，可凭相同的证据 ID 打开已备份的原始材料。",
     "换一台电脑时怎么确认还能查到以前的出处？"),
    ("settings", "在 OpenCode 的 MCP 设置中通过 headers 传递 Authorization Bearer 令牌。",
     "Authorization"),
    ("processor", "本机使用 i9-12900H，给 Ollama 推理容器分配 4 个 CPU 核。",
     "向量化进程可以占用多少处理器核心？"),
    ("nearby", "PostgreSQL 容器用 pg_isready 检查数据库能否接受 TCP 连接。",
     "Which program checks the database readiness?"),
    ("activity", "使用原生轮次标识和 Stop Hook 核验用户表达的想法是否已登记。",
     "怎样知道本回合已经保存新灵感？"),
    ("interview", "面试的准备进度已记录，下周完成第二次系统设计演练。", "面试准备 进度"),
]
INTERVIEW_LABEL = "Nimbus FDE 面试准备"
NEGATIVE_QUERIES = ("请解释费马大定理的证明过程", "古罗马澡堂怎样供应热水？")


def timed(call):
    start = time.perf_counter()
    result = call()
    return result, (time.perf_counter() - start) * 1000


def percentiles(samples):
    return {
        "p50_ms": round(statistics.median(samples), 1),
        "p95_ms": round(sorted(samples)[math.ceil(len(samples) * 0.95) - 1], 1),
        "samples": len(samples),
    }


def tokens(project, passages):
    snippet = (
        "import httpx,json,sys; data=json.load(sys.stdin); "
        "r=httpx.post('http://embedding:11434/api/embed',json=data,timeout=60); "
        "r.raise_for_status(); print(r.json().get('prompt_eval_count',0))"
    )
    counts = []
    for passage in passages:
        if passage:
            response = subprocess.check_output(
                ["docker", "exec", "-i", f"{project}-hub-1", "python", "-c", snippet],
                input=json.dumps({"model": MODEL, "input": [passage], "dimensions": 512,
                                  "truncate": False, "options": {"num_ctx": 9216, "num_thread": 4}}),
                text=True, encoding="utf-8",
            )
            counts.append(int(response))
        else:
            counts.append(0)
    return counts


def inference_calls(project):
    logs = subprocess.check_output(["docker", "logs", f"{project}-embedding-1"], stderr=subprocess.STDOUT)
    return logs.count(b'"/api/embed"')


async def mcp_measurements(client, project, scope, queries):
    url = str(client.base_url).rstrip("/") + "/mcp/"
    report = {}
    async with httpx.AsyncClient(headers=client.headers, timeout=40) as transport:
        async with streamable_http_client(url, http_client=transport) as (reader, writer, _):
            async with ClientSession(reader, writer) as agent:
                await agent.initialize()
                for mode in ("lexical", "semantic", "hybrid", "auto", "list_memories"):
                    sample_queries = queries if mode in ("lexical", "semantic", "hybrid") else [INTERVIEW_LABEL]
                    responses, durations = [], []
                    before = inference_calls(project)
                    for query in sample_queries:
                        operation = "list_memories" if mode == "list_memories" else "search"
                        parameters = {"scope": scope, "limit": 5}
                        if operation == "search":
                            parameters.update(query=query, retrieval=mode)
                        start = time.perf_counter()
                        reply = await agent.call_tool(operation, {"request": parameters})
                        durations.append((time.perf_counter() - start) * 1000)
                        assert not reply.isError, reply
                        responses.append(reply.model_dump_json(by_alias=True, exclude_none=True))
                    report[mode] = percentiles(durations) | {
                        "embedding_calls": inference_calls(project) - before,
                        "responses": responses,
                    }
    for row in report.values():
        row["qwen_tokens_full_mcp_result"] = tokens(project, row.pop("responses"))
    assert report["auto"]["embedding_calls"] == report["list_memories"]["embedding_calls"] == 0
    return report


def run(client, project):
    def call(operation, **request):
        reply = client.post("/api/" + operation, json=request)
        reply.raise_for_status()
        return reply.json()

    key = uuid4().hex
    branch = call("branch", key=key, label="检索基准")["id"]
    expected, items = {}, []
    for label, text, query in EXAMPLES:
        evidence = call("evidence", source=key, locator=label, text=text)["id"]
        expected[query] = evidence
        item = {"body": text, "evidence_ids": [evidence], "scope": key, "status": "active"}
        if label == "interview":
            item["contexts"] = [INTERVIEW_LABEL]
            expected.update({variant: evidence for variant in ("面试准备", "面试 准备", INTERVIEW_LABEL)})
        items.append(item)
    context_evidence = call("evidence", source=key, locator="interview-followup", text="系统设计演练改到下周。")["id"]
    items.append({"body": "系统设计演练改到下周。", "evidence_ids": [context_evidence], "scope": key,
                  "status": "working", "contexts": [INTERVIEW_LABEL]})
    payload = {"branch": branch, "agent": "benchmark", "session_id": key}
    revisions = call("turn", **payload, turn_id="quality", items=items)["revisions"]
    call("merge", branch=branch, revisions=[row["id"] for row in revisions[:-1]])
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        health = client.get("/health/embedding")
        if health.is_success and health.json()["index_ready"]:
            break
        time.sleep(1)
    else:
        raise RuntimeError(f"索引未就绪：{health.text}")

    expected.update(dict.fromkeys(NEGATIVE_QUERIES))
    report = {}
    for mode in ("lexical", "semantic", "hybrid"):
        ranks, latencies, false_positives = [], [], {}
        for query, evidence in expected.items():
            for _ in range(3):
                result, elapsed = timed(lambda: call("search", scope=key, query=query, retrieval=mode, limit=5))
                assert result["retrieval"] == mode, result
                latencies.append(elapsed)
            rows = result["results"]
            rank = next((i for i, row in enumerate(rows, 1) if evidence in row["evidence_ids"]), None)
            if evidence:
                ranks.append(rank)
            else:
                false_positives[query] = len(rows) + len(result["related_unmerged"])
        report[mode] = percentiles(latencies) | {
            "hit_at_5": sum(rank is not None for rank in ranks) / len(ranks),
            "first_ranks": ranks, "false_positives": false_positives,
        }
    if project:
        report["mcp"] = asyncio.run(mcp_measurements(client, project, key, list(expected)))

    paragraphs = [
        line for line in Path("README.md").read_text(encoding="utf-8").splitlines() if 30 <= len(line) <= 1200
    ][:24]
    batch = []
    for i, body in enumerate(paragraphs):
        evidence = call("evidence", source=key, locator=f"batch-{i}", text=body)["id"]
        batch.append({"body": body, "evidence_ids": [evidence], "scope": f"{key}:batch"})
    start = time.perf_counter()
    call("turn", **payload, turn_id="backfill-load", items=batch)
    concurrent = []
    for _ in range(10):
        result, elapsed = timed(lambda: call("search", scope=key, query=EXAMPLES[0][2]))
        if not result["index_pending"]:
            break
        concurrent.append(elapsed)
    deadline = time.monotonic() + 120
    while result["index_pending"] and time.monotonic() < deadline:
        time.sleep(0.2)
        result = call("search", scope=key, query=EXAMPLES[0][2], retrieval="lexical")
    if result["index_pending"]:
        raise RuntimeError("批量索引超时")
    report["batch"] = {
        "revisions": len(batch), "input_lengths_chars": [len(body) for body in paragraphs],
        "revisions_per_second": round(len(batch) / (time.perf_counter() - start), 2),
        "search_during_index": percentiles(concurrent) if concurrent else {},
    }
    if project:
        peak = subprocess.check_output(
            ["docker", "exec", f"{project}-embedding-1", "cat", "/sys/fs/cgroup/memory.peak"],
            text=True, encoding="utf-8",
        )
        report["ollama_peak_mib"] = round(int(peak) / 1024**2, 1)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", help="用于读取模型 Token 计数和 cgroup 峰值的隔离 Compose 项目")
    options = parser.parse_args()
    with httpx.Client(base_url=os.environ["EZREMEMBER_TEST_HUB"], timeout=40, headers={
        "Authorization": "Bearer " + os.environ["EZREMEMBER_TOKEN"],
    }) as client:
        print(json.dumps(run(client, options.project), ensure_ascii=False, indent=2))
