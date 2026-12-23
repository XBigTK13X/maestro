from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any


_AUDIT_LINE_PATTERN = re.compile(r"^\[[^\]]+\]\s+\[USER INPUT\]\b|^\[maestro\]\b")
_YES_NO_PATTERN = re.compile(
    r"(?:\[\s*y\s*/\s*n\s*\]|\(\s*y\s*/\s*n\s*\)|\[\s*yes\s*/\s*no\s*\]|\(\s*yes\s*/\s*no\s*\)|\byes/no\b)",
    re.IGNORECASE,
)
_PRESS_ENTER_PATTERN = re.compile(
    r"\b(?:press|hit)\s+(?:enter|return|any\s+key)\b",
    re.IGNORECASE,
)
_APPROVAL_PREFIX_PATTERN = re.compile(
    r"^(?:[>?*•-]\s*)?(?:allow|approve|confirm|grant)\s+\S",
    re.IGNORECASE,
)
_SELECT_PREFIX_PATTERN = re.compile(
    r"^(?:[>?*•-]\s*)?(?:select|choose)\s+\S",
    re.IGNORECASE,
)
_NON_PROMPT_COLON_PREFIX_PATTERN = re.compile(
    r"^(?:compiling|building|linking|downloading|installing|fetching|unpacking|testing|running|warning|error|info|debug|trace|note|step\s+\d+(?:/\d+)?)\s*:$",
    re.IGNORECASE,
)
_SESSION_ID_TEXT_PATTERN = re.compile(
    r"(?:session[_\s-]?id|thread[_\s-]?id|conversation[_\s-]?id)\s*[:=]\s*([A-Za-z0-9][A-Za-z0-9._:-]{3,})",
    re.IGNORECASE,
)
_FOOTER_METADATA_PATTERN = re.compile(
    r"^(?:tokens?\s+used|[\d,]+(?:\s+tokens?)?|(?:session|thread|conversation)[_\s-]?id\s*[:=].*|cost\s*[:=].*|duration\s*[:=].*|-{3,}|={3,})$",
    re.IGNORECASE,
)
_GENERIC_SIGNOFF_PATTERN = re.compile(
    r"(?:let\s+me\s+know\s+if\s+you\s+(?:need|have|want)\s+anything|let\s+me\s+know\s+if\s+you\s+have\s+any\s+(?:other\s+)?questions|anything\s+else\s+i\s+can\s+help|any\s+other\s+questions|feel\s+free\s+to\s+ask|happy\s+to\s+help)",
    re.IGNORECASE,
)
_EXPLICIT_CLARIFICATION_PATTERN = re.compile(
    r"\b(?:please\s+(?:confirm|clarify|specify|choose|select|advise|provide)|let\s+me\s+know\s+(?:which|how|whether|what|if\s+you\s+prefer)|waiting\s+for\s+your\s+(?:input|confirmation|approval|reply|response)|need\s+(?:your\s+)?(?:input|clarification|confirmation)|before\s+(?:i\s+)?proceed(?:ing)?|which\s+(?:option|approach|one)\s+(?:do\s+you\s+prefer|should\s+i|would\s+you))\b",
    re.IGNORECASE,
)
_TRAILING_WRAPPER_CHARS = " \t\"'`*_])"
_LIST_ITEM_PATTERN = re.compile(r"^(?:[-*+•]\s+|\d+[.)]\s+|\[[ xX]\]\s+)")
_HEADING_PATTERN = re.compile(r"^(?:#{1,6}\s+.*|\*\*[^*].*\*\*.*|__[^_].*__.*|.*:)$")
_CLAUDE_MAX_QUESTION_CHARS = 300


@dataclass(frozen=True)
class LivePromptMatch:
    pending_prompt: str
    reason: str
    suggested_actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class PostExitDetection:
    needs_input: bool
    pending_prompt: str | None = None
    session_id: str | None = None
    reason: str | None = None


def _strip_audit_lines(text: str) -> list[str]:
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        if _AUDIT_LINE_PATTERN.match(raw_line.strip()):
            continue
        cleaned_lines.append(raw_line)
    return cleaned_lines


def _extract_trailing_non_empty_line(text: str) -> str | None:
    lines = _strip_audit_lines(text)
    for raw_line in reversed(lines):
        stripped = raw_line.strip()
        if stripped:
            return stripped
    return None


def _ends_with_question_mark(line: str) -> bool:
    trimmed = line.rstrip(_TRAILING_WRAPPER_CHARS)
    if not trimmed.endswith("?"):
        return False
    without_mark = trimmed[:-1].strip()
    if len(re.findall(r"[A-Za-z0-9]", without_mark)) < 2:
        return False
    if re.match(r"^https?://\S+$", without_mark, re.IGNORECASE):
        return False
    return True


def detect_live_prompt(output_tail: str) -> LivePromptMatch | None:
    if not output_tail or not output_tail.strip():
        return None

    ends_with_newline = output_tail.endswith("\n")
    trailing_line = _extract_trailing_non_empty_line(output_tail)
    if trailing_line is None:
        return None

    if trailing_line.startswith("{") and trailing_line.endswith("}"):
        try:
            parsed_line = json.loads(trailing_line)
        except json.JSONDecodeError:
            parsed_line = None
        if isinstance(parsed_line, dict):
            return None

    if _YES_NO_PATTERN.search(trailing_line):
        return LivePromptMatch(
            pending_prompt=trailing_line,
            reason="yes_no_prompt",
            suggested_actions=("accept", "reject", "enter"),
        )

    if _PRESS_ENTER_PATTERN.search(trailing_line):
        return LivePromptMatch(
            pending_prompt=trailing_line,
            reason="press_enter_prompt",
            suggested_actions=("enter",),
        )

    if _APPROVAL_PREFIX_PATTERN.match(trailing_line):
        return LivePromptMatch(
            pending_prompt=trailing_line,
            reason="approval_prompt",
            suggested_actions=("accept", "reject", "enter"),
        )

    if _SELECT_PREFIX_PATTERN.match(trailing_line):
        return LivePromptMatch(
            pending_prompt=trailing_line,
            reason="select_prompt",
            suggested_actions=("enter",),
        )

    if _ends_with_question_mark(trailing_line) and not _GENERIC_SIGNOFF_PATTERN.search(trailing_line):
        return LivePromptMatch(
            pending_prompt=trailing_line,
            reason="trailing_question",
            suggested_actions=(),
        )

    if not ends_with_newline and trailing_line.endswith(":"):
        if not _NON_PROMPT_COLON_PREFIX_PATTERN.match(trailing_line):
            prefix_text = trailing_line[:-1].strip()
            if re.search(r"[A-Za-z]", prefix_text):
                return LivePromptMatch(
                    pending_prompt=trailing_line,
                    reason="trailing_colon",
                    suggested_actions=(),
                )

    return None


def _extract_session_id_from_json_obj(payload: dict[str, Any]) -> str | None:
    if payload.get("type") == "session":
        session_obj_id = payload.get("id")
        if isinstance(session_obj_id, str) and session_obj_id.strip():
            return session_obj_id.strip()
    for key in ("session_id", "sessionId", "sessionID", "thread_id", "conversation_id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for nested_key in ("session", "data", "metadata", "step_update", "result", "init", "part"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            nested_id = _extract_session_id_from_json_obj(nested)
            if nested_id:
                return nested_id
    return None


def _extract_assistant_text_from_json_obj(payload: dict[str, Any]) -> tuple[str | None, bool]:
    event_name = payload.get("event")
    if event_name == "result":
        result_obj = payload.get("result")
        if isinstance(result_obj, dict):
            response_text = result_obj.get("response")
            if isinstance(response_text, str) and response_text.strip():
                return response_text.strip(), True

    event_type = payload.get("type")
    if event_type == "result":
        result_value = payload.get("result")
        if isinstance(result_value, str) and result_value.strip():
            return result_value.strip(), True

    if event_type == "assistant":
        message = payload.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip(), False
            if isinstance(content, list):
                text_parts: list[str] = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        block_text = block.get("text")
                        if isinstance(block_text, str) and block_text.strip():
                            text_parts.append(block_text.strip())
                if text_parts:
                    return "\n".join(text_parts), False

    if event_type == "message_end":
        message = payload.get("message")
        if isinstance(message, dict) and message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip(), False
            if isinstance(content, list):
                text_parts: list[str] = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        block_text = block.get("text")
                        if isinstance(block_text, str) and block_text.strip():
                            text_parts.append(block_text.strip())
                if text_parts:
                    return "\n".join(text_parts), False

    if event_type == "agent_end":
        messages = payload.get("messages")
        if isinstance(messages, list):
            for message in reversed(messages):
                if not isinstance(message, dict) or message.get("role") != "assistant":
                    continue
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip(), True
                if isinstance(content, list):
                    text_parts = []
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            block_text = block.get("text")
                            if isinstance(block_text, str) and block_text.strip():
                                text_parts.append(block_text.strip())
                    if text_parts:
                        return "\n".join(text_parts), True

    if event_type == "text":
        part = payload.get("part")
        if isinstance(part, dict):
            part_text = part.get("text")
            if isinstance(part_text, str) and part_text.strip():
                return part_text.strip(), False
        direct_text = payload.get("text")
        if isinstance(direct_text, str) and direct_text.strip():
            return direct_text.strip(), False

    if event_type == "item.completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") in ("agent_message", "assistant_message"):
            item_text = item.get("text")
            if isinstance(item_text, str) and item_text.strip():
                return item_text.strip(), False

    if payload.get("role") == "assistant":
        content = payload.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip(), False

    return None, False


def extract_session_id(output_text: str, runner_name: str | None = None) -> str | None:
    if not output_text:
        return None

    json_session_id: str | None = None
    for raw_line in output_text.splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            found = _extract_session_id_from_json_obj(parsed)
            if found:
                json_session_id = found

    if json_session_id:
        return json_session_id

    text_session_id: str | None = None
    for raw_line in output_text.splitlines():
        match = _SESSION_ID_TEXT_PATTERN.search(raw_line)
        if match:
            text_session_id = match.group(1).strip().rstrip(".,;)")
    return text_session_id


def extract_final_assistant_message(output_text: str, runner_name: str | None = None) -> str:
    if not output_text:
        return ""

    last_result_text: str | None = None
    last_assistant_text: str | None = None
    saw_json_events = False
    agy_delta_step_index: int | None = None
    agy_delta_parts: list[str] = []

    for raw_line in output_text.splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if parsed.get("event") == "step_update":
            step_update = parsed.get("step_update")
            if isinstance(step_update, dict):
                text_delta = step_update.get("text_delta")
                if isinstance(text_delta, str) and text_delta:
                    saw_json_events = True
                    step_index = step_update.get("step_index")
                    normalized_step_index = step_index if isinstance(step_index, int) else None
                    if normalized_step_index != agy_delta_step_index:
                        agy_delta_step_index = normalized_step_index
                        agy_delta_parts = []
                    agy_delta_parts.append(text_delta)
                    combined_delta = "".join(agy_delta_parts).strip()
                    if combined_delta:
                        last_assistant_text = combined_delta
                    continue
        extracted_text, is_result = _extract_assistant_text_from_json_obj(parsed)
        if extracted_text:
            saw_json_events = True
            if is_result:
                last_result_text = extracted_text
            else:
                last_assistant_text = extracted_text

    if saw_json_events:
        if last_result_text:
            return last_result_text
        if last_assistant_text:
            return last_assistant_text

    lines = _strip_audit_lines(output_text)
    while lines:
        tail = lines[-1].strip()
        if not tail or _FOOTER_METADATA_PATTERN.match(tail):
            lines.pop()
            continue
        break

    return "\n".join(lines).strip()


def _is_inside_or_ending_code_block(message: str) -> bool:
    fence_count = 0
    last_non_empty = ""
    for raw_line in message.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            fence_count += 1
        if stripped:
            last_non_empty = stripped
    if fence_count % 2 == 1:
        return True
    if last_non_empty.startswith("```"):
        return True
    return False


def _extract_trailing_paragraph(message: str) -> list[str]:
    lines = message.splitlines()
    paragraph: list[str] = []
    for raw_line in reversed(lines):
        stripped = raw_line.strip()
        if not stripped:
            if paragraph:
                break
            continue
        paragraph.append(stripped)
    paragraph.reverse()
    return paragraph


def _extract_permission_denials(output_text: str) -> list[str]:
    denied_tools: list[str] = []
    seen_tools: set[str] = set()
    for raw_line in output_text.splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if parsed.get("type") == "system" and parsed.get("subtype") == "permission_denied":
            tool_name = parsed.get("tool_name")
            label = tool_name.strip() if isinstance(tool_name, str) and tool_name.strip() else "tool"
            if label not in seen_tools:
                seen_tools.add(label)
                denied_tools.append(label)
        if parsed.get("type") == "result":
            denials = parsed.get("permission_denials")
            if isinstance(denials, list):
                for entry in denials:
                    if isinstance(entry, dict):
                        tool_name = entry.get("tool_name")
                        label = tool_name.strip() if isinstance(tool_name, str) and tool_name.strip() else "tool"
                    else:
                        label = "tool"
                    if label not in seen_tools:
                        seen_tools.add(label)
                        denied_tools.append(label)
            tool_calls = parsed.get("tool_calls")
            if isinstance(tool_calls, dict):
                refused = tool_calls.get("refused")
                if isinstance(refused, dict):
                    refused_total = sum(
                        value for value in refused.values() if isinstance(value, int) and value > 0
                    )
                    if refused_total > 0 and not denied_tools:
                        label = f"{refused_total} refused tool call(s)"
                        seen_tools.add(label)
                        denied_tools.append(label)
    return denied_tools


def _claude_result_succeeded(output_text: str) -> bool:
    succeeded = False
    for raw_line in output_text.splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and parsed.get("type") == "result":
            succeeded = parsed.get("subtype") == "success" and not parsed.get("is_error")
    return succeeded


def _preceding_non_empty_line(message: str, paragraph_line_count: int) -> str | None:
    seen = 0
    for raw_line in reversed(message.splitlines()):
        stripped = raw_line.strip()
        if not stripped:
            continue
        seen += 1
        if seen > paragraph_line_count:
            return stripped
    return None


def _is_standalone_claude_question(final_message: str, trailing_paragraph: list[str]) -> bool:
    # Claude often closes a finished report with lists of open questions or
    # follow-ups. Only treat a question as blocking when it stands alone as a
    # single short paragraph, not inside a list or under a heading.
    if len(trailing_paragraph) != 1:
        return False
    line = trailing_paragraph[0]
    if len(line) > _CLAUDE_MAX_QUESTION_CHARS:
        return False
    if _LIST_ITEM_PATTERN.match(line):
        return False
    preceding = _preceding_non_empty_line(final_message, 1)
    if preceding is not None and _HEADING_PATTERN.match(preceding):
        return False
    return _ends_with_question_mark(line)


def detect_post_exit_needs_input(
    output_text: str,
    runner_name: str | None = None,
) -> PostExitDetection:
    session_id = extract_session_id(output_text, runner_name=runner_name)
    denied_tools = _extract_permission_denials(output_text)
    if denied_tools:
        tools_summary = ", ".join(denied_tools)
        return PostExitDetection(
            needs_input=True,
            pending_prompt=f"Permission denied for: {tools_summary}",
            session_id=session_id,
            reason="permission_denied",
        )
    final_message = extract_final_assistant_message(output_text, runner_name=runner_name)
    if not final_message:
        return PostExitDetection(needs_input=False, session_id=session_id)

    if _is_inside_or_ending_code_block(final_message):
        return PostExitDetection(needs_input=False, session_id=session_id)

    trailing_paragraph = _extract_trailing_paragraph(final_message)
    if not trailing_paragraph:
        return PostExitDetection(needs_input=False, session_id=session_id)

    trailing_line = trailing_paragraph[-1]
    paragraph_text = "\n".join(trailing_paragraph[-4:])

    if _GENERIC_SIGNOFF_PATTERN.search(trailing_line):
        return PostExitDetection(needs_input=False, session_id=session_id)

    if runner_name == "claude" and _claude_result_succeeded(output_text):
        if _is_standalone_claude_question(final_message, trailing_paragraph):
            return PostExitDetection(
                needs_input=True,
                pending_prompt=trailing_line,
                session_id=session_id,
                reason="direct_question",
            )
        return PostExitDetection(needs_input=False, session_id=session_id)

    if _ends_with_question_mark(trailing_line):
        return PostExitDetection(
            needs_input=True,
            pending_prompt=trailing_line,
            session_id=session_id,
            reason="direct_question",
        )

    if _EXPLICIT_CLARIFICATION_PATTERN.search(paragraph_text):
        return PostExitDetection(
            needs_input=True,
            pending_prompt=paragraph_text,
            session_id=session_id,
            reason="clarification_request",
        )

    return PostExitDetection(needs_input=False, session_id=session_id)
