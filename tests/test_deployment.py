import os
from uuid import uuid4

import httpx
import pytest


def test_compose_vector_and_source():
    url = os.environ.get("EZREMEMBER_TEST_HUB")
    if not url:
        pytest.skip("设置 EZREMEMBER_TEST_HUB 后验证隔离容器")
    with httpx.Client(base_url=url, headers={
        "Authorization": "Bearer " + os.environ["EZREMEMBER_TOKEN"],
    }) as client:
        def call(operation, **kwargs):
            response = client.post(f"/api/{operation}", json=kwargs)
            assert response.is_success, response.text
            return response.json()

        assert client.get("/health").json() == {"status": "ok"}
        key = str(uuid4())
        branch = call("branch", key=key, label="菜谱和计量数据")["id"]
        evidence = call(
            "evidence", source=f"recipe:{key}", locator="entry:1",
            text="200 克粉，100 克水。向量按每 100 克计量。",
        )["id"]
        model = f"ingredient-amounts:{key}"
        submitted = call("turn", branch=branch, agent="verification", session_id=key, turn_id="1", items=[{
            "body": "一份面团", "status": "active", "evidence_ids": [evidence],
            "embedding": {"model": model, "values": [2, 1]},
        }])
        revision = submitted["revisions"][0]["id"]
        call("merge", branch=branch, revisions=[revision])
        result = call("search", query="比例", embedding={"model": model, "values": [4, 2]})
        assert result["results"][0]["id"] == revision
        assert call("read_evidence", id=evidence)["text"] == "200 克粉，100 克水。向量按每 100 克计量。"
