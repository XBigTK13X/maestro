from __future__ import annotations

import asyncio
import codecs
from dataclasses import dataclass, field
import errno
import os
import signal
import subprocess
import threading
import time
from typing import Callable

from maestro.claude_control import (
    ClaudeControlRequest,
    build_claude_control_response,
    build_claude_user_message,
    is_claude_result_line,
    is_claude_stream_control_command,
    parse_claude_control_request,
)
from maestro.claude_permissions import match_claude_auto_approve
from maestro.config import MaestroConfig, ResolvedRepo
from maestro.diagnostics import diagnose_launch_failure, diagnose_run_outcome
from maestro.history import (
    RunMetadata,
    RunMode,
    RunStatus,
    capture_git_summary,
    find_run_files,
    format_iso_utc,
    format_timestamp_slug,
    generate_run_id,
    load_run_metadata,
    run_artifact_paths,
    save_run_metadata,
    utc_now,
)
from maestro.input_detector import (
    LivePromptMatch,
    detect_live_prompt,
    detect_post_exit_needs_input,
    extract_session_id,
)
from maestro.job_queue import JobQueueStore, QueuedJob, QueuedJobMode, RepoQueueState
from maestro.pty_io import (
    AnsiStreamNormalizer,
    DEFAULT_PTY_COLS,
    DEFAULT_PTY_ROWS,
    attach_controlling_tty,
    open_pty_pair,
    resolve_action,
    safe_close_fd,
    write_all_fd,
)
from maestro.repo_files import load_persisted_state, parse_prompt_file, scan_repo_state
from maestro.repo_mutations import advance_arrow
from maestro.runner_support import (
    PID_LOCK_FILENAME,
    build_continuation_prompt,
    build_runner_command,
    build_runner_env,
    is_pid_alive,
    read_pid_lock,
    remove_pid_lock,
    signal_process_tree,
    write_pid_lock,
)
from maestro.usage import UsageReport, collect_usage, supports_usage
from maestro.usage_delta import (
    balance_provider_for_run,
    compute_job_usage,
    format_usage_delta_log_line,
    format_usage_log_line,
)


class RepoBusyError(RuntimeError):
    def __init__(self, repo_id: str, active_run_id: str | None = None, pid: int | None = None):
        self.repo_id = repo_id
        self.active_run_id = active_run_id
        self.pid = pid
        details = f"Repository '{repo_id}' already has an active run"
        if active_run_id:
            details = f"{details} ({active_run_id})"
        super().__init__(details)


class UnknownRunnerError(ValueError):
    pass


class NoActiveRunError(RuntimeError):
    def __init__(self, repo_id: str):
        self.repo_id = repo_id
        super().__init__(f"Repository '{repo_id}' does not have an active interactive run")


@dataclass(frozen=True)
class NotificationEvent:
    event_type: str
    repo_id: str
    repo_name: str
    run_id: str
    runner: str
    status: RunStatus
    prompt_snippet: str | None = None
    suggested_actions: tuple[str, ...] = ()
    message: str = ""

    def to_payload(self) -> dict[str, object]:
        return {
            "event_type": self.event_type,
            "repo_id": self.repo_id,
            "repo_name": self.repo_name,
            "run_id": self.run_id,
            "runner": self.runner,
            "status": self.status,
            "prompt_snippet": self.prompt_snippet,
            "suggested_actions": list(self.suggested_actions),
            "message": self.message,
        }


def _format_input_notification_message(
    repo_name: str,
    runner: str,
    status: RunStatus,
    prompt_snippet: str | None,
) -> str:
    state_label = "Waiting for input" if status == "waiting_input" else "Needs input"
    base_message = f"[{repo_name}] ({runner}) {state_label}"
    if prompt_snippet:
        return f"{base_message}: {prompt_snippet}"
    return base_message


@dataclass
class ActiveRun:
    repo: ResolvedRepo
    repo_state_dir: str
    metadata: RunMetadata
    log_path: str
    json_path: str
    process: subprocess.Popen[bytes]
    started_monotonic: float
    master_fd: int | None = None
    done_event: threading.Event = field(default_factory=threading.Event)
    stop_requested: bool = False
    interrupt_requested: bool = False
    monitor_thread: threading.Thread | None = None
    io_lock: threading.Lock = field(default_factory=threading.Lock)
    log_ends_with_newline: bool = True
    on_input_sent: Callable[[], None] | None = None
    usage_before: UsageReport | None = None
    usage_before_thread: threading.Thread | None = None
    is_claude_control: bool = False
    pending_control_request: ClaudeControlRequest | None = None

    def append_log(self, text: str) -> None:
        if not text:
            return
        with self.io_lock:
            self._append_log_unlocked(text)

    def _append_log_unlocked(self, text: str) -> None:
        if not text:
            return
        with open(self.log_path, "a", encoding="utf-8") as log_handle:
            log_handle.write(text)
            log_handle.flush()
        self.log_ends_with_newline = text.endswith("\n")

    def _write_claude_stdin_and_audit(self, payload: bytes, audit_label: str) -> None:
        with self.io_lock:
            stdin_pipe = self.process.stdin
            if stdin_pipe is None or stdin_pipe.closed or self.done_event.is_set() or self.process.poll() is not None:
                raise NoActiveRunError(self.repo.slug)
            try:
                stdin_pipe.write(payload)
                stdin_pipe.flush()
            except OSError as error:
                raise NoActiveRunError(self.repo.slug) from error
            timestamp = format_iso_utc(utc_now())
            prefix = "" if self.log_ends_with_newline else "\n"
            self._append_log_unlocked(f"{prefix}[{timestamp}] [USER INPUT] {audit_label}\n")
        if self.on_input_sent is not None:
            self.on_input_sent()

    def close_stdin_pipe(self) -> None:
        with self.io_lock:
            stdin_pipe = self.process.stdin
            if stdin_pipe is not None and not stdin_pipe.closed:
                try:
                    stdin_pipe.close()
                except OSError:
                    pass

    def _write_pty_and_audit(self, payload: bytes, audit_label: str) -> None:
        with self.io_lock:
            if self.master_fd is None or self.done_event.is_set() or self.process.poll() is not None:
                raise NoActiveRunError(self.repo.slug)
            try:
                write_all_fd(self.master_fd, payload)
            except OSError as error:
                raise NoActiveRunError(self.repo.slug) from error
            timestamp = format_iso_utc(utc_now())
            prefix = "" if self.log_ends_with_newline else "\n"
            self._append_log_unlocked(f"{prefix}[{timestamp}] [USER INPUT] {audit_label}\n")
        if self.on_input_sent is not None:
            self.on_input_sent()

    def send_input(self, text: str, append_newline: bool = True) -> None:
        if self.is_claude_control:
            cleaned = text.strip()
            with self.io_lock:
                pending_req = self.pending_control_request
                if pending_req is not None:
                    self.pending_control_request = None
            if pending_req is not None:
                lowered = cleaned.lower()
                if lowered in ("y", "yes", "allow", "approve"):
                    payload = build_claude_control_response(pending_req, allow=True)
                    self._write_claude_stdin_and_audit(payload, f"allow {pending_req.tool_name}")
                else:
                    deny_reason = "Denied by user" if lowered in ("n", "no", "deny", "reject") else cleaned
                    payload = build_claude_control_response(
                        pending_req,
                        allow=False,
                        deny_message=deny_reason,
                    )
                    self._write_claude_stdin_and_audit(payload, f"deny {pending_req.tool_name}: {deny_reason}")
                return
            payload = build_claude_user_message(cleaned)
            self._write_claude_stdin_and_audit(payload, cleaned)
            return

        payload_text = text
        if append_newline and not payload_text.endswith("\n"):
            payload_text = f"{payload_text}\n"
        display_text = text.rstrip("\r\n")
        self._write_pty_and_audit(payload_text.encode("utf-8"), display_text)

    def send_action(self, action: str) -> None:
        if self.is_claude_control:
            if action == "ctrl_c":
                signal_process_tree(self.process.pid, signal.SIGINT)
                timestamp = format_iso_utc(utc_now())
                prefix = "" if self.log_ends_with_newline else "\n"
                self.append_log(f"{prefix}[{timestamp}] [USER INPUT] ctrl_c\n")
                return
            with self.io_lock:
                pending_req = self.pending_control_request
                if pending_req is not None:
                    self.pending_control_request = None
            if pending_req is None:
                raise ValueError("No pending tool approval request for this Claude run")
            if action in ("accept", "enter"):
                payload = build_claude_control_response(pending_req, allow=True)
                self._write_claude_stdin_and_audit(payload, f"accept (allow {pending_req.tool_name})")
                return
            if action == "reject":
                payload = build_claude_control_response(
                    pending_req,
                    allow=False,
                    deny_message="Denied by user",
                )
                self._write_claude_stdin_and_audit(payload, f"reject (deny {pending_req.tool_name})")
                return
            raise ValueError(f"Unsupported action: {action}")

        raw_bytes, audit_label = resolve_action(action)
        self._write_pty_and_audit(raw_bytes, audit_label)

    def close_master_fd(self) -> None:
        with self.io_lock:
            fd_to_close = self.master_fd
            self.master_fd = None
        safe_close_fd(fd_to_close)


class RunManager:
    def __init__(
        self,
        config: MaestroConfig,
        notification_hook: Callable[[NotificationEvent], None] | None = None,
        track_usage: bool = False,
        usage_collector: Callable[..., UsageReport] | None = None,
    ):
        self._config = config
        self._lock = threading.Lock()
        self._active_runs: dict[str, ActiveRun] = {}
        self._notification_hook = notification_hook
        self._track_usage = track_usage or (usage_collector is not None)
        self._usage_collector = usage_collector if usage_collector is not None else collect_usage
        self._queue = JobQueueStore()
        self._shutting_down = threading.Event()

    def _capture_runner_usage(
        self,
        runner_name: str,
        repo_path: str,
        model: str | None = None,
    ) -> UsageReport | None:
        if not self._track_usage:
            return None
        runner_config = self._config.runners.get(runner_name)
        if runner_config is None:
            return None
        try:
            balance_provider = balance_provider_for_run(runner_name, model)
            if balance_provider is not None:
                if self._usage_collector is collect_usage:
                    return self._usage_collector(
                        tools=[],
                        binaries={},
                        cwd=repo_path,
                        include_balances=True,
                        balance_providers=[balance_provider],
                    )
                return self._usage_collector(
                    tools=[],
                    binaries={},
                    cwd=repo_path,
                    include_balances=True,
                )
            if not supports_usage(runner_name):
                return None
            return self._usage_collector(
                tools=[runner_name],
                binaries={runner_name: runner_config.binary},
                cwd=repo_path,
            )
        except Exception:
            return None

    def get_queue_state(self, repo_id: str) -> RepoQueueState:
        return self._queue.get_state(repo_id)

    def remove_queued_job(self, repo_id: str, job_id: str) -> bool:
        return self._queue.remove(repo_id, job_id)

    def clear_queue(self, repo_id: str) -> int:
        return self._queue.clear(repo_id)

    def _resolve_queued_job_prompt(
        self,
        repo: ResolvedRepo,
        job: QueuedJob,
    ) -> tuple[str | None, str | None, int | None, str | None]:
        repo_state_dir = self._config.repo_state_dir(repo.slug)
        if job.mode == "feedback":
            cleaned = (job.prompt or "").strip()
            if not cleaned:
                return None, None, None, "Queued feedback prompt was empty."
            return cleaned, None, None, None

        if job.mode == "advance_and_run":
            advance_result = advance_arrow(
                repo.path,
                target_file=job.target_file,
                state_dir=repo_state_dir,
                advance_to_next_file=job.advance_to_next_file,
                prompt_file=repo.prompt_file,
            )
            if advance_result.action in ("no_prompt_files", "file_completed") or not advance_result.current_prompt:
                return None, None, None, f"Queue stopped: {advance_result.action}"
            return (
                advance_result.current_prompt,
                advance_result.active_file,
                advance_result.current_line,
                None,
            )

        if job.target_file is not None:
            persisted = load_persisted_state(repo_state_dir)
            parsed_file = parse_prompt_file(
                repo.path,
                job.target_file,
                completed_files=set(persisted.completed_files),
                remembered_arrow_style=persisted.arrow_styles.get(job.target_file),
            )
            if parsed_file.current_line is not None and parsed_file.current_prompt:
                return parsed_file.current_prompt, parsed_file.rel_path, parsed_file.current_line, None
            if not job.initialize_if_unset:
                return None, None, None, f"No arrow set in {parsed_file.rel_path}"
            advance_result = advance_arrow(
                repo.path,
                target_file=parsed_file.rel_path,
                state_dir=repo_state_dir,
                prompt_file=repo.prompt_file,
            )
            if advance_result.action == "file_completed" or not advance_result.current_prompt:
                return None, None, None, f"File completed: {advance_result.completed_file}"
            return (
                advance_result.current_prompt,
                advance_result.active_file,
                advance_result.current_line,
                None,
            )

        repo_state = scan_repo_state(
            repo.path,
            state_dir=repo_state_dir,
            prompt_file=repo.prompt_file,
            markdown_dir=repo.markdown_dir,
        )
        if not repo_state.prompt_files:
            return None, None, None, "No prompt files found in repository."
        if repo_state.active_prompt_file and repo_state.current_prompt:
            return (
                repo_state.current_prompt,
                repo_state.active_prompt_file,
                repo_state.current_line,
                None,
            )
        if not job.initialize_if_unset:
            return None, None, None, "No arrow is currently set."
        advance_result = advance_arrow(
            repo.path,
            target_file=None,
            state_dir=repo_state_dir,
            prompt_file=repo.prompt_file,
        )
        if advance_result.action in ("no_prompt_files", "file_completed") or not advance_result.current_prompt:
            return None, None, None, f"Queue stopped: {advance_result.action}"
        return (
            advance_result.current_prompt,
            advance_result.active_file,
            advance_result.current_line,
            None,
        )

    def _start_next_queued_job(self, repo: ResolvedRepo) -> RunMetadata | None:
        while True:
            next_job = self._queue.pop_next(repo.slug)
            if next_job is None:
                return None
            try:
                prompt_text, prompt_rel_path, prompt_line, skip_reason = self._resolve_queued_job_prompt(
                    repo,
                    next_job,
                )
            except Exception as error:
                self._queue.pause(repo.slug, f"Could not prepare queued job: {error}")
                return None
            if skip_reason or not prompt_text:
                self._queue.pause(repo.slug, skip_reason or "Queued job had no prompt text.")
                return None
            try:
                return self.start_run(
                    repo=repo,
                    runner_name=next_job.runner,
                    prompt_text=prompt_text,
                    mode=next_job.mode,
                    model=next_job.model,
                    prompt_rel_path=prompt_rel_path,
                    prompt_line=prompt_line,
                    continue_session=next_job.continue_session,
                )
            except Exception as error:
                self._queue.pause(repo.slug, f"Queued job failed to start: {error}")
                return None

    def enqueue_or_start_job(
        self,
        repo: ResolvedRepo,
        *,
        mode: QueuedJobMode,
        runner_name: str,
        model: str | None = None,
        prompt: str | None = None,
        target_file: str | None = None,
        advance_to_next_file: bool = False,
        initialize_if_unset: bool = True,
        continue_session: bool = False,
    ) -> tuple[str, RunMetadata | None, QueuedJob | None, str | None]:
        if runner_name not in self._config.runners:
            raise UnknownRunnerError(f"Unknown runner: {runner_name}")

        job = self._queue.enqueue(
            repo_id=repo.slug,
            mode=mode,
            runner=runner_name,
            model=model,
            prompt=prompt,
            target_file=target_file,
            advance_to_next_file=advance_to_next_file,
            initialize_if_unset=initialize_if_unset,
            continue_session=continue_session,
        )
        queue_state = self._queue.get_state(repo.slug)
        if self.is_repo_running(repo.slug) or queue_state.paused:
            return "QUEUED", None, job, None

        started = self._start_next_queued_job(repo)
        if started is not None:
            return "STARTED", started, None, None
        refreshed_state = self._queue.get_state(repo.slug)
        return "SKIPPED", None, None, refreshed_state.pause_reason

    def resume_queue(self, repo: ResolvedRepo) -> RunMetadata | None:
        self._queue.resume(repo.slug)
        if self.is_repo_running(repo.slug):
            return None
        return self._start_next_queued_job(repo)

    def update_config(self, config: MaestroConfig) -> None:
        with self._lock:
            self._config = config

    def set_notification_hook(
        self,
        notification_hook: Callable[[NotificationEvent], None] | None,
    ) -> None:
        with self._lock:
            self._notification_hook = notification_hook

    def _emit_notification(self, event: NotificationEvent) -> None:
        with self._lock:
            hook = self._notification_hook
        if hook is None:
            return
        try:
            hook(event)
        except Exception:
            pass

    def _transition_to_waiting_input(
        self,
        active_run: ActiveRun,
        match: LivePromptMatch,
    ) -> None:
        with self._lock:
            if active_run.done_event.is_set() or active_run.stop_requested:
                return
            if (
                active_run.metadata.status == "waiting_input"
                and active_run.metadata.pending_prompt == match.pending_prompt
            ):
                return
            active_run.metadata.status = "waiting_input"
            active_run.metadata.pending_prompt = match.pending_prompt
            active_run.metadata.suggested_actions = list(match.suggested_actions)
            snapshot = active_run.metadata.model_copy(deep=True)
            save_run_metadata(active_run.json_path, snapshot)

        self._emit_notification(
            NotificationEvent(
                event_type="input_needed",
                repo_id=active_run.repo.slug,
                repo_name=active_run.repo.name,
                run_id=snapshot.run_id,
                runner=snapshot.runner,
                status="waiting_input",
                prompt_snippet=match.pending_prompt,
                suggested_actions=match.suggested_actions,
                message=_format_input_notification_message(
                    repo_name=active_run.repo.name,
                    runner=snapshot.runner,
                    status="waiting_input",
                    prompt_snippet=match.pending_prompt,
                ),
            )
        )

    def _transition_waiting_to_running(self, active_run: ActiveRun) -> None:
        with self._lock:
            if active_run.done_event.is_set():
                return
            if active_run.metadata.status != "waiting_input":
                return
            active_run.metadata.status = "running"
            active_run.metadata.pending_prompt = None
            active_run.metadata.suggested_actions = []
            snapshot = active_run.metadata.model_copy(deep=True)
            save_run_metadata(active_run.json_path, snapshot)

    def _reconcile_pid_lock(self, repo_state_dir: str) -> dict | None:
        lock_info = read_pid_lock(repo_state_dir)
        if lock_info is None:
            return None
        pid = lock_info.get("pid")
        if isinstance(pid, int) and is_pid_alive(pid):
            return lock_info
        stale_run_id = lock_info.get("run_id")
        if isinstance(stale_run_id, str) and stale_run_id:
            located = find_run_files(repo_state_dir, stale_run_id)
            if located is not None:
                _log_path, json_path = located
                try:
                    existing = load_run_metadata(json_path)
                    if existing.status in ("running", "waiting_input"):
                        existing.status = "failed"
                        existing.finished_at = format_iso_utc(utc_now())
                        save_run_metadata(json_path, existing)
                except Exception:
                    pass
        remove_pid_lock(repo_state_dir)
        return None

    def is_repo_running(self, repo_id: str) -> bool:
        with self._lock:
            active = self._active_runs.get(repo_id)
            if active is not None and not active.done_event.is_set():
                return True
        repo_state_dir = self._config.repo_state_dir(repo_id)
        return self._reconcile_pid_lock(repo_state_dir) is not None

    def get_active_run_handle(self, repo_id: str) -> ActiveRun | None:
        with self._lock:
            active = self._active_runs.get(repo_id)
            if active is not None and not active.done_event.is_set():
                return active
        return None

    def get_active_run(self, repo_id: str) -> RunMetadata | None:
        with self._lock:
            active = self._active_runs.get(repo_id)
            if active is not None and not active.done_event.is_set():
                return active.metadata.model_copy(deep=True)
        repo_state_dir = self._config.repo_state_dir(repo_id)
        lock_info = self._reconcile_pid_lock(repo_state_dir)
        if lock_info and isinstance(lock_info.get("run_id"), str):
            located = find_run_files(repo_state_dir, lock_info["run_id"])
            if located is not None:
                try:
                    return load_run_metadata(located[1])
                except Exception:
                    return None
        return None

    def ensure_repo_idle(self, repo_id: str) -> None:
        with self._lock:
            active = self._active_runs.get(repo_id)
            if active is not None and not active.done_event.is_set():
                raise RepoBusyError(
                    repo_id=repo_id,
                    active_run_id=active.metadata.run_id,
                    pid=active.metadata.pid,
                )
        repo_state_dir = self._config.repo_state_dir(repo_id)
        lock_info = self._reconcile_pid_lock(repo_state_dir)
        if lock_info is not None:
            raise RepoBusyError(
                repo_id=repo_id,
                active_run_id=lock_info.get("run_id"),
                pid=lock_info.get("pid"),
            )

    def send_input(self, repo_id: str, text: str, append_newline: bool = True) -> None:
        active_run = self.get_active_run_handle(repo_id)
        if active_run is None:
            raise NoActiveRunError(repo_id)
        active_run.send_input(text, append_newline=append_newline)

    def send_action(self, repo_id: str, action: str) -> None:
        active_run = self.get_active_run_handle(repo_id)
        if active_run is None:
            raise NoActiveRunError(repo_id)
        active_run.send_action(action)

    def start_run(
        self,
        repo: ResolvedRepo,
        runner_name: str,
        prompt_text: str,
        mode: RunMode,
        *,
        model: str | None = None,
        prompt_rel_path: str | None = None,
        prompt_line: int | None = None,
        continue_session: bool = False,
        session_id: str | None = None,
    ) -> RunMetadata:
        runner_config = self._config.runners.get(runner_name)
        if runner_config is None:
            raise UnknownRunnerError(f"Unknown runner: {runner_name}")

        effective_model = model if model is not None else runner_config.effective_default_model()
        command = build_runner_command(
            runner_name=runner_name,
            runner_config=runner_config,
            prompt=prompt_text,
            model=effective_model,
            continue_session=continue_session,
            session_id=session_id,
        )

        repo_state_dir = self._config.repo_state_dir(repo.slug)

        with self._lock:
            existing_active = self._active_runs.get(repo.slug)
            if existing_active is not None and not existing_active.done_event.is_set():
                raise RepoBusyError(
                    repo_id=repo.slug,
                    active_run_id=existing_active.metadata.run_id,
                    pid=existing_active.metadata.pid,
                )

            lock_info = self._reconcile_pid_lock(repo_state_dir)
            if lock_info is not None:
                raise RepoBusyError(
                    repo_id=repo.slug,
                    active_run_id=lock_info.get("run_id"),
                    pid=lock_info.get("pid"),
                )

            os.makedirs(repo_state_dir, exist_ok=True)
            started_dt = utc_now()
            started_iso = format_iso_utc(started_dt)
            timestamp_slug = format_timestamp_slug(started_dt)
            run_id = generate_run_id()
            log_path, json_path = run_artifact_paths(repo_state_dir, timestamp_slug, run_id)

            metadata = RunMetadata(
                run_id=run_id,
                repo_id=repo.slug,
                started_at=started_iso,
                status="running",
                runner=runner_name,
                model=effective_model,
                mode=mode,
                prompt_rel_path=prompt_rel_path,
                prompt_line=prompt_line,
                prompt_text=prompt_text,
                command=command,
                log_file=os.path.basename(log_path),
                metadata_file=os.path.basename(json_path),
            )

            with open(log_path, "w", encoding="utf-8") as handle:
                handle.write("")

            use_claude_control = is_claude_stream_control_command(runner_name, command)
            master_fd: int | None = None
            slave_fd: int | None = None
            try:
                process_env = build_runner_env()
                if use_claude_control:
                    process = subprocess.Popen(
                        command,
                        cwd=repo.path,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=process_env,
                        start_new_session=True,
                        close_fds=True,
                    )
                    if process.stdin is not None:
                        process.stdin.write(build_claude_user_message(prompt_text))
                        process.stdin.flush()
                else:
                    master_fd, slave_fd = open_pty_pair(rows=DEFAULT_PTY_ROWS, cols=DEFAULT_PTY_COLS)
                    process = subprocess.Popen(
                        command,
                        cwd=repo.path,
                        stdin=slave_fd,
                        stdout=slave_fd,
                        stderr=slave_fd,
                        env=process_env,
                        start_new_session=True,
                        preexec_fn=attach_controlling_tty,
                        close_fds=True,
                    )
            except Exception as error:
                safe_close_fd(slave_fd)
                safe_close_fd(master_fd)
                launch_diag = diagnose_launch_failure(runner_name, runner_config.binary, error)
                metadata.status = "failed"
                metadata.finished_at = format_iso_utc(utc_now())
                metadata.duration_seconds = 0.0
                metadata.failure_reason = launch_diag.failure_reason
                metadata.remediation_hint = launch_diag.remediation_hint
                metadata.no_changes = True
                save_run_metadata(json_path, metadata)
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(f"Failed to launch process: {error}\n")
                raise
            finally:
                safe_close_fd(slave_fd)

            if master_fd is not None:
                os.set_blocking(master_fd, False)
            metadata.pid = process.pid
            write_pid_lock(repo_state_dir, process.pid, run_id, started_iso)
            save_run_metadata(json_path, metadata)

            active_run = ActiveRun(
                repo=repo,
                repo_state_dir=repo_state_dir,
                metadata=metadata,
                log_path=log_path,
                json_path=json_path,
                process=process,
                started_monotonic=time.monotonic(),
                master_fd=master_fd,
                is_claude_control=use_claude_control,
            )
            active_run.on_input_sent = lambda current_run=active_run: self._transition_waiting_to_running(current_run)
            if self._track_usage:
                before_thread = threading.Thread(
                    target=self._capture_before_usage_async,
                    args=(active_run,),
                    name=f"maestro-usage-before-{repo.slug}-{run_id}",
                    daemon=True,
                )
                active_run.usage_before_thread = before_thread
                before_thread.start()
            monitor_thread = threading.Thread(
                target=self._monitor_run,
                args=(active_run,),
                name=f"maestro-run-{repo.slug}-{run_id}",
                daemon=True,
            )
            active_run.monitor_thread = monitor_thread
            self._active_runs[repo.slug] = active_run
            monitor_thread.start()

            return metadata.model_copy(deep=True)

    def _capture_before_usage_async(self, active_run: ActiveRun) -> None:
        usage_before = self._capture_runner_usage(
            active_run.metadata.runner,
            active_run.repo.path,
            model=active_run.metadata.model,
        )
        if usage_before is None:
            return
        active_run.usage_before = usage_before
        before_log_line = format_usage_log_line(
            "before",
            usage_before,
            runner_name=active_run.metadata.runner,
            model=active_run.metadata.model,
        )
        if before_log_line:
            prefix = "" if active_run.log_ends_with_newline else "\n"
            active_run.append_log(f"{prefix}{before_log_line}")

    async def _stream_pty_output(self, active_run: ActiveRun) -> str:
        master_fd = active_run.master_fd
        if master_fd is None:
            return ""

        loop = asyncio.get_running_loop()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        normalizer = AnsiStreamNormalizer()
        eof_event = asyncio.Event()
        output_event = asyncio.Event()
        idle_seconds = self._config.runner_io.idle_prompt_seconds
        pty_chunks: list[str] = []
        tail_buffer = ""
        last_output_time = time.monotonic()
        total_chars = 0
        evaluated_at_chars = -1

        def on_readable() -> None:
            nonlocal tail_buffer, last_output_time, total_chars
            while True:
                try:
                    raw_chunk = os.read(master_fd, 4096)
                except BlockingIOError:
                    return
                except OSError as error:
                    if error.errno in (errno.EIO, errno.EBADF):
                        loop.remove_reader(master_fd)
                        eof_event.set()
                        return
                    raise

                if not raw_chunk:
                    loop.remove_reader(master_fd)
                    eof_event.set()
                    return

                decoded = decoder.decode(raw_chunk, final=False)
                cleaned = normalizer.feed(decoded)
                if cleaned:
                    active_run.append_log(cleaned)
                    pty_chunks.append(cleaned)
                    tail_buffer = (tail_buffer + cleaned)[-8192:]
                    total_chars += len(cleaned)
                    last_output_time = time.monotonic()
                    output_event.set()
                    if active_run.metadata.status == "waiting_input":
                        self._transition_waiting_to_running(active_run)

        loop.add_reader(master_fd, on_readable)
        try:
            while not eof_event.is_set():
                output_event.clear()
                if total_chars > 0 and evaluated_at_chars != total_chars:
                    elapsed = time.monotonic() - last_output_time
                    remaining = idle_seconds - elapsed
                    if remaining <= 0:
                        evaluated_at_chars = total_chars
                        match = detect_live_prompt(tail_buffer)
                        if match is not None:
                            self._transition_to_waiting_input(active_run, match)
                        continue
                    wait_tasks = [
                        asyncio.create_task(eof_event.wait()),
                        asyncio.create_task(output_event.wait()),
                    ]
                    _done, pending = await asyncio.wait(
                        wait_tasks,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for pending_task in pending:
                        pending_task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                else:
                    wait_tasks = [
                        asyncio.create_task(eof_event.wait()),
                        asyncio.create_task(output_event.wait()),
                    ]
                    _done, pending = await asyncio.wait(
                        wait_tasks,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for pending_task in pending:
                        pending_task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
        finally:
            try:
                loop.remove_reader(master_fd)
            except Exception:
                pass
            trailing_decoded = decoder.decode(b"", final=True)
            trailing_cleaned = normalizer.feed(trailing_decoded) + normalizer.flush()
            if trailing_cleaned:
                active_run.append_log(trailing_cleaned)
                pty_chunks.append(trailing_cleaned)

        return "".join(pty_chunks)

    def _stream_claude_control_output(self, active_run: ActiveRun) -> str:
        stdout_pipe = active_run.process.stdout
        if stdout_pipe is None:
            return ""
        chunks: list[str] = []
        try:
            for raw_bytes in iter(stdout_pipe.readline, b""):
                line_text = raw_bytes.decode("utf-8", errors="replace")
                active_run.append_log(line_text)
                chunks.append(line_text)
                control_req = parse_claude_control_request(line_text)
                if control_req is not None:
                    matched_rule = match_claude_auto_approve(
                        control_req.tool_name,
                        control_req.tool_input,
                        active_run.repo.path,
                    )
                    if matched_rule is not None:
                        allow_payload = build_claude_control_response(control_req, allow=True)
                        with active_run.io_lock:
                            stdin_pipe = active_run.process.stdin
                            if stdin_pipe is not None and not stdin_pipe.closed:
                                stdin_pipe.write(allow_payload)
                                stdin_pipe.flush()
                            prefix = "" if active_run.log_ends_with_newline else "\n"
                            active_run._append_log_unlocked(
                                f"{prefix}[maestro] auto-approved {control_req.tool_name} ({matched_rule})\n"
                            )
                        continue
                    with active_run.io_lock:
                        active_run.pending_control_request = control_req
                    self._transition_to_waiting_input(
                        active_run,
                        LivePromptMatch(
                            pending_prompt=control_req.prompt_text,
                            reason="claude_permission",
                            suggested_actions=("accept", "reject"),
                        ),
                    )
                    continue
                if active_run.metadata.status == "waiting_input":
                    with active_run.io_lock:
                        has_pending = active_run.pending_control_request is not None
                    if not has_pending:
                        self._transition_waiting_to_running(active_run)
                if is_claude_result_line(line_text):
                    active_run.close_stdin_pipe()
        finally:
            try:
                stdout_pipe.close()
            except OSError:
                pass
            active_run.close_stdin_pipe()
        return "".join(chunks)

    def _monitor_run(self, active_run: ActiveRun) -> None:
        exit_code: int | None = None
        pty_output = ""
        try:
            if active_run.is_claude_control:
                pty_output = self._stream_claude_control_output(active_run)
            else:
                pty_output = asyncio.run(self._stream_pty_output(active_run))
            exit_code = active_run.process.wait()
        except Exception as error:
            try:
                active_run.append_log(f"\n[maestro] stream error: {error}\n")
            except Exception:
                pass
            if active_run.process.poll() is None:
                exit_code = active_run.process.wait()
            else:
                exit_code = active_run.process.returncode
        finally:
            active_run.close_master_fd()
            finished_dt = utc_now()
            duration_seconds = round(max(0.0, time.monotonic() - active_run.started_monotonic), 3)
            git_summary = capture_git_summary(active_run.repo.path)

            if not pty_output and os.path.isfile(active_run.log_path):
                try:
                    with open(active_run.log_path, "r", encoding="utf-8", errors="replace") as handle:
                        pty_output = handle.read()
                except OSError:
                    pty_output = ""

            detected_session_id: str | None = None
            detected_pending_prompt: str | None = None

            if active_run.stop_requested:
                final_status: RunStatus = "stopped"
                detected_session_id = extract_session_id(
                    pty_output,
                    runner_name=active_run.metadata.runner,
                )
            elif exit_code == 0:
                post_exit = detect_post_exit_needs_input(
                    pty_output,
                    runner_name=active_run.metadata.runner,
                )
                detected_session_id = post_exit.session_id
                if post_exit.needs_input:
                    final_status = "needs_input"
                    detected_pending_prompt = post_exit.pending_prompt
                else:
                    final_status = "completed"
            else:
                final_status = "failed"
                detected_session_id = extract_session_id(
                    pty_output,
                    runner_name=active_run.metadata.runner,
                )

            if self._shutting_down.is_set():
                usage_after = None
            else:
                if active_run.usage_before_thread is not None:
                    active_run.usage_before_thread.join(timeout=15.0)
                usage_after = self._capture_runner_usage(
                    active_run.metadata.runner,
                    active_run.repo.path,
                    model=active_run.metadata.model,
                )
            final_usage = compute_job_usage(
                active_run.usage_before,
                usage_after,
                runner_name=active_run.metadata.runner,
                model=active_run.metadata.model,
            )
            after_log_line = format_usage_log_line(
                "after",
                usage_after,
                runner_name=active_run.metadata.runner,
                model=active_run.metadata.model,
            )
            delta_log_line = format_usage_delta_log_line(final_usage)
            if after_log_line:
                prefix = "" if active_run.log_ends_with_newline else "\n"
                active_run.append_log(f"{prefix}{after_log_line}")
            if delta_log_line:
                prefix = "" if active_run.log_ends_with_newline else "\n"
                active_run.append_log(f"{prefix}{delta_log_line}")

            diagnosis = diagnose_run_outcome(
                runner_name=active_run.metadata.runner,
                model=active_run.metadata.model,
                status=final_status,
                exit_code=exit_code,
                output_text=pty_output,
                changed_files=git_summary.changed_files,
                pending_prompt=detected_pending_prompt,
            )

            with self._lock:
                active_run.metadata.finished_at = format_iso_utc(finished_dt)
                active_run.metadata.duration_seconds = duration_seconds
                active_run.metadata.exit_code = exit_code
                active_run.metadata.status = final_status
                active_run.metadata.session_id = detected_session_id
                active_run.metadata.pending_prompt = detected_pending_prompt
                active_run.metadata.suggested_actions = []
                active_run.metadata.failure_reason = diagnosis.failure_reason
                active_run.metadata.action_summary = diagnosis.action_summary
                active_run.metadata.remediation_hint = diagnosis.remediation_hint
                active_run.metadata.no_changes = diagnosis.no_changes
                active_run.metadata.usage = final_usage
                active_run.metadata.git_summary = git_summary
                final_metadata = active_run.metadata.model_copy(deep=True)

                save_run_metadata(active_run.json_path, final_metadata)
                remove_pid_lock(active_run.repo_state_dir, expected_run_id=final_metadata.run_id)
                if self._active_runs.get(active_run.repo.slug) is active_run:
                    del self._active_runs[active_run.repo.slug]
                active_run.done_event.set()

            if final_status == "needs_input":
                self._emit_notification(
                    NotificationEvent(
                        event_type="input_needed",
                        repo_id=active_run.repo.slug,
                        repo_name=active_run.repo.name,
                        run_id=final_metadata.run_id,
                        runner=final_metadata.runner,
                        status="needs_input",
                        prompt_snippet=detected_pending_prompt,
                        message=_format_input_notification_message(
                            repo_name=active_run.repo.name,
                            runner=final_metadata.runner,
                            status="needs_input",
                            prompt_snippet=detected_pending_prompt,
                        ),
                    )
                )

            if final_status == "completed":
                self._start_next_queued_job(active_run.repo)
            elif not active_run.interrupt_requested and self._queue.count(active_run.repo.slug) > 0:
                pause_reason = (
                    diagnosis.failure_reason
                    or f"Previous run ended with status '{final_status}'."
                )
                self._queue.pause(active_run.repo.slug, pause_reason)

    def continue_run(
        self,
        repo: ResolvedRepo,
        previous_run: RunMetadata,
        reply_text: str,
    ) -> RunMetadata:
        continuation_prompt = build_continuation_prompt(
            runner_name=previous_run.runner,
            reply_text=reply_text,
            prior_prompt=previous_run.prompt_text,
            pending_prompt=previous_run.pending_prompt,
            session_id=previous_run.session_id,
        )
        return self.start_run(
            repo=repo,
            runner_name=previous_run.runner,
            prompt_text=continuation_prompt,
            mode="continuation",
            model=previous_run.model,
            prompt_rel_path=previous_run.prompt_rel_path,
            prompt_line=previous_run.prompt_line,
            continue_session=True,
            session_id=previous_run.session_id,
        )

    def interrupt_and_continue(
        self,
        repo: ResolvedRepo,
        run_id: str,
        prompt_text: str,
        timeout_seconds: float = 10.0,
    ) -> tuple[RunMetadata, RunMetadata]:
        with self._lock:
            active_run = self._active_runs.get(repo.slug)
            if active_run is not None and not active_run.done_event.is_set():
                if active_run.metadata.run_id != run_id:
                    raise NoActiveRunError(repo.slug)
                active_run.interrupt_requested = True
            else:
                active_run = None

        if active_run is None:
            active_meta = self.get_active_run(repo.slug)
            if active_meta is None or active_meta.run_id != run_id:
                raise NoActiveRunError(repo.slug)

        stopped_meta = self.stop_run(repo.slug, timeout_seconds=timeout_seconds, force=False)
        if stopped_meta is None:
            raise NoActiveRunError(repo.slug)

        continued_meta = self.continue_run(
            repo=repo,
            previous_run=stopped_meta,
            reply_text=prompt_text,
        )
        return stopped_meta, continued_meta

    def stop_run(
        self,
        repo_id: str,
        timeout_seconds: float = 5.0,
        *,
        force: bool = False,
    ) -> RunMetadata | None:
        with self._lock:
            active_run = self._active_runs.get(repo_id)
            if active_run is not None:
                active_run.stop_requested = True

        if active_run is not None:
            active_run.close_stdin_pipe()
            pid = active_run.process.pid
            if active_run.process.poll() is None:
                if force:
                    signal_process_tree(pid, signal.SIGKILL)
                else:
                    signal_process_tree(pid, signal.SIGTERM)
                    deadline = time.monotonic() + timeout_seconds
                    while active_run.process.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    if active_run.process.poll() is None:
                        signal_process_tree(pid, signal.SIGKILL)
            active_run.done_event.wait(timeout=max(1.0, timeout_seconds))
            active_run.close_master_fd()
            return active_run.metadata.model_copy(deep=True)

        repo_state_dir = self._config.repo_state_dir(repo_id)
        lock_info = self._reconcile_pid_lock(repo_state_dir)
        if lock_info is not None:
            orphan_pid = lock_info.get("pid")
            orphan_run_id = lock_info.get("run_id")
            if isinstance(orphan_pid, int) and is_pid_alive(orphan_pid):
                if force:
                    signal_process_tree(orphan_pid, signal.SIGKILL)
                else:
                    signal_process_tree(orphan_pid, signal.SIGTERM)
                    deadline = time.monotonic() + timeout_seconds
                    while is_pid_alive(orphan_pid) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    if is_pid_alive(orphan_pid):
                        signal_process_tree(orphan_pid, signal.SIGKILL)

            remove_pid_lock(repo_state_dir)
            if isinstance(orphan_run_id, str) and orphan_run_id:
                located = find_run_files(repo_state_dir, orphan_run_id)
                if located is not None:
                    try:
                        metadata = load_run_metadata(located[1])
                        metadata.status = "stopped"
                        metadata.finished_at = format_iso_utc(utc_now())
                        save_run_metadata(located[1], metadata)
                        return metadata
                    except Exception:
                        return None
            return None

        if force:
            return self.dismiss_last_run(repo_id)

        return None

    def dismiss_last_run(self, repo_id: str) -> RunMetadata | None:
        if self.is_repo_running(repo_id):
            return self.stop_run(repo_id, force=True)
        repo_state_dir = self._config.repo_state_dir(repo_id)
        from maestro.history import list_runs

        runs = list_runs(repo_state_dir)
        if not runs:
            return None
        latest = runs[0]
        if latest.status not in ("failed", "needs_input", "running", "waiting_input"):
            return None
        located = find_run_files(repo_state_dir, latest.run_id)
        if located is None:
            return None
        latest.status = "stopped"
        if latest.finished_at is None:
            latest.finished_at = format_iso_utc(utc_now())
        save_run_metadata(located[1], latest)
        remove_pid_lock(repo_state_dir, expected_run_id=latest.run_id)
        self._queue.resume(repo_id)
        return latest

    def wait_for_run(self, repo_id: str, timeout_seconds: float = 10.0) -> RunMetadata | None:
        with self._lock:
            active_run = self._active_runs.get(repo_id)
        if active_run is None:
            return None
        active_run.done_event.wait(timeout=timeout_seconds)
        return active_run.metadata.model_copy(deep=True)

    def shutdown(self, timeout_seconds: float = 3.0) -> None:
        self._shutting_down.set()
        with self._lock:
            active_runs = list(self._active_runs.values())
            for active_run in active_runs:
                active_run.stop_requested = True

        for active_run in active_runs:
            active_run.close_stdin_pipe()
            if active_run.process.poll() is None:
                signal_process_tree(active_run.process.pid, signal.SIGTERM)

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if all(active_run.process.poll() is not None for active_run in active_runs):
                break
            time.sleep(0.05)

        for active_run in active_runs:
            if active_run.process.poll() is None:
                signal_process_tree(active_run.process.pid, signal.SIGKILL)

        for active_run in active_runs:
            active_run.done_event.wait(timeout=1.0)
            active_run.close_master_fd()


__all__ = [
    "ActiveRun",
    "NoActiveRunError",
    "NotificationEvent",
    "PID_LOCK_FILENAME",
    "RepoBusyError",
    "RunManager",
    "UnknownRunnerError",
    "build_continuation_prompt",
    "build_runner_command",
]
