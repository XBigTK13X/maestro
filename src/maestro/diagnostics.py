from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel

from maestro.input_detector import (
    _extract_permission_denials,
    extract_final_assistant_message,
)


_AUTH_ERROR_PATTERN = re.compile(
    r"(?:not\s+authenticated|authentication\s+failed|unauthorized|invalid\s+api\s+key|please\s+log\s*in|login\s+required|token\s+expired|401\b|keyring)",
    re.IGNORECASE,
)
_QUOTA_ERROR_PATTERN = re.compile(
    r"(?:rate\s*limit|quota\s+exceeded|too\s+many\s+requests|usage\s+limit|credit\s+balance|429\b|overloaded)",
    re.IGNORECASE,
)
_MODEL_ERROR_PATTERN = re.compile(
    r"(?:unknown\s+model|invalid\s+model|model\s+not\s+found|unsupported\s+model|does\s+not\s+exist.*model|model.*not\s+available)",
    re.IGNORECASE,
)
_CLI_FLAG_ERROR_PATTERN = re.compile(
    r"(?:unknown\s+option|unrecognized\s+argument|unexpected\s+argument|invalid\s+option|unknown\s+flag|no\s+such\s+option|usage:\s+)",
    re.IGNORECASE,
)
_SANDBOX_ERROR_PATTERN = re.compile(
    r"(?:sandbox|read-only\s+file\s+system|operation\s+not\s+permitted|permission\s+denied|approval\s+required|cannot\s+write)",
    re.IGNORECASE,
)
_BINARY_ERROR_PATTERN = re.compile(
    r"(?:command\s+not\s+found|no\s+such\s+file\s+or\s+directory|failed\s+to\s+launch\s+process|enoent)",
    re.IGNORECASE,
)
_ERROR_LINE_PATTERN = re.compile(
    r"(?:^|\b)(?:error|fatal|failed|exception|denied|refused|cannot|unable\s+to)\b",
    re.IGNORECASE,
)


class RunDiagnosis(BaseModel):
    failure_reason: str | None = None
    action_summary: str | None = None
    remediation_hint: str | None = None
    no_changes: bool = False


def _truncate(text: str, limit: int = 320) -> str:
    cleaned = " ".join(text.strip().split())
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 3].rstrip()}..."


def _extract_json_errors(output_text: str) -> list[str]:
    errors: list[str] = []
    for raw_line in output_text.splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed: Any = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        if parsed.get("is_error") is True:
            result_text = parsed.get("result") or parsed.get("error") or parsed.get("message")
            if isinstance(result_text, str) and result_text.strip():
                errors.append(result_text.strip())
        if parsed.get("type") == "error" or parsed.get("event") == "error":
            err_val = parsed.get("error")
            if isinstance(err_val, dict):
                err_msg = err_val.get("message")
                if isinstance(err_msg, str) and err_msg.strip():
                    errors.append(err_msg.strip())
            elif isinstance(err_val, str) and err_val.strip():
                errors.append(err_val.strip())
            else:
                msg_val = parsed.get("message")
                if isinstance(msg_val, str) and msg_val.strip():
                    errors.append(msg_val.strip())
        if parsed.get("type") == "message_end":
            message_obj = parsed.get("message")
            if isinstance(message_obj, dict) and message_obj.get("stopReason") == "error":
                err_msg = message_obj.get("errorMessage")
                if isinstance(err_msg, str) and err_msg.strip():
                    errors.append(err_msg.strip())
        if parsed.get("event") == "result":
            result_obj = parsed.get("result")
            if isinstance(result_obj, dict):
                status_val = str(result_obj.get("status") or "").strip().upper()
                if status_val and status_val not in ("SUCCESS", "OK", "COMPLETED"):
                    err_text = result_obj.get("error") or result_obj.get("message") or result_obj.get("response")
                    if isinstance(err_text, str) and err_text.strip():
                        errors.append(err_text.strip())
                    else:
                        errors.append(f"agy result status: {status_val}")
    return errors


def _extract_meaningful_lines(output_text: str) -> list[str]:
    lines: list[str] = []
    for raw_line in output_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith("{") and stripped.endswith("}"):
            continue
        if stripped.startswith("[maestro]"):
            continue
        lines.append(stripped)
    return lines


def _find_best_error_line(output_text: str) -> str | None:
    json_errors = _extract_json_errors(output_text)
    if json_errors:
        return _truncate(json_errors[-1])

    plain_lines = _extract_meaningful_lines(output_text)
    for line in reversed(plain_lines):
        if _ERROR_LINE_PATTERN.search(line):
            return _truncate(line)
    if plain_lines:
        return _truncate(plain_lines[-1])
    return None


def _classify_error_text(
    runner_name: str,
    model: str | None,
    error_text: str,
    exit_code: int | None,
) -> tuple[str, str]:
    if _BINARY_ERROR_PATTERN.search(error_text):
        return (
            f"Runner '{runner_name}' could not be executed: {error_text}",
            f"Verify '{runner_name}' is installed and on PATH, or update [runners.{runner_name}].binary in maestro.toml.",
        )
    if _MODEL_ERROR_PATTERN.search(error_text):
        model_label = model or "(default)"
        return (
            f"Model '{model_label}' was rejected by {runner_name}: {error_text}",
            f"Pick a supported model or update [runners.{runner_name}].models in maestro.toml.",
        )
    if _AUTH_ERROR_PATTERN.search(error_text):
        return (
            f"Authentication error from {runner_name}: {error_text}",
            f"Sign in to {runner_name} on the host machine and verify desktop keyring/session env in /api/health.",
        )
    if _QUOTA_ERROR_PATTERN.search(error_text):
        return (
            f"Quota or rate limit hit for {runner_name}: {error_text}",
            "Switch to another agent/model or wait for the quota window to reset.",
        )
    if _CLI_FLAG_ERROR_PATTERN.search(error_text):
        return (
            f"CLI flag mismatch when invoking {runner_name}: {error_text}",
            f"Check default_flags for [runners.{runner_name}] in maestro.toml.",
        )
    if _SANDBOX_ERROR_PATTERN.search(error_text):
        return (
            f"Permission or sandbox restriction blocked {runner_name}: {error_text}",
            f"Approve the requested action, reply with instructions, or adjust [runners.{runner_name}].default_flags.",
        )
    code_label = f"exit code {exit_code}" if exit_code is not None else "non-zero exit"
    return (
        f"{runner_name} failed ({code_label}): {error_text}",
        "Inspect the summary below or send a follow-up reply to retry with clarification.",
    )


def diagnose_launch_failure(runner_name: str, binary: str, error: Exception) -> RunDiagnosis:
    if isinstance(error, FileNotFoundError):
        return RunDiagnosis(
            failure_reason=f"Runner binary '{binary}' was not found on PATH.",
            remediation_hint=f"Install '{binary}' or update [runners.{runner_name}].binary in maestro.toml.",
            no_changes=True,
        )
    return RunDiagnosis(
        failure_reason=f"Failed to launch '{binary}': {error}",
        remediation_hint=f"Check [runners.{runner_name}] configuration and host permissions.",
        no_changes=True,
    )


def diagnose_run_outcome(
    *,
    runner_name: str,
    model: str | None,
    status: str,
    exit_code: int | None,
    output_text: str,
    changed_files: list[str],
    pending_prompt: str | None = None,
) -> RunDiagnosis:
    no_changes = len(changed_files) == 0
    final_message = extract_final_assistant_message(output_text, runner_name=runner_name)
    action_summary = _truncate(final_message, limit=400) if final_message else None
    denied_tools = _extract_permission_denials(output_text)
    json_errors = _extract_json_errors(output_text)

    if denied_tools:
        tools_label = ", ".join(denied_tools)
        return RunDiagnosis(
            failure_reason=f"{runner_name} could not act because tool permission was denied for: {tools_label}.",
            action_summary=action_summary,
            remediation_hint="Reply below to guide the agent or update runner permission flags in maestro.toml.",
            no_changes=no_changes,
        )

    if status == "failed" or (exit_code is not None and exit_code != 0 and status != "stopped"):
        best_error = _find_best_error_line(output_text)
        if best_error:
            reason, hint = _classify_error_text(runner_name, model, best_error, exit_code)
            return RunDiagnosis(
                failure_reason=reason,
                action_summary=action_summary,
                remediation_hint=hint,
                no_changes=no_changes,
            )
        return RunDiagnosis(
            failure_reason=f"{runner_name} exited with code {exit_code} without producing an error message.",
            action_summary=action_summary,
            remediation_hint="Check that the runner CLI works directly in this repository or reply to retry.",
            no_changes=no_changes,
        )

    if status == "needs_input":
        return RunDiagnosis(
            failure_reason=pending_prompt or f"{runner_name} paused and needs your input before acting.",
            action_summary=action_summary,
            remediation_hint="Send a reply below to continue the session.",
            no_changes=no_changes,
        )

    if status == "completed" and json_errors:
        reason, hint = _classify_error_text(runner_name, model, _truncate(json_errors[-1]), exit_code)
        return RunDiagnosis(
            failure_reason=reason,
            action_summary=action_summary,
            remediation_hint=hint,
            no_changes=no_changes,
        )

    if status == "completed" and no_changes:
        if not output_text.strip():
            return RunDiagnosis(
                failure_reason=f"{runner_name} exited with code 0 but produced no output and made no file changes.",
                action_summary=None,
                remediation_hint="Verify the runner flags and prompt, or send a follow-up reply below.",
                no_changes=True,
            )
        return RunDiagnosis(
            failure_reason=f"{runner_name} completed without modifying any files.",
            action_summary=action_summary,
            remediation_hint="Review what the agent reported above or send a follow-up reply if changes were expected.",
            no_changes=True,
        )

    return RunDiagnosis(
        failure_reason=None,
        action_summary=action_summary,
        remediation_hint=None,
        no_changes=no_changes,
    )
