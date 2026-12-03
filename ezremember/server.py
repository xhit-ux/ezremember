import os
from contextlib import asynccontextmanager
from secrets import compare_digest
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool

from .indexer import status
from .local_model import SPEC, ModelUnavailable
from .models import Abandon, Branch, Evidence, ListMemories, Merge, ReadEvidence, Receipt, Retract, Search, Turn
from .store import Error, Store


def create_app():
    store = Store.from_env()
    token = os.environ["EZREMEMBER_TOKEN"].encode()
    if len(token) < 24:
        raise ValueError("EZREMEMBER_TOKEN 至少需要 24 个字节")
    mcp = FastMCP(
        "ezremember",
        instructions="按当前话题查找个人记忆。记录、合并和修订均保留证据。",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        # 外层统一检查私有令牌，Compose 只在宿主机回环地址开放端口。
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @asynccontextmanager
    async def lifespan(_app):
        await run_in_threadpool(store.initialize)
        async with mcp.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan)

    @app.middleware("http")
    async def authenticate(request, call_next):
        if request.url.path != "/health":
            supplied = request.headers.get("authorization", "").encode()
            if not compare_digest(supplied, b"Bearer " + token):
                return JSONResponse({"detail": "需要有效的访问令牌"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    def health():
        with store.connect() as db:
            db.execute("SELECT 1")
        return {"status": "ok"}

    @app.get("/health/embedding")
    def embedding_health():
        if store.model is None:
            return JSONResponse({"database": "ok", "model": "unconfigured"}, status_code=503)
        report = status(store)
        active = next((index for index in report["indexes"] if index["state"] == "active"), None)
        try:
            store.model.probe()
        except ModelUnavailable as error:
            return JSONResponse({
                "database": "ok", "model": "unavailable", "detail": str(error), **report,
            }, status_code=503)
        ready = active and active["specification"] == SPEC and active["backfilled"] and not (
            active["error"] or active["pending"] or active["awaiting_backfill"]
        )
        return {"database": "ok", "model": "ready", "index_ready": bool(ready), **report}

    def perform(operation, request):
        try:
            return jsonable_encoder(getattr(store, operation)(request))
        except Error as error:
            raise HTTPException(error.status, str(error)) from error

    @app.post("/api/branch")
    @mcp.tool(structured_output=True)
    def branch(request: Branch) -> dict[str, Any]:
        """创建或接续记忆分支。key 是调用者保留的稳定标识。"""
        return perform("branch", request)

    @app.post("/api/evidence")
    @mcp.tool(structured_output=True)
    def evidence(request: Evidence) -> dict[str, Any]:
        """登记可引用的原始内容、来源位置和时间。"""
        return perform("evidence", request)

    @app.post("/api/turn")
    @mcp.tool(structured_output=True)
    def turn(request: Turn) -> dict[str, Any]:
        """提交一轮新增记忆，或以空 items 登记已检查且无新增。"""
        return perform("turn", request)

    @app.post("/api/receipt")
    @mcp.tool(structured_output=True)
    def receipt(request: Receipt) -> dict[str, Any]:
        """核对一轮是否已提交、无新增或缺少收据。"""
        return perform("receipt", request)

    @app.post("/api/merge")
    @mcp.tool(structured_output=True)
    def merge(request: Merge) -> dict[str, Any]:
        """将所选版本合入主记忆。版本冲突时整笔操作撤销。"""
        return perform("merge", request)

    @app.post("/api/abandon")
    @mcp.tool(structured_output=True)
    def abandon(request: Abandon) -> dict[str, Any]:
        """依据用户的原话结束尝试，记录原因并可同时创建后继分支。"""
        return perform("abandon", request)

    @app.post("/api/search")
    @mcp.tool(structured_output=True)
    def search(request: Search) -> dict[str, Any]:
        """按正文、标签和决定键检索。默认精确命中可省去向量推理，并返回相关的未合并线索。"""
        return perform("search", request)

    @app.post("/api/list_memories")
    @mcp.tool(structured_output=True)
    def list_memories(request: ListMemories) -> dict[str, Any]:
        """按收录时间浏览记忆版本。支持范围、标签、分支、状态、发布情况和游标。"""
        return perform("list_memories", request)

    @app.post("/api/retract")
    @mcp.tool(structured_output=True)
    def retract(request: Retract) -> dict[str, Any]:
        """依据证据撤回指定版本并提交收据。已发布内容的撤回版本通过合并生效。"""
        return perform("retract", request)

    @app.post("/api/read_evidence")
    @mcp.tool(structured_output=True)
    def read_evidence(request: ReadEvidence) -> dict[str, Any]:
        """按稳定证据 ID 分段读取原文或附件。"""
        return perform("read_evidence", request)

    app.mount("/mcp", mcp.streamable_http_app())
    return app
