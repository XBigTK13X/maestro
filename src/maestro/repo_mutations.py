from __future__ import annotations

import os

from maestro.repo_files import (
    ARROW_LINE_PATTERN,
    DEFAULT_ARROW_STYLE,
    LEADING_WS_PATTERN,
    MARKDOWN_CHECKBOX_PATTERN,
    AdvanceArrowResult,
    MarkdownFileState,
    PromptFileState,
    _atomic_write_text,
    _resolve_repo_file_path,
    _split_line_ending,
    load_persisted_state,
    parse_markdown_file,
    parse_prompt_file,
    resolve_prompt_file,
    resolve_prompt_files,
    save_persisted_state,
)


def _strip_arrow_from_line(line_with_ending: str) -> tuple[str, str | None, str | None]:
    body, ending = _split_line_ending(line_with_ending)
    arrow_match = ARROW_LINE_PATTERN.match(body)
    if not arrow_match:
        return line_with_ending, None, None
    leading_ws = arrow_match.group(1)
    arrow_style = arrow_match.group(2)
    separator = arrow_match.group(3)
    remainder = arrow_match.group(4)
    return f"{leading_ws}{remainder}{ending}", arrow_style, separator


def _prepend_arrow_to_line(line_with_ending: str, arrow_style: str, separator: str = " ") -> str:
    body, ending = _split_line_ending(line_with_ending)
    ws_match = LEADING_WS_PATTERN.match(body)
    leading_ws = ws_match.group(1) if ws_match else ""
    remainder = ws_match.group(2) if ws_match else body
    effective_sep = separator if separator else " "
    return f"{leading_ws}{arrow_style}{effective_sep}{remainder}{ending}"


def _valid_line_indices(raw_lines: list[str]) -> list[int]:
    indices: list[int] = []
    for idx, line_with_ending in enumerate(raw_lines):
        body, _ending = _split_line_ending(line_with_ending)
        arrow_match = ARROW_LINE_PATTERN.match(body)
        if arrow_match:
            if arrow_match.group(4).strip():
                indices.append(idx)
        elif body.strip():
            indices.append(idx)
    return indices


def _first_arrow_index(raw_lines: list[str]) -> int | None:
    for idx, line_with_ending in enumerate(raw_lines):
        body, _ending = _split_line_ending(line_with_ending)
        if ARROW_LINE_PATTERN.match(body):
            return idx
    return None


def _select_target_prompt_file(
    abs_repo: str,
    prompt_paths: list[str],
    completed_set: set[str],
    target_file: str | None,
) -> str | None:
    if target_file is not None:
        posix_rel, full_path = _resolve_repo_file_path(abs_repo, target_file)
        if not os.path.isfile(full_path):
            raise FileNotFoundError(f"Prompt file not found: {posix_rel}")
        return posix_rel

    if not prompt_paths:
        return None

    for rel_path in prompt_paths:
        parsed = parse_prompt_file(abs_repo, rel_path, completed_files=completed_set)
        if parsed.status == "ACTIVE":
            return rel_path

    for rel_path in prompt_paths:
        if rel_path not in completed_set:
            return rel_path

    return prompt_paths[-1]


def advance_arrow(
    repo_path: str,
    target_file: str | None = None,
    *,
    state_dir: str | None = None,
    advance_to_next_file: bool = False,
    prompt_file: str | None = None,
    prompt_files: list[str] | None = None,
    default_arrow: str = DEFAULT_ARROW_STYLE,
) -> AdvanceArrowResult:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    persisted = load_persisted_state(state_dir)
    completed_set = set(persisted.completed_files)

    if prompt_file is not None:
        prompt_paths = resolve_prompt_file(abs_repo, prompt_file)
    else:
        prompt_paths = resolve_prompt_files(abs_repo, prompt_files)

    selected_rel = _select_target_prompt_file(abs_repo, prompt_paths, completed_set, target_file)
    if selected_rel is None:
        return AdvanceArrowResult(action="no_prompt_files")

    posix_rel, full_path = _resolve_repo_file_path(abs_repo, selected_rel)
    with open(full_path, "r", encoding="utf-8", newline="") as handle:
        raw_lines = handle.read().splitlines(keepends=True)

    valid_indices = _valid_line_indices(raw_lines)
    active_index = _first_arrow_index(raw_lines)

    if active_index is None:
        if not valid_indices:
            completed_set.add(posix_rel)
            persisted.completed_files = list(completed_set)
            save_persisted_state(state_dir, persisted)
            if advance_to_next_file:
                return _advance_into_next_file(
                    abs_repo=abs_repo,
                    prompt_paths=prompt_paths,
                    completed_rel=posix_rel,
                    persisted=persisted,
                    completed_set=completed_set,
                    state_dir=state_dir,
                    default_arrow=default_arrow,
                )
            return AdvanceArrowResult(
                action="file_completed",
                file_completed=True,
                completed_file=posix_rel,
            )

        chosen_style = persisted.arrow_styles.get(posix_rel, default_arrow)
        first_idx = valid_indices[0]
        raw_lines[first_idx] = _prepend_arrow_to_line(raw_lines[first_idx], chosen_style)
        _atomic_write_text(full_path, "".join(raw_lines))

        completed_set.discard(posix_rel)
        persisted.completed_files = list(completed_set)
        persisted.arrow_styles[posix_rel] = chosen_style
        save_persisted_state(state_dir, persisted)

        updated = parse_prompt_file(
            abs_repo,
            posix_rel,
            completed_files=completed_set,
            remembered_arrow_style=chosen_style,
        )
        return AdvanceArrowResult(
            action="initialized",
            active_file=posix_rel,
            current_line=updated.current_line,
            current_prompt=updated.current_prompt,
            next_prompt=updated.next_prompt,
            arrow_style=chosen_style,
        )

    stripped_line, detected_style, detected_sep = _strip_arrow_from_line(raw_lines[active_index])
    raw_lines[active_index] = stripped_line
    chosen_style = detected_style or persisted.arrow_styles.get(posix_rel, default_arrow)
    chosen_sep = detected_sep if detected_sep else " "

    subsequent_valid = [idx for idx in valid_indices if idx > active_index]
    if subsequent_valid:
        next_idx = subsequent_valid[0]
        raw_lines[next_idx] = _prepend_arrow_to_line(raw_lines[next_idx], chosen_style, chosen_sep)
        _atomic_write_text(full_path, "".join(raw_lines))

        completed_set.discard(posix_rel)
        persisted.completed_files = list(completed_set)
        persisted.arrow_styles[posix_rel] = chosen_style
        save_persisted_state(state_dir, persisted)

        updated = parse_prompt_file(
            abs_repo,
            posix_rel,
            completed_files=completed_set,
            remembered_arrow_style=chosen_style,
        )
        return AdvanceArrowResult(
            action="advanced",
            active_file=posix_rel,
            current_line=updated.current_line,
            current_prompt=updated.current_prompt,
            next_prompt=updated.next_prompt,
            arrow_style=chosen_style,
        )

    _atomic_write_text(full_path, "".join(raw_lines))
    completed_set.add(posix_rel)
    persisted.completed_files = list(completed_set)
    persisted.arrow_styles[posix_rel] = chosen_style
    save_persisted_state(state_dir, persisted)

    if advance_to_next_file:
        return _advance_into_next_file(
            abs_repo=abs_repo,
            prompt_paths=prompt_paths,
            completed_rel=posix_rel,
            persisted=persisted,
            completed_set=completed_set,
            state_dir=state_dir,
            default_arrow=default_arrow,
        )

    return AdvanceArrowResult(
        action="file_completed",
        file_completed=True,
        completed_file=posix_rel,
        arrow_style=chosen_style,
    )


def _advance_into_next_file(
    abs_repo: str,
    prompt_paths: list[str],
    completed_rel: str,
    persisted,
    completed_set: set[str],
    state_dir: str | None,
    default_arrow: str,
) -> AdvanceArrowResult:
    try:
        start_pos = prompt_paths.index(completed_rel) + 1
    except ValueError:
        start_pos = 0

    for candidate_rel in prompt_paths[start_pos:]:
        if candidate_rel in completed_set:
            continue
        _norm, candidate_full = _resolve_repo_file_path(abs_repo, candidate_rel)
        with open(candidate_full, "r", encoding="utf-8", newline="") as handle:
            candidate_lines = handle.read().splitlines(keepends=True)

        candidate_valid = _valid_line_indices(candidate_lines)
        if not candidate_valid:
            completed_set.add(candidate_rel)
            persisted.completed_files = list(completed_set)
            save_persisted_state(state_dir, persisted)
            continue

        existing_arrow = _first_arrow_index(candidate_lines)
        if existing_arrow is not None:
            parsed_existing = parse_prompt_file(
                abs_repo,
                candidate_rel,
                completed_files=completed_set,
                remembered_arrow_style=persisted.arrow_styles.get(candidate_rel),
            )
            return AdvanceArrowResult(
                action="advanced_to_next_file",
                file_completed=True,
                completed_file=completed_rel,
                active_file=candidate_rel,
                current_line=parsed_existing.current_line,
                current_prompt=parsed_existing.current_prompt,
                next_prompt=parsed_existing.next_prompt,
                arrow_style=parsed_existing.arrow_style,
            )

        next_style = persisted.arrow_styles.get(candidate_rel, default_arrow)
        first_idx = candidate_valid[0]
        candidate_lines[first_idx] = _prepend_arrow_to_line(candidate_lines[first_idx], next_style)
        _atomic_write_text(candidate_full, "".join(candidate_lines))

        persisted.arrow_styles[candidate_rel] = next_style
        save_persisted_state(state_dir, persisted)

        updated = parse_prompt_file(
            abs_repo,
            candidate_rel,
            completed_files=completed_set,
            remembered_arrow_style=next_style,
        )
        return AdvanceArrowResult(
            action="advanced_to_next_file",
            file_completed=True,
            completed_file=completed_rel,
            active_file=candidate_rel,
            current_line=updated.current_line,
            current_prompt=updated.current_prompt,
            next_prompt=updated.next_prompt,
            arrow_style=next_style,
        )

    return AdvanceArrowResult(
        action="file_completed",
        file_completed=True,
        completed_file=completed_rel,
        arrow_style=persisted.arrow_styles.get(completed_rel),
    )


def set_arrow(
    repo_path: str,
    rel_path: str,
    line_number: int,
    *,
    state_dir: str | None = None,
    default_arrow: str = DEFAULT_ARROW_STYLE,
) -> PromptFileState:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    posix_rel, full_path = _resolve_repo_file_path(abs_repo, rel_path)
    if not os.path.isfile(full_path):
        raise FileNotFoundError(f"Prompt file not found: {posix_rel}")

    with open(full_path, "r", encoding="utf-8", newline="") as handle:
        raw_lines = handle.read().splitlines(keepends=True)

    if line_number < 1 or line_number > len(raw_lines):
        raise ValueError(f"Line number {line_number} out of range for {posix_rel} (1..{len(raw_lines)})")

    detected_style: str | None = None
    detected_sep: str | None = None
    for idx, line_with_ending in enumerate(raw_lines):
        stripped_line, style, sep = _strip_arrow_from_line(line_with_ending)
        if style is not None:
            if detected_style is None:
                detected_style = style
                detected_sep = sep
            raw_lines[idx] = stripped_line

    target_idx = line_number - 1
    target_body, _target_ending = _split_line_ending(raw_lines[target_idx])
    if not target_body.strip():
        raise ValueError(f"Line {line_number} in {posix_rel} is blank and cannot hold an arrow")

    persisted = load_persisted_state(state_dir)
    chosen_style = detected_style or persisted.arrow_styles.get(posix_rel, default_arrow)
    chosen_sep = detected_sep if detected_sep else " "

    raw_lines[target_idx] = _prepend_arrow_to_line(raw_lines[target_idx], chosen_style, chosen_sep)
    _atomic_write_text(full_path, "".join(raw_lines))

    completed_set = set(persisted.completed_files)
    completed_set.discard(posix_rel)
    persisted.completed_files = list(completed_set)
    persisted.arrow_styles[posix_rel] = chosen_style
    save_persisted_state(state_dir, persisted)

    return parse_prompt_file(
        abs_repo,
        posix_rel,
        completed_files=completed_set,
        remembered_arrow_style=chosen_style,
    )


def toggle_markdown_checkbox(
    repo_path: str,
    md_rel_path: str,
    line_number: int,
    *,
    state_dir: str | None = None,
) -> MarkdownFileState:
    abs_repo = os.path.abspath(os.path.expanduser(repo_path))
    posix_rel, full_path = _resolve_repo_file_path(abs_repo, md_rel_path)
    if not os.path.isfile(full_path):
        raise FileNotFoundError(f"Markdown file not found: {posix_rel}")

    with open(full_path, "r", encoding="utf-8", newline="") as handle:
        raw_lines = handle.read().splitlines(keepends=True)

    if line_number < 1 or line_number > len(raw_lines):
        raise ValueError(f"Line number {line_number} out of range for {posix_rel} (1..{len(raw_lines)})")

    target_idx = line_number - 1
    body, ending = _split_line_ending(raw_lines[target_idx])
    match = MARKDOWN_CHECKBOX_PATTERN.match(body)
    if not match:
        raise ValueError(f"Line {line_number} in {posix_rel} is not a markdown checkbox item")

    new_marker = " " if match.group(2).lower() == "x" else "x"
    raw_lines[target_idx] = f"{match.group(1)}{new_marker}{match.group(3)}{match.group(4)}{ending}"
    _atomic_write_text(full_path, "".join(raw_lines))

    persisted = load_persisted_state(state_dir)
    return parse_markdown_file(
        abs_repo,
        posix_rel,
        completed_files=set(persisted.completed_files),
    )
