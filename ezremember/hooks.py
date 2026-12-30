import json
from pathlib import Path

import httpx


def codex_records(path, session):
    boundaries, saved = [], []
    branch = None
    with Path(path).open(encoding="utf-8-sig") as file:
        for number, line in enumerate(file, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            data = row["payload"]
            if row["type"] == "session_meta" and data["id"] != session:
                raise ValueError("转录文件与当前会话不符")
            if row["type"] == "compacted":
                # 同一轮可能多次压缩，部分客户端仅保留压缩记录本身。
                key = data.get("compaction_response_id") or data.get("window_id") or f"line:{number}"
                boundaries.append((number, f"compact:{key}"))
            if row["type"] != "event_msg" or data.get("type") != "item_completed":
                continue
            item = data["item"]
            if item.get("server") != "ezremember":
                continue
            result = (item.get("result") or {}).get("structuredContent") or {}
            if item.get("tool") == "abandon" and branch and result.get("branch") == branch:
                branch = (result.get("successor") or {}).get("id")
            if item.get("tool") != "turn":
                continue
            request = item["arguments"]["request"]
            if request.get("agent") != "codex" or request.get("session_id") != session:
                continue
            if result.get("status") in {"submitted", "no_changes"}:
                branch = request["branch"]
            if not request["turn_id"].startswith("compact:") and request.get("items"):
                saved.append((number, request, result.get("status")))
    return boundaries, saved, branch


def codex_compact(payload, call):
    path = payload.get("transcript_path")
    if not path:
        raise ValueError("缺少会话记录路径")
    identity = {"agent": "codex", "session_id": payload["session_id"]}
    boundaries, saved, branch = codex_records(path, identity["session_id"])
    if not boundaries:
        raise ValueError("未找到压缩记录")

    # 一份压缩收据覆盖截至该记录的所有待整理内容。即时保存不推进进度。
    start = 1
    end, latest = boundaries[-1]
    for number, turn in reversed(boundaries):
        receipt = call("receipt", {**identity, "turn_id": turn})
        if receipt["status"] in {"submitted", "no_changes"}:
            if number == end:
                return {}
            start = number + 1
            break
        if receipt["status"] != "missing":
            raise ValueError("无法确认压缩收据")

    request = {**identity, "turn_id": latest}
    if branch:
        request["branch"] = branch
    confirmed = []
    for number, original, status in saved:
        if not start <= number <= end:
            continue
        if not status:
            # 即时提交可能已写入，但客户端未收到响应。
            key = {field: original[field] for field in ("agent", "branch", "session_id", "turn_id")}
            status = call("receipt", key)["status"]
        if status == "submitted":
            confirmed.append(number)
    scope = {
        "transcript_path": path, "start": start, "end": end,
        "summaries": [n for n, _ in boundaries if n >= start],
        "saved": confirmed,
    }
    context = (
        "按 ezremember Skill 整理本次压缩范围，跳过已保存内容，完成后一次提交。"
        f"提交标识 {json.dumps(request, ensure_ascii=False)}。"
        f"会话行号 {json.dumps(scope, ensure_ascii=False)}。"
        "未完成时不提交，继续主任务。"
    )
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}


def claude_turn(transcript):
    last_user = None
    if not transcript:
        return None
    with Path(transcript).open("r", encoding="utf-8-sig") as file:
        for line in file:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("type") != "user" or row.get("isSidechain") or row.get("isMeta"):
                continue
            content = row.get("message", {}).get("content")
            if isinstance(content, str) or (
                isinstance(content, list) and any(block.get("type") == "text" for block in content)
            ):
                last_user = row.get("uuid")
    return last_user


def run_hook(payload, agent, call):
    event = payload["hook_event_name"]
    if agent == "codex":
        if event != "SessionStart" or payload.get("source") != "compact":
            return {}
        try:
            return codex_compact(payload, call)
        except (OSError, ValueError, KeyError, httpx.HTTPError) as error:
            return {"systemMessage": f"ezremember 将在下次压缩时补做。{error}"}
    session = payload["session_id"]
    if event not in {"UserPromptSubmit", "Stop"}:
        raise ValueError("只支持 UserPromptSubmit 和 Stop")
    turn = payload.get("turn_id")
    if not turn and agent == "claude-code" and event == "Stop":
        turn = claude_turn(payload.get("transcript_path"))
    if not turn:
        return {"systemMessage": "ezremember 未取得原生轮次 ID，本轮收据未核验。"}
    identity = json.dumps({"agent": agent, "session_id": session, "turn_id": turn}, ensure_ascii=False)
    context = f"执行 ezremember Skill 的逐轮检查。使用原生轮次标识 {identity}。"
    if event == "UserPromptSubmit":
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
    receipt = call("receipt", json.loads(identity))
    if receipt["status"] != "missing":
        return {}
    note = f"ezremember 缺少本轮收据。{context}有新增则提交，重复内容可提交空 items。"
    if payload.get("stop_hook_active"):
        return {"systemMessage": note}
    return {"decision": "block", "reason": note}
