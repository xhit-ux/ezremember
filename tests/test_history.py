import os
from pathlib import Path

import pytest

from ezremember.history import manifest, read


def test_read_original_archives():
    configured = os.environ.get("EZREMEMBER_TEST_LEGACY")
    if not configured:
        pytest.skip("设置 EZREMEMBER_TEST_LEGACY 后核对本机归档")
    root = Path(configured)
    verified = manifest(root, verify=True)
    assert verified["files"] == 463 and verified["failures"] == []
    files = [item["path"].replace("\\", "/") for item in manifest(root)["files"]]
    rollout = next(name for name in files if name.startswith(".codex/") and name.endswith(".jsonl.zst"))
    first = read(root, rollout, limit=1)
    second = read(root, rollout, cursor=first["next_cursor"], limit=1)
    assert first["records"][0]["position"] < second["records"][0]["position"]
    claude = next(name for name in files if name.startswith(".claude/projects/") and name.endswith(".jsonl"))
    assert read(root, claude, limit=1)["records"]
    codex = read(root, ".codex/thread_history_1.sqlite", table="thread_items", limit=1)
    thread = codex["records"][0]["record"]["thread_id"]
    assert read(root, ".codex/thread_history_1.sqlite", table="thread_items", session=thread, limit=1)["records"]
    opencode = ".local/share/opencode/opencode.db"
    assert len(read(root, opencode, table="session", limit=20)["records"]) == 10
    assert len(read(root, opencode, table="message", limit=200)["records"]) == 195
    size, cursor = 0, 0
    while cursor is not None:
        page = read(root, opencode, table="part", limit=200, cursor=cursor)
        size += len(page["records"])
        cursor = page["next_cursor"]
    assert size == 604
    with pytest.raises(ValueError, match="请选择可读取的表"):
        read(root, opencode, table="credential")
    with pytest.raises(ValueError, match="来源位置"):
        read(root, "../outside.jsonl")
