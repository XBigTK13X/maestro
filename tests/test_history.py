import json
import os
import subprocess

from maestro.history import (
    RunMetadata,
    capture_git_summary,
    get_run_detail,
    list_runs,
    load_run_metadata,
    run_artifact_paths,
    save_run_metadata,
)


def test_history_save_list_and_detail_ignores_state_json(tmp_path):
    state_dir = os.path.join(str(tmp_path), "repo-state")
    os.makedirs(state_dir)

    with open(os.path.join(state_dir, "state.json"), "w", encoding="utf-8") as handle:
        json.dump({"completed_files": ["round-1/prompts.txt"], "arrow_styles": {}}, handle)

    log_one, json_one = run_artifact_paths(state_dir, "20261214T100000000000Z", "run001")
    meta_one = RunMetadata(
        run_id="run001",
        repo_id="demo",
        started_at="2026-12-14T10:00:00+00:00",
        finished_at="2026-12-14T10:00:05+00:00",
        duration_seconds=5.0,
        status="completed",
        exit_code=0,
        runner="agy",
        model="gemini-2.5-pro",
        mode="run_current",
        prompt_rel_path="round-1/prompts.txt",
        prompt_line=1,
        prompt_text="First prompt",
        log_file=os.path.basename(log_one),
        metadata_file=os.path.basename(json_one),
    )
    save_run_metadata(json_one, meta_one)
    with open(log_one, "w", encoding="utf-8") as handle:
        handle.write("line 1\nline 2\n")

    log_two, json_two = run_artifact_paths(state_dir, "20261214T100100000000Z", "run002")
    meta_two = RunMetadata(
        run_id="run002",
        repo_id="demo",
        started_at="2026-12-14T10:01:00+00:00",
        finished_at="2026-12-14T10:01:02+00:00",
        duration_seconds=2.0,
        status="failed",
        exit_code=1,
        runner="claude",
        model="claude-sonnet-4-6",
        mode="advance_and_run",
        prompt_rel_path="round-1/prompts.txt",
        prompt_line=2,
        prompt_text="Second prompt",
        log_file=os.path.basename(log_two),
        metadata_file=os.path.basename(json_two),
    )
    save_run_metadata(json_two, meta_two)
    with open(log_two, "w", encoding="utf-8") as handle:
        handle.write("error output\n")

    loaded = load_run_metadata(json_one)
    assert loaded.run_id == "run001"

    listed = list_runs(state_dir)
    assert [item.run_id for item in listed] == ["run002", "run001"]

    detail = get_run_detail(state_dir, "run001")
    assert detail is not None
    assert detail.metadata.prompt_text == "First prompt"
    assert detail.log_content == "line 1\nline 2\n"

    assert get_run_detail(state_dir, "missing") is None


def test_capture_git_summary_in_git_repo_and_non_git_dir(tmp_path):
    non_git = os.path.join(str(tmp_path), "plain")
    os.makedirs(non_git)
    plain_summary = capture_git_summary(non_git)
    assert plain_summary.status_short == ""
    assert plain_summary.diff_stat == ""
    assert plain_summary.changed_files == []

    repo_dir = os.path.join(str(tmp_path), "git-repo")
    os.makedirs(repo_dir)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)

    tracked_file = os.path.join(repo_dir, "hello.txt")
    with open(tracked_file, "w", encoding="utf-8") as handle:
        handle.write("initial\n")
    subprocess.run(["git", "add", "hello.txt"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    with open(tracked_file, "w", encoding="utf-8") as handle:
        handle.write("initial\nupdated\n")
    untracked_file = os.path.join(repo_dir, "notes.txt")
    with open(untracked_file, "w", encoding="utf-8") as handle:
        handle.write("new file\n")

    summary = capture_git_summary(repo_dir)
    assert "hello.txt" in summary.status_short
    assert "notes.txt" in summary.status_short
    assert "hello.txt" in summary.diff_stat
    assert "hello.txt" in summary.changed_files
    assert "notes.txt" in summary.changed_files
