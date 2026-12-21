from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import subprocess
import tempfile
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field

from maestro.repo_files import STATE_FILENAME


RunStatus = Literal["running", "waiting_input", "needs_input", "completed", "failed", "stopped"]
RunMode = Literal["run_current", "advance_and_run", "feedback", "continuation"]


class GitSummary(BaseModel):
    status_short: str = ""
    diff_stat: str = ""
    changed_files: list[str] = Field(default_factory=list)


class PeriodUsageDelta(BaseModel):
    period: str
    before_used: float | None = None
    after_used: float | None = None
    spent: float | None = None
    reset: str | None = None


class ServiceUsageDelta(BaseModel):
    service: str
    periods: list[PeriodUsageDelta] = Field(default_factory=list)


class BalanceUsageDelta(BaseModel):
    service: str
    currency: str | None = None
    before_total: float | None = None
    after_total: float | None = None
    spent: float | None = None
    before_summary: str | None = None
    after_summary: str | None = None


class JobUsage(BaseModel):
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    delta: list[ServiceUsageDelta] = Field(default_factory=list)
    balance_delta: list[BalanceUsageDelta] = Field(default_factory=list)


class RunMetadata(BaseModel):
    run_id: str
    repo_id: str
    started_at: str
    finished_at: str | None = None
    duration_seconds: float | None = None
    status: RunStatus
    exit_code: int | None = None
    runner: str
    model: str | None = None
    mode: RunMode
    prompt_rel_path: str | None = None
    prompt_line: int | None = None
    prompt_text: str
    command: list[str] = Field(default_factory=list)
    log_file: str
    metadata_file: str
    pid: int | None = None
    session_id: str | None = None
    pending_prompt: str | None = None
    suggested_actions: list[str] = Field(default_factory=list)
    failure_reason: str | None = None
    action_summary: str | None = None
    remediation_hint: str | None = None
    no_changes: bool = False
    usage: JobUsage | None = None
    git_summary: GitSummary = Field(default_factory=GitSummary)


class RunDetail(BaseModel):
    metadata: RunMetadata
    log_content: str
    log_offset: int = 0


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def format_timestamp_slug(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def generate_run_id() -> str:
    return uuid.uuid4().hex[:12]


def run_artifact_paths(
    repo_state_dir: str,
    timestamp_slug: str,
    run_id: str,
) -> tuple[str, str]:
    abs_dir = os.path.abspath(os.path.expanduser(repo_state_dir))
    base_name = f"{timestamp_slug}_{run_id}"
    log_path = os.path.join(abs_dir, f"{base_name}.log")
    json_path = os.path.join(abs_dir, f"{base_name}.json")
    return log_path, json_path


def _atomic_write_json(json_path: str, payload: dict) -> None:
    abs_path = os.path.abspath(json_path)
    parent_dir = os.path.dirname(abs_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    rendered = json.dumps(payload, indent=2) + "\n"
    temp_fd, temp_path = tempfile.mkstemp(prefix=".maestro-run-", suffix=".tmp", dir=parent_dir)
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, abs_path)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise


def save_run_metadata(json_path: str, metadata: RunMetadata) -> None:
    _atomic_write_json(json_path, metadata.model_dump())


def load_run_metadata(json_path: str) -> RunMetadata:
    with open(json_path, "r", encoding="utf-8") as handle:
        raw_payload = json.load(handle)
    return RunMetadata.model_validate(raw_payload)


def _is_run_metadata_filename(filename: str) -> bool:
    if not filename.endswith(".json"):
        return False
    if filename == STATE_FILENAME or filename.startswith("."):
        return False
    return "_" in filename


def list_runs(repo_state_dir: str) -> list[RunMetadata]:
    abs_dir = os.path.abspath(os.path.expanduser(repo_state_dir))
    if not os.path.isdir(abs_dir):
        return []

    records: list[tuple[str, str, RunMetadata]] = []
    for entry in os.scandir(abs_dir):
        if not entry.is_file():
            continue
        if not _is_run_metadata_filename(entry.name):
            continue
        try:
            metadata = load_run_metadata(entry.path)
        except Exception:
            continue
        records.append((metadata.started_at, entry.name, metadata))

    records.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in records]


def find_run_files(repo_state_dir: str, run_id: str) -> tuple[str, str] | None:
    abs_dir = os.path.abspath(os.path.expanduser(repo_state_dir))
    if not os.path.isdir(abs_dir):
        return None

    target_suffix = f"_{run_id}.json"
    for entry in os.scandir(abs_dir):
        if not entry.is_file():
            continue
        if entry.name.endswith(target_suffix) and not entry.name.startswith("."):
            json_path = entry.path
            log_path = json_path[:-5] + ".log"
            return log_path, json_path

    for entry in os.scandir(abs_dir):
        if not entry.is_file() or not _is_run_metadata_filename(entry.name):
            continue
        try:
            metadata = load_run_metadata(entry.path)
        except Exception:
            continue
        if metadata.run_id == run_id:
            log_path = os.path.join(abs_dir, metadata.log_file)
            return log_path, entry.path

    return None


def get_run_detail(repo_state_dir: str, run_id: str) -> RunDetail | None:
    located = find_run_files(repo_state_dir, run_id)
    if located is None:
        return None
    log_path, json_path = located
    metadata = load_run_metadata(json_path)
    log_content = ""
    log_offset = 0
    if os.path.isfile(log_path):
        with open(log_path, "rb") as handle:
            raw_bytes = handle.read()
        log_offset = len(raw_bytes)
        log_content = raw_bytes.decode("utf-8", errors="replace")
    return RunDetail(metadata=metadata, log_content=log_content, log_offset=log_offset)


def _parse_changed_files(status_short: str) -> list[str]:
    changed: list[str] = []
    for raw_line in status_short.splitlines():
        if len(raw_line) < 4:
            continue
        entry = raw_line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        if entry:
            changed.append(entry)
    return changed


def _run_git_command(repo_path: str, args: list[str], timeout_seconds: float) -> str:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except Exception:
        return ""
    if completed.returncode != 0:
        return ""
    return completed.stdout.rstrip()


def capture_git_summary(repo_path: str, timeout_seconds: float = 10.0) -> GitSummary:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    if not os.path.isdir(abs_repo):
        return GitSummary()

    is_git_repo = _run_git_command(abs_repo, ["rev-parse", "--is-inside-work-tree"], timeout_seconds)
    if is_git_repo.strip() != "true":
        return GitSummary()

    status_short = _run_git_command(abs_repo, ["status", "--short"], timeout_seconds)
    diff_stat = _run_git_command(abs_repo, ["diff", "--stat"], timeout_seconds)
    changed_files = _parse_changed_files(status_short)
    return GitSummary(
        status_short=status_short,
        diff_stat=diff_stat,
        changed_files=changed_files,
    )
