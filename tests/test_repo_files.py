import json
import os

import pytest

from maestro.repo_files import (
    advance_arrow,
    discover_repo_files,
    load_persisted_state,
    natural_sort_key,
    parse_markdown_file,
    parse_prompt_file,
    resolve_markdown_files,
    resolve_prompt_files,
    scan_repo_state,
    set_arrow,
    toggle_markdown_checkbox,
)


def _write_text(base_dir: str, rel_path: str, content: str) -> str:
    full_path = os.path.join(base_dir, *rel_path.split("/"))
    parent_dir = os.path.dirname(full_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(full_path, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)
    return full_path


def _read_text(base_dir: str, rel_path: str) -> str:
    full_path = os.path.join(base_dir, *rel_path.split("/"))
    with open(full_path, "r", encoding="utf-8", newline="") as handle:
        return handle.read()


def test_recursive_natural_sorting_and_ignored_dirs(tmp_path):
    repo_dir = str(tmp_path)
    _write_text(repo_dir, "round-10/01-final.md", "# Final\n")
    _write_text(repo_dir, "round-2/01-api.md", "# API\n")
    _write_text(repo_dir, "round-1/10-wrapup.md", "# Wrapup\n")
    _write_text(repo_dir, "round-1/02-design.md", "# Design\n")
    _write_text(repo_dir, "round-1/01-arch.md", "# Arch\n")
    _write_text(repo_dir, "round-2/prompts.txt", "Task B\n")
    _write_text(repo_dir, "round-10/prompts.txt", "Task C\n")
    _write_text(repo_dir, "round-1/prompts.txt", "Task A\n")

    _write_text(repo_dir, ".git/notes.md", "ignored\n")
    _write_text(repo_dir, "node_modules/pkg/readme.md", "ignored\n")
    _write_text(repo_dir, ".venv/info.txt", "ignored\n")
    _write_text(repo_dir, "__pycache__/cache.txt", "ignored\n")
    _write_text(repo_dir, ".agent-logs/run.txt", "ignored\n")

    prompt_files, markdown_files = discover_repo_files(
        repo_dir,
        prompt_files=["round-10/prompts.txt", "round-1/prompts.txt", "round-2/prompts.txt"],
        markdown_files=[
            "round-10/01-final.md",
            "round-1/01-arch.md",
            "round-1/02-design.md",
            "round-1/10-wrapup.md",
            "round-2/01-api.md",
        ],
    )
    assert prompt_files == [
        "round-10/prompts.txt",
        "round-1/prompts.txt",
        "round-2/prompts.txt",
    ]
    assert markdown_files == [
        "round-10/01-final.md",
        "round-1/01-arch.md",
        "round-1/02-design.md",
        "round-1/10-wrapup.md",
        "round-2/01-api.md",
    ]
    assert sorted(markdown_files, key=natural_sort_key) == [
        "round-1/01-arch.md",
        "round-1/02-design.md",
        "round-1/10-wrapup.md",
        "round-2/01-api.md",
        "round-10/01-final.md",
    ]


def test_parse_markdown_checklists_and_toggle(tmp_path):
    repo_dir = str(tmp_path)
    md_content = (
        "# Phase 3\n"
        "- [x] First task\n"
        "  - [ ] Nested task\n"
        "* [X] Uppercase checked\n"
        "- [ ] Final task\n"
    )
    _write_text(repo_dir, "round-1/01-plan.md", md_content)

    parsed = parse_markdown_file(repo_dir, "round-1/01-plan.md")
    assert parsed.rel_path == "round-1/01-plan.md"
    assert parsed.status == "ACTIVE"
    assert parsed.total_items == 4
    assert parsed.completed_items == 2
    assert parsed.pending_items == 2
    assert parsed.content == md_content
    assert [(item.line_number, item.checked, item.text, item.indent) for item in parsed.items] == [
        (2, True, "First task", 0),
        (3, False, "Nested task", 2),
        (4, True, "Uppercase checked", 0),
        (5, False, "Final task", 0),
    ]

    toggled_one = toggle_markdown_checkbox(repo_dir, "round-1/01-plan.md", 3)
    assert toggled_one.completed_items == 3
    assert toggled_one.status == "ACTIVE"
    assert "  - [x] Nested task\n" in toggled_one.content

    toggled_two = toggle_markdown_checkbox(repo_dir, "round-1/01-plan.md", 5)
    assert toggled_two.completed_items == 4
    assert toggled_two.pending_items == 0
    assert toggled_two.status == "COMPLETE"

    toggled_back = toggle_markdown_checkbox(repo_dir, "round-1/01-plan.md", 2)
    assert toggled_back.completed_items == 3
    assert "- [ ] First task\n" in toggled_back.content

    with pytest.raises(ValueError):
        toggle_markdown_checkbox(repo_dir, "round-1/01-plan.md", 1)

    with pytest.raises(ValueError):
        toggle_markdown_checkbox(repo_dir, "round-1/01-plan.md", 99)


def test_advance_arrow_on_unstarted_file_picks_first_valid_line(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "repo")
    state_dir = os.path.join(str(tmp_path), "state")
    _write_text(repo_dir, "round-1/prompts.txt", "\n  First prompt\n\nSecond prompt\n")

    configured_prompts = ["round-1/prompts.txt"]
    initial_state = scan_repo_state(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert initial_state.active_prompt_file is None
    assert initial_state.prompt_files[0].status == "PENDING"
    assert initial_state.next_prompt == "First prompt"
    assert initial_state.remaining_prompts == 2

    result = advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert result.action == "initialized"
    assert result.file_completed is False
    assert result.active_file == "round-1/prompts.txt"
    assert result.current_line == 2
    assert result.current_prompt == "First prompt"
    assert result.next_prompt == "Second prompt"
    assert result.arrow_style == "->"
    assert _read_text(repo_dir, "round-1/prompts.txt") == "\n  -> First prompt\n\nSecond prompt\n"

    after_state = scan_repo_state(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert after_state.active_prompt_file == "round-1/prompts.txt"
    assert after_state.current_line == 2
    assert after_state.current_prompt == "First prompt"
    assert after_state.next_prompt == "Second prompt"
    assert after_state.remaining_prompts == 1
    assert after_state.prompt_files[0].status == "ACTIVE"


def test_advance_arrow_mid_file_skips_blank_lines_and_preserves_double_arrow_style(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "repo")
    state_dir = os.path.join(str(tmp_path), "state")
    _write_text(
        repo_dir,
        "round-1/prompts.txt",
        "  ==>> Step one\r\n\r\n   \r\n    Step two\r\nStep three\r\n",
    )

    configured_prompts = ["round-1/prompts.txt"]
    step_result = advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert step_result.action == "advanced"
    assert step_result.active_file == "round-1/prompts.txt"
    assert step_result.current_line == 4
    assert step_result.current_prompt == "Step two"
    assert step_result.next_prompt == "Step three"
    assert step_result.arrow_style == "==>>"
    assert _read_text(repo_dir, "round-1/prompts.txt") == (
        "  Step one\r\n\r\n   \r\n    ==>> Step two\r\nStep three\r\n"
    )

    final_step = advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert final_step.action == "advanced"
    assert final_step.current_line == 5
    assert final_step.current_prompt == "Step three"
    assert final_step.next_prompt is None
    assert final_step.arrow_style == "==>>"
    assert _read_text(repo_dir, "round-1/prompts.txt") == (
        "  Step one\r\n\r\n   \r\n    Step two\r\n==>> Step three\r\n"
    )


def test_advance_arrow_on_final_line_removes_arrow_and_marks_complete(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "repo")
    state_dir = os.path.join(str(tmp_path), "state")
    _write_text(repo_dir, "round-1/prompts.txt", "First prompt\n-> Final prompt\n")

    configured_prompts = ["round-1/prompts.txt"]
    result = advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert result.action == "file_completed"
    assert result.file_completed is True
    assert result.completed_file == "round-1/prompts.txt"
    assert result.active_file is None
    assert result.current_line is None
    assert _read_text(repo_dir, "round-1/prompts.txt") == "First prompt\nFinal prompt\n"

    persisted = load_persisted_state(state_dir)
    assert persisted.completed_files == ["round-1/prompts.txt"]
    assert persisted.arrow_styles["round-1/prompts.txt"] == "->"

    state = scan_repo_state(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert state.active_prompt_file is None
    assert state.prompt_files[0].status == "COMPLETE"
    assert state.prompt_files[0].remaining_prompts == 0


def test_advance_arrow_across_files_and_empty_files(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "repo")
    state_dir = os.path.join(str(tmp_path), "state")
    _write_text(repo_dir, "round-1/prompts.txt", "-> Last of round 1\n")
    _write_text(repo_dir, "round-2/prompts.txt", "   \n\n")
    _write_text(repo_dir, "round-3/prompts.txt", "First of round 3\nSecond of round 3\n")

    configured_prompts = [
        "round-1/prompts.txt",
        "round-2/prompts.txt",
        "round-3/prompts.txt",
    ]
    result = advance_arrow(
        repo_dir,
        state_dir=state_dir,
        advance_to_next_file=True,
        prompt_files=configured_prompts,
    )
    assert result.action == "advanced_to_next_file"
    assert result.file_completed is True
    assert result.completed_file == "round-1/prompts.txt"
    assert result.active_file == "round-3/prompts.txt"
    assert result.current_line == 1
    assert result.current_prompt == "First of round 3"
    assert result.next_prompt == "Second of round 3"

    state = scan_repo_state(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    statuses = {entry.rel_path: entry.status for entry in state.prompt_files}
    assert statuses == {
        "round-1/prompts.txt": "COMPLETE",
        "round-2/prompts.txt": "COMPLETE",
        "round-3/prompts.txt": "ACTIVE",
    }


def test_completely_empty_prompt_file_marks_complete_immediately(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "repo")
    state_dir = os.path.join(str(tmp_path), "state")
    _write_text(repo_dir, "empty.txt", "")

    configured_prompts = ["empty.txt"]
    result = advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert result.action == "file_completed"
    assert result.file_completed is True
    assert result.completed_file == "empty.txt"

    state = scan_repo_state(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert state.prompt_files[0].status == "COMPLETE"
    assert state.prompt_files[0].total_prompts == 0


def test_set_arrow_moves_arrow_clears_complete_and_preserves_style(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "repo")
    state_dir = os.path.join(str(tmp_path), "state")
    _write_text(repo_dir, "round-1/prompts.txt", "Alpha\n\n==>> Beta\nGamma\n")

    moved = set_arrow(repo_dir, "round-1/prompts.txt", 1, state_dir=state_dir)
    assert moved.status == "ACTIVE"
    assert moved.current_line == 1
    assert moved.current_prompt == "Alpha"
    assert moved.next_line == 3
    assert moved.next_prompt == "Beta"
    assert moved.arrow_style == "==>>"
    assert _read_text(repo_dir, "round-1/prompts.txt") == "==>> Alpha\n\nBeta\nGamma\n"

    configured_prompts = ["round-1/prompts.txt"]
    advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    done_result = advance_arrow(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
    assert done_result.file_completed is True
    assert (
        scan_repo_state(repo_dir, state_dir=state_dir, prompt_files=configured_prompts)
        .prompt_files[0]
        .status
        == "COMPLETE"
    )

    rewound = set_arrow(repo_dir, "round-1/prompts.txt", 4, state_dir=state_dir)
    assert rewound.status == "ACTIVE"
    assert rewound.current_line == 4
    assert rewound.arrow_style == "==>>"
    assert _read_text(repo_dir, "round-1/prompts.txt") == "Alpha\n\nBeta\n==>> Gamma\n"
    assert load_persisted_state(state_dir).completed_files == []

    with pytest.raises(ValueError):
        set_arrow(repo_dir, "round-1/prompts.txt", 2, state_dir=state_dir)

    with pytest.raises(ValueError):
        set_arrow(repo_dir, "../escape.txt", 1, state_dir=state_dir)


def test_state_json_persisted_atomically_without_temp_files(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "repo")
    state_dir = os.path.join(str(tmp_path), "state")
    _write_text(repo_dir, "prompts.txt", "-> Only prompt\n")

    advance_arrow(repo_dir, state_dir=state_dir, prompt_files=["prompts.txt"])

    state_file = os.path.join(state_dir, "state.json")
    assert os.path.isfile(state_file)
    with open(state_file, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    assert data["completed_files"] == ["prompts.txt"]
    assert data["arrow_styles"] == {"prompts.txt": "->"}

    repo_entries = os.listdir(repo_dir)
    state_entries = os.listdir(state_dir)
    assert all(not name.endswith(".tmp") for name in repo_entries)
    assert all(not name.endswith(".tmp") for name in state_entries)


def test_discover_and_scan_skip_binary_and_non_utf8_files(tmp_path):
    repo_dir = str(tmp_path)
    _write_text(repo_dir, "prompts.txt", "-> Valid prompt\n")
    _write_text(repo_dir, "notes.md", "# Valid markdown\n")

    gzip_txt = os.path.join(repo_dir, "compressed.txt")
    with open(gzip_txt, "wb") as handle:
        handle.write(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03")

    nul_txt = os.path.join(repo_dir, "binary_nul.txt")
    with open(nul_txt, "wb") as handle:
        handle.write(b"header\x00body")

    invalid_md = os.path.join(repo_dir, "corrupt.md")
    with open(invalid_md, "wb") as handle:
        handle.write(b"\xff\xfe\x80\x81")

    configured_prompts = ["prompts.txt", "compressed.txt", "binary_nul.txt", "missing.txt"]
    configured_markdown = ["notes.md", "corrupt.md", "missing.md"]
    prompt_files, markdown_files = discover_repo_files(
        repo_dir,
        prompt_files=configured_prompts,
        markdown_files=configured_markdown,
    )
    assert prompt_files == ["prompts.txt"]
    assert markdown_files == ["notes.md"]

    state = scan_repo_state(
        repo_dir,
        prompt_files=configured_prompts,
        markdown_files=configured_markdown,
    )
    assert [entry.rel_path for entry in state.prompt_files] == ["prompts.txt"]
    assert [entry.rel_path for entry in state.markdown_files] == ["notes.md"]
    assert state.active_prompt_file == "prompts.txt"
    assert state.current_prompt == "Valid prompt"


def test_unconfigured_files_are_not_scanned_and_escapes_rejected(tmp_path):
    repo_dir = str(tmp_path)
    _write_text(repo_dir, "LICENSE.txt", "MIT License\n")
    _write_text(repo_dir, "unlisted.txt", "Should not be scanned\n")
    _write_text(repo_dir, "prompts.txt", "-> Real prompt\n")
    _write_text(repo_dir, "sub/extra.txt", "Extra prompt\n")
    _write_text(repo_dir, "notes.md", "# Configured markdown\n")
    _write_text(repo_dir, "unlisted.md", "# Unlisted markdown\n")

    prompt_files, markdown_files = discover_repo_files(repo_dir)
    assert prompt_files == []
    assert markdown_files == []

    configured_prompts = resolve_prompt_files(
        repo_dir,
        ["sub/extra.txt", "./prompts.txt", "sub/extra.txt", "does-not-exist.txt"],
    )
    assert configured_prompts == ["sub/extra.txt", "prompts.txt"]

    configured_markdown = resolve_markdown_files(
        repo_dir,
        ["./notes.md", "notes.md", "missing.md"],
    )
    assert configured_markdown == ["notes.md"]

    state = scan_repo_state(
        repo_dir,
        prompt_files=["sub/extra.txt", "prompts.txt"],
        markdown_files=["notes.md"],
    )
    assert [entry.rel_path for entry in state.prompt_files] == ["sub/extra.txt", "prompts.txt"]
    assert [entry.rel_path for entry in state.markdown_files] == ["notes.md"]

    with pytest.raises(ValueError):
        resolve_prompt_files(repo_dir, ["../outside.txt"])

    with pytest.raises(ValueError):
        resolve_markdown_files(repo_dir, ["../outside.md"])
