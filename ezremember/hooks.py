import json
from pathlib import Path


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
