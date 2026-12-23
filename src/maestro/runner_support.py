from __future__ import annotations

import errno
import json
import os
import signal
import sys
from typing import Mapping

from maestro.config import RunnerConfig


PID_LOCK_FILENAME = "run.pid"
VENV_ENV_VARS_TO_STRIP = (
    "VIRTUAL_ENV",
    "VIRTUAL_ENV_PROMPT",
    "PYTHONHOME",
    "UV_PROJECT_ENVIRONMENT",
)


def _normalized_dir_variants(path_value: str) -> set[str]:
    cleaned = path_value.strip()
    if not cleaned:
        return set()
    expanded = os.path.expanduser(cleaned)
    return {
        os.path.normpath(os.path.abspath(expanded)),
        os.path.normpath(os.path.realpath(expanded)),
    }


def build_runner_env(
    base_env: Mapping[str, str] | None = None,
    *,
    current_prefix: str | None = None,
    current_base_prefix: str | None = None,
) -> dict[str, str]:
    process_env = dict(os.environ if base_env is None else base_env)

    venv_bin_dirs: set[str] = set()
    for env_key in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"):
        venv_root = process_env.get(env_key)
        if venv_root:
            venv_bin_dirs.update(_normalized_dir_variants(os.path.join(venv_root, "bin")))

    resolved_prefix = sys.prefix if current_prefix is None else current_prefix
    resolved_base_prefix = sys.base_prefix if current_base_prefix is None else current_base_prefix
    if resolved_prefix and resolved_prefix != resolved_base_prefix:
        venv_bin_dirs.update(_normalized_dir_variants(os.path.join(resolved_prefix, "bin")))

    for env_key in VENV_ENV_VARS_TO_STRIP:
        process_env.pop(env_key, None)

    raw_path = process_env.get("PATH")
    if raw_path and venv_bin_dirs:
        filtered_entries: list[str] = []
        for entry in raw_path.split(os.pathsep):
            if not entry:
                continue
            if _normalized_dir_variants(entry).intersection(venv_bin_dirs):
                continue
            filtered_entries.append(entry)
        process_env["PATH"] = os.pathsep.join(filtered_entries)

    process_env.setdefault("TERM", "xterm-256color")
    return process_env


def build_continuation_prompt(
    runner_name: str,
    reply_text: str,
    prior_prompt: str | None = None,
    pending_prompt: str | None = None,
    session_id: str | None = None,
) -> str:
    normalized_name = runner_name.strip().lower()
    if normalized_name in ("claude", "codex", "opencode", "pi"):
        return reply_text
    if normalized_name == "agy" and session_id and session_id.strip():
        return reply_text
    context_parts: list[str] = []
    if prior_prompt:
        context_parts.append(f"Previous prompt:\n{prior_prompt}")
    if pending_prompt:
        context_parts.append(f"Previous question:\n{pending_prompt}")
    context_parts.append(f"User reply:\n{reply_text}")
    return "\n\n".join(context_parts)


def build_runner_command(
    runner_name: str,
    runner_config: RunnerConfig,
    prompt: str,
    model: str | None = None,
    continue_session: bool = False,
    session_id: str | None = None,
) -> list[str]:
    effective_model = model if model is not None else runner_config.effective_default_model()
    normalized_name = runner_name.strip().lower()
    cleaned_session_id = session_id.strip() if session_id and session_id.strip() else None

    if normalized_name == "agy":
        command = [runner_config.binary, "-p", prompt]
        if cleaned_session_id:
            command.extend(["--resume", cleaned_session_id])
        elif continue_session:
            command.append("--continue")
        if effective_model:
            command.extend(["--model", effective_model])
        command.extend(runner_config.default_flags)
        return command

    if normalized_name == "claude":
        uses_stream_input = "--input-format" in runner_config.default_flags
        command = [runner_config.binary, "-p"]
        if not uses_stream_input:
            command.append(prompt)
        if cleaned_session_id:
            command.extend(["--resume", cleaned_session_id])
        elif continue_session:
            command.append("--continue")
        if effective_model:
            command.extend(["--model", effective_model])
        command.extend(runner_config.default_flags)
        return command

    if normalized_name == "codex":
        pre_exec_flags: list[str] = []
        exec_flags: list[str] = []
        idx = 0
        while idx < len(runner_config.default_flags):
            flag = runner_config.default_flags[idx]
            if flag in ("--ask-for-approval", "-a"):
                pre_exec_flags.append(flag)
                if idx + 1 < len(runner_config.default_flags):
                    pre_exec_flags.append(runner_config.default_flags[idx + 1])
                    idx += 2
                    continue
            elif flag.startswith("--ask-for-approval="):
                pre_exec_flags.append(flag)
            else:
                exec_flags.append(flag)
            idx += 1
        command = [runner_config.binary, *pre_exec_flags, "exec"]
        if continue_session or cleaned_session_id:
            command.extend(["resume", "--last"])
        if effective_model:
            command.extend(["-m", effective_model])
        command.extend(exec_flags)
        command.append(prompt)
        return command

    if normalized_name == "opencode":
        command = [runner_config.binary, "run"]
        if cleaned_session_id:
            command.extend(["--session", cleaned_session_id])
        elif continue_session:
            command.append("--continue")
        if effective_model:
            command.extend(["--model", effective_model])
        command.extend(runner_config.default_flags)
        command.append(prompt)
        return command

    if normalized_name == "pi":
        command = [runner_config.binary, "-p"]
        if cleaned_session_id:
            command.extend(["--session", cleaned_session_id])
        elif continue_session:
            command.append("--continue")
        if effective_model:
            command.extend(["--model", effective_model])
        command.extend(runner_config.default_flags)
        command.append(prompt)
        return command

    command = [runner_config.binary]
    command.extend(runner_config.default_flags)
    if effective_model:
        command.extend(["--model", effective_model])
    command.append(prompt)
    return command


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as error:
        if error.errno == errno.ESRCH:
            return False
        return True

    stat_path = f"/proc/{pid}/stat"
    if os.path.isfile(stat_path):
        try:
            with open(stat_path, "r", encoding="utf-8") as handle:
                stat_text = handle.read()
            close_paren = stat_text.rfind(")")
            if close_paren != -1:
                fields = stat_text[close_paren + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
        except OSError:
            pass
    return True


def pid_lock_path(repo_state_dir: str) -> str:
    return os.path.join(os.path.abspath(os.path.expanduser(repo_state_dir)), PID_LOCK_FILENAME)


def read_pid_lock(repo_state_dir: str) -> dict | None:
    lock_path = pid_lock_path(repo_state_dir)
    if not os.path.isfile(lock_path):
        return None
    try:
        with open(lock_path, "r", encoding="utf-8") as handle:
            raw_text = handle.read().strip()
        if not raw_text:
            return None
        if raw_text.isdigit():
            return {"pid": int(raw_text), "run_id": None}
        payload = json.loads(raw_text)
        if isinstance(payload, dict) and isinstance(payload.get("pid"), int):
            return payload
        return None
    except Exception:
        return None


def write_pid_lock(repo_state_dir: str, pid: int, run_id: str, started_at: str) -> None:
    os.makedirs(repo_state_dir, exist_ok=True)
    lock_path = pid_lock_path(repo_state_dir)
    payload = {
        "pid": pid,
        "run_id": run_id,
        "started_at": started_at,
    }
    with open(lock_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.write("\n")


def remove_pid_lock(repo_state_dir: str, expected_run_id: str | None = None) -> None:
    lock_path = pid_lock_path(repo_state_dir)
    if not os.path.isfile(lock_path):
        return
    if expected_run_id is not None:
        existing = read_pid_lock(repo_state_dir)
        if existing and existing.get("run_id") not in (None, expected_run_id):
            return
    try:
        os.unlink(lock_path)
    except FileNotFoundError:
        pass


def signal_process_tree(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
        return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass
