from __future__ import annotations

import codecs
import json
import os
import re
import shutil
import tempfile
from typing import Literal

from pydantic import BaseModel, Field


FileStatus = Literal["ACTIVE", "PENDING", "COMPLETE"]
AdvanceAction = Literal[
    "initialized",
    "advanced",
    "file_completed",
    "advanced_to_next_file",
    "no_prompt_files",
]

DEFAULT_ARROW_STYLE = "->"
STATE_FILENAME = "state.json"
IGNORED_DIR_NAMES = frozenset({".git", "node_modules", ".venv", "__pycache__", ".agent-logs"})

NATURAL_CHUNK_PATTERN = re.compile(r"(\d+)")
ARROW_LINE_PATTERN = re.compile(r"^([ \t]*)(==>>|->)([ \t]*)(.*)$")
LEADING_WS_PATTERN = re.compile(r"^([ \t]*)(.*)$")
MARKDOWN_CHECKBOX_PATTERN = re.compile(r"^([ \t]*[-*+][ \t]+\[)([ xX])(\][ \t]+)(.*)$")


class PromptLine(BaseModel):
    line_number: int
    raw_text: str
    text: str
    is_blank: bool
    has_arrow: bool
    arrow_style: str | None = None


class PromptFileState(BaseModel):
    rel_path: str
    status: FileStatus
    arrow_style: str | None = None
    current_line: int | None = None
    current_prompt: str | None = None
    next_line: int | None = None
    next_prompt: str | None = None
    total_prompts: int = 0
    remaining_prompts: int = 0
    lines: list[PromptLine] = Field(default_factory=list)


class MarkdownCheckboxItem(BaseModel):
    line_number: int
    checked: bool
    text: str
    indent: int = 0


class MarkdownFileState(BaseModel):
    rel_path: str
    status: FileStatus
    total_items: int = 0
    completed_items: int = 0
    pending_items: int = 0
    items: list[MarkdownCheckboxItem] = Field(default_factory=list)
    content: str = ""


class RepoFileState(BaseModel):
    repo_path: str
    prompt_files: list[PromptFileState] = Field(default_factory=list)
    markdown_files: list[MarkdownFileState] = Field(default_factory=list)
    active_prompt_file: str | None = None
    current_line: int | None = None
    current_prompt: str | None = None
    next_prompt: str | None = None
    remaining_prompts: int = 0


class PersistedRepoState(BaseModel):
    completed_files: list[str] = Field(default_factory=list)
    arrow_styles: dict[str, str] = Field(default_factory=dict)


class AdvanceArrowResult(BaseModel):
    action: AdvanceAction
    file_completed: bool = False
    completed_file: str | None = None
    active_file: str | None = None
    current_line: int | None = None
    current_prompt: str | None = None
    next_prompt: str | None = None
    arrow_style: str | None = None


def _to_posix_rel_path(raw_rel_path: str) -> str:
    normalized = raw_rel_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.strip("/")


def _natural_segment_key(segment: str) -> list[tuple[int, int | str]]:
    chunks = NATURAL_CHUNK_PATTERN.split(segment)
    result: list[tuple[int, int | str]] = []
    for chunk in chunks:
        if not chunk:
            continue
        if chunk.isdigit():
            result.append((0, int(chunk)))
        else:
            result.append((1, chunk.lower()))
    return result


def natural_sort_key(rel_path: str) -> tuple[list[list[tuple[int, int | str]]], str]:
    posix_path = _to_posix_rel_path(rel_path)
    segments = [_natural_segment_key(part) for part in posix_path.split("/")]
    return (segments, posix_path)


def _resolve_repo_file_path(repo_path: str, rel_path: str) -> tuple[str, str]:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    posix_rel = _to_posix_rel_path(rel_path)
    if not posix_rel or posix_rel.startswith("/") or ".." in posix_rel.split("/"):
        raise ValueError(f"Invalid relative file path: {rel_path}")
    candidate = os.path.abspath(os.path.join(abs_repo, *posix_rel.split("/")))
    if os.path.commonpath([abs_repo, candidate]) != abs_repo:
        raise ValueError(f"Path escapes repository root: {rel_path}")
    return posix_rel, candidate


def _split_line_ending(line_with_ending: str) -> tuple[str, str]:
    if line_with_ending.endswith("\r\n"):
        return line_with_ending[:-2], "\r\n"
    if line_with_ending.endswith("\n"):
        return line_with_ending[:-1], "\n"
    if line_with_ending.endswith("\r"):
        return line_with_ending[:-1], "\r"
    return line_with_ending, ""


def _atomic_write_text(file_path: str, content: str) -> None:
    abs_path = os.path.abspath(file_path)
    parent_dir = os.path.dirname(abs_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    had_existing = os.path.exists(abs_path)
    temp_fd, temp_path = tempfile.mkstemp(prefix=".maestro-", suffix=".tmp", dir=parent_dir)
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if had_existing:
            shutil.copymode(abs_path, temp_path)
        os.replace(temp_path, abs_path)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise


def load_persisted_state(state_dir: str | None) -> PersistedRepoState:
    if not state_dir:
        return PersistedRepoState()
    state_path = os.path.join(os.path.abspath(os.path.expanduser(state_dir)), STATE_FILENAME)
    if not os.path.isfile(state_path):
        return PersistedRepoState()
    with open(state_path, "r", encoding="utf-8") as handle:
        raw_payload = json.load(handle)
    return PersistedRepoState.model_validate(raw_payload)


def save_persisted_state(state_dir: str | None, state: PersistedRepoState) -> None:
    if not state_dir:
        return
    state_path = os.path.join(os.path.abspath(os.path.expanduser(state_dir)), STATE_FILENAME)
    normalized_completed = sorted(
        {_to_posix_rel_path(item) for item in state.completed_files},
        key=natural_sort_key,
    )
    normalized_styles = {
        _to_posix_rel_path(key): value
        for key, value in sorted(state.arrow_styles.items(), key=lambda pair: natural_sort_key(pair[0]))
    }
    payload = PersistedRepoState(
        completed_files=normalized_completed,
        arrow_styles=normalized_styles,
    )
    rendered = json.dumps(payload.model_dump(), indent=2) + "\n"
    _atomic_write_text(state_path, rendered)


def _is_utf8_text_file(file_path: str) -> bool:
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        with open(file_path, "rb") as handle:
            while True:
                chunk = handle.read(8192)
                if not chunk:
                    break
                if b"\x00" in chunk:
                    return False
                decoder.decode(chunk, final=False)
            decoder.decode(b"", final=True)
    except (OSError, UnicodeDecodeError):
        return False
    return True


def _resolve_configured_files(
    repo_path: str,
    configured_files: list[str] | None = None,
) -> list[str]:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    if not os.path.isdir(abs_repo):
        raise FileNotFoundError(f"Repository directory does not exist: {abs_repo}")
    if not configured_files:
        return []

    resolved: list[str] = []
    seen: set[str] = set()
    for raw_entry in configured_files:
        stripped = raw_entry.strip()
        if not stripped:
            continue
        expanded_entry = os.path.expanduser(stripped)
        if os.path.isabs(expanded_entry):
            abs_entry = os.path.abspath(expanded_entry)
            if os.path.commonpath([abs_repo, abs_entry]) != abs_repo:
                raise ValueError(f"Path escapes repository root: {raw_entry}")
            candidate_rel = os.path.relpath(abs_entry, abs_repo)
        else:
            candidate_rel = stripped
        posix_rel, full_path = _resolve_repo_file_path(abs_repo, candidate_rel)
        if posix_rel in seen:
            continue
        seen.add(posix_rel)
        if not os.path.isfile(full_path):
            continue
        if not _is_utf8_text_file(full_path):
            continue
        resolved.append(posix_rel)

    return resolved


def _resolve_repo_dir_path(repo_path: str, raw_dir: str) -> str:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    stripped = raw_dir.strip()
    if not stripped:
        raise ValueError("Directory path must not be empty")
    expanded = os.path.expanduser(stripped)
    if os.path.isabs(expanded):
        candidate = os.path.abspath(expanded)
    else:
        posix_rel = _to_posix_rel_path(stripped)
        if posix_rel in ("", "."):
            candidate = abs_repo
        elif ".." in posix_rel.split("/"):
            raise ValueError(f"Invalid relative directory path: {raw_dir}")
        else:
            candidate = os.path.abspath(os.path.join(abs_repo, *posix_rel.split("/")))
    if os.path.commonpath([abs_repo, candidate]) != abs_repo:
        raise ValueError(f"Path escapes repository root: {raw_dir}")
    return candidate


def resolve_prompt_file(
    repo_path: str,
    prompt_file: str | None = None,
) -> list[str]:
    if not prompt_file or not prompt_file.strip():
        return []
    return _resolve_configured_files(repo_path, [prompt_file])


def resolve_prompt_files(
    repo_path: str,
    prompt_files: list[str] | None = None,
) -> list[str]:
    return _resolve_configured_files(repo_path, prompt_files)


def resolve_markdown_dir(
    repo_path: str,
    markdown_dir: str | None = None,
) -> list[str]:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    if not os.path.isdir(abs_repo):
        raise FileNotFoundError(f"Repository directory does not exist: {abs_repo}")
    if not markdown_dir or not markdown_dir.strip():
        return []

    target_dir = _resolve_repo_dir_path(abs_repo, markdown_dir)
    if not os.path.isdir(target_dir):
        return []

    discovered: list[str] = []
    for root_dir, dir_names, file_names in os.walk(target_dir):
        dir_names[:] = sorted(
            name for name in dir_names if name not in IGNORED_DIR_NAMES and not name.startswith(".")
        )
        for file_name in file_names:
            if not file_name.lower().endswith(".md"):
                continue
            full_path = os.path.join(root_dir, file_name)
            if not os.path.isfile(full_path):
                continue
            if not _is_utf8_text_file(full_path):
                continue
            rel_path = _to_posix_rel_path(os.path.relpath(full_path, abs_repo))
            discovered.append(rel_path)

    discovered.sort(key=natural_sort_key)
    return discovered


def resolve_markdown_files(
    repo_path: str,
    markdown_files: list[str] | None = None,
) -> list[str]:
    return _resolve_configured_files(repo_path, markdown_files)


def discover_repo_files(
    repo_path: str,
    prompt_file: str | None = None,
    markdown_dir: str | None = None,
    *,
    prompt_files: list[str] | None = None,
    markdown_files: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    if not os.path.isdir(abs_repo):
        raise FileNotFoundError(f"Repository directory does not exist: {abs_repo}")

    if prompt_file is not None:
        prompt_paths = resolve_prompt_file(abs_repo, prompt_file)
    else:
        prompt_paths = resolve_prompt_files(abs_repo, prompt_files)

    if markdown_dir is not None:
        markdown_paths = resolve_markdown_dir(abs_repo, markdown_dir)
    else:
        markdown_paths = resolve_markdown_files(abs_repo, markdown_files)

    return prompt_paths, markdown_paths


def parse_prompt_file(
    repo_path: str,
    rel_path: str,
    completed_files: set[str] | None = None,
    remembered_arrow_style: str | None = None,
) -> PromptFileState:
    posix_rel, full_path = _resolve_repo_file_path(repo_path, rel_path)
    with open(full_path, "r", encoding="utf-8") as handle:
        raw_lines = handle.read().splitlines()

    parsed_lines: list[PromptLine] = []
    valid_indices: list[int] = []
    active_index: int | None = None
    detected_arrow_style: str | None = None

    for idx, raw_line in enumerate(raw_lines):
        line_number = idx + 1
        arrow_match = ARROW_LINE_PATTERN.match(raw_line)
        if arrow_match:
            arrow_token = arrow_match.group(2)
            body_text = arrow_match.group(4).strip()
            is_blank = body_text == ""
            parsed_lines.append(
                PromptLine(
                    line_number=line_number,
                    raw_text=raw_line,
                    text=body_text,
                    is_blank=is_blank,
                    has_arrow=True,
                    arrow_style=arrow_token,
                )
            )
            if active_index is None:
                active_index = idx
                detected_arrow_style = arrow_token
            if not is_blank:
                valid_indices.append(idx)
        else:
            stripped_text = raw_line.strip()
            is_blank = stripped_text == ""
            parsed_lines.append(
                PromptLine(
                    line_number=line_number,
                    raw_text=raw_line,
                    text=stripped_text,
                    is_blank=is_blank,
                    has_arrow=False,
                    arrow_style=None,
                )
            )
            if not is_blank:
                valid_indices.append(idx)

    completed_set = completed_files or set()
    is_completed = posix_rel in completed_set

    current_line: int | None = None
    current_prompt: str | None = None
    next_line: int | None = None
    next_prompt: str | None = None
    remaining_prompts = 0

    if active_index is not None:
        status: FileStatus = "ACTIVE"
        active_entry = parsed_lines[active_index]
        current_line = active_entry.line_number
        current_prompt = active_entry.text
        subsequent_valid = [item for item in valid_indices if item > active_index]
        remaining_prompts = len(subsequent_valid)
        if subsequent_valid:
            next_entry = parsed_lines[subsequent_valid[0]]
            next_line = next_entry.line_number
            next_prompt = next_entry.text
    elif is_completed:
        status = "COMPLETE"
        remaining_prompts = 0
    else:
        status = "PENDING"
        remaining_prompts = len(valid_indices)
        if valid_indices:
            first_entry = parsed_lines[valid_indices[0]]
            next_line = first_entry.line_number
            next_prompt = first_entry.text

    effective_style = detected_arrow_style or remembered_arrow_style

    return PromptFileState(
        rel_path=posix_rel,
        status=status,
        arrow_style=effective_style,
        current_line=current_line,
        current_prompt=current_prompt,
        next_line=next_line,
        next_prompt=next_prompt,
        total_prompts=len(valid_indices),
        remaining_prompts=remaining_prompts,
        lines=parsed_lines,
    )


def parse_markdown_file(
    repo_path: str,
    rel_path: str,
    completed_files: set[str] | None = None,
) -> MarkdownFileState:
    posix_rel, full_path = _resolve_repo_file_path(repo_path, rel_path)
    with open(full_path, "r", encoding="utf-8") as handle:
        content = handle.read()

    items: list[MarkdownCheckboxItem] = []
    for idx, raw_line in enumerate(content.splitlines()):
        match = MARKDOWN_CHECKBOX_PATTERN.match(raw_line)
        if not match:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" \t"))
        checked = match.group(2).lower() == "x"
        text = match.group(4).strip()
        items.append(
            MarkdownCheckboxItem(
                line_number=idx + 1,
                checked=checked,
                text=text,
                indent=indent,
            )
        )

    total_items = len(items)
    completed_items = sum(1 for item in items if item.checked)
    pending_items = total_items - completed_items
    completed_set = completed_files or set()

    if total_items > 0:
        if completed_items == total_items:
            status: FileStatus = "COMPLETE"
        elif completed_items > 0:
            status = "ACTIVE"
        else:
            status = "PENDING"
    elif posix_rel in completed_set:
        status = "COMPLETE"
    else:
        status = "PENDING"

    return MarkdownFileState(
        rel_path=posix_rel,
        status=status,
        total_items=total_items,
        completed_items=completed_items,
        pending_items=pending_items,
        items=items,
        content=content,
    )


def scan_repo_state(
    repo_path: str,
    state_dir: str | None = None,
    prompt_file: str | None = None,
    markdown_dir: str | None = None,
    *,
    prompt_files: list[str] | None = None,
    markdown_files: list[str] | None = None,
) -> RepoFileState:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    persisted = load_persisted_state(state_dir)
    completed_set = set(persisted.completed_files)

    prompt_paths, markdown_paths = discover_repo_files(
        abs_repo,
        prompt_file=prompt_file,
        markdown_dir=markdown_dir,
        prompt_files=prompt_files,
        markdown_files=markdown_files,
    )

    prompt_states: list[PromptFileState] = []
    for rel_path in prompt_paths:
        try:
            prompt_states.append(
                parse_prompt_file(
                    abs_repo,
                    rel_path,
                    completed_files=completed_set,
                    remembered_arrow_style=persisted.arrow_styles.get(rel_path),
                )
            )
        except (OSError, UnicodeDecodeError):
            continue

    markdown_states: list[MarkdownFileState] = []
    for rel_path in markdown_paths:
        try:
            markdown_states.append(
                parse_markdown_file(
                    abs_repo,
                    rel_path,
                    completed_files=completed_set,
                )
            )
        except (OSError, UnicodeDecodeError):
            continue

    active_file_state: PromptFileState | None = None
    for prompt_state in prompt_states:
        if prompt_state.status == "ACTIVE":
            active_file_state = prompt_state
            break

    if active_file_state is not None:
        return RepoFileState(
            repo_path=abs_repo,
            prompt_files=prompt_states,
            markdown_files=markdown_states,
            active_prompt_file=active_file_state.rel_path,
            current_line=active_file_state.current_line,
            current_prompt=active_file_state.current_prompt,
            next_prompt=active_file_state.next_prompt,
            remaining_prompts=active_file_state.remaining_prompts,
        )

    pending_next_prompt: str | None = None
    pending_remaining = 0
    for prompt_state in prompt_states:
        if prompt_state.status == "PENDING":
            pending_next_prompt = prompt_state.next_prompt
            pending_remaining = prompt_state.remaining_prompts
            break

    return RepoFileState(
        repo_path=abs_repo,
        prompt_files=prompt_states,
        markdown_files=markdown_states,
        active_prompt_file=None,
        current_line=None,
        current_prompt=None,
        next_prompt=pending_next_prompt,
        remaining_prompts=pending_remaining,
    )


from maestro.repo_mutations import (
    advance_arrow,
    set_arrow,
    toggle_markdown_checkbox,
)

__all__ = [
    "AdvanceAction",
    "AdvanceArrowResult",
    "FileStatus",
    "MarkdownCheckboxItem",
    "MarkdownFileState",
    "PersistedRepoState",
    "PromptFileState",
    "PromptLine",
    "RepoFileState",
    "advance_arrow",
    "discover_repo_files",
    "load_persisted_state",
    "natural_sort_key",
    "parse_markdown_file",
    "parse_prompt_file",
    "resolve_markdown_dir",
    "resolve_markdown_files",
    "resolve_prompt_file",
    "resolve_prompt_files",
    "save_persisted_state",
    "scan_repo_state",
    "set_arrow",
    "toggle_markdown_checkbox",
]
