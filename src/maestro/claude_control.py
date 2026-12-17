from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any


@dataclass(frozen=True)
class ClaudeControlRequest:
    request_id: str
    subtype: str
    tool_name: str
    tool_input: dict[str, Any]
    prompt_text: str


def is_claude_stream_control_command(runner_name: str, command: list[str]) -> bool:
    if runner_name.strip().lower() != "claude":
        return False
    return "--input-format" in command and "--permission-prompt-tool" in command


def build_claude_user_message(prompt_text: str) -> bytes:
    payload = {
        "type": "user",
        "message": {
            "role": "user",
            "content": prompt_text,
        },
    }
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


def summarize_claude_tool_prompt(tool_name: str, tool_input: dict[str, Any]) -> str:
    detail = ""
    if isinstance(tool_input, dict):
        for key in ("command", "file_path", "path", "pattern", "url", "query", "description"):
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                detail = " ".join(value.strip().split())
                break
        if not detail and tool_input:
            first_key = next(iter(tool_input.keys()))
            detail = f"{first_key}={tool_input[first_key]}"
    if len(detail) > 220:
        detail = f"{detail[:217]}..."
    if detail:
        return f"Allow {tool_name}: {detail}"
    return f"Allow {tool_name}?"


def parse_claude_control_request(raw_line: str) -> ClaudeControlRequest | None:
    stripped = raw_line.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or parsed.get("type") != "control_request":
        return None
    request_id = parsed.get("request_id")
    request_body = parsed.get("request")
    if not isinstance(request_id, str) or not request_id.strip() or not isinstance(request_body, dict):
        return None
    subtype = str(request_body.get("subtype") or "")
    if subtype != "can_use_tool":
        return None
    tool_name = str(request_body.get("tool_name") or "tool")
    raw_input = request_body.get("input")
    tool_input = raw_input if isinstance(raw_input, dict) else {}
    return ClaudeControlRequest(
        request_id=request_id.strip(),
        subtype=subtype,
        tool_name=tool_name,
        tool_input=tool_input,
        prompt_text=summarize_claude_tool_prompt(tool_name, tool_input),
    )


def is_claude_result_line(raw_line: str) -> bool:
    stripped = raw_line.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        return False
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and parsed.get("type") == "result"


def build_claude_control_response(
    request: ClaudeControlRequest,
    *,
    allow: bool,
    deny_message: str | None = None,
) -> bytes:
    if allow:
        inner_response: dict[str, Any] = {
            "behavior": "allow",
            "updatedInput": request.tool_input,
        }
    else:
        inner_response = {
            "behavior": "deny",
            "message": (deny_message or "Denied by user").strip() or "Denied by user",
            "interrupt": False,
        }
    payload = {
        "type": "control_response",
        "response": {
            "subtype": "success",
            "request_id": request.request_id,
            "response": inner_response,
        },
    }
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
