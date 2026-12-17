from __future__ import annotations

import json
import os
import stat
import sys
import time

from maestro.config import (
    MaestroConfig,
    ProjectsConfig,
    ResolvedRepo,
    RunnerConfig,
    RunnerIOConfig,
)
from maestro.history import get_run_detail
from maestro.runner import NotificationEvent, RunManager


def _write_script(bin_dir: str, name: str, body: str) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(f"#!{sys.executable}\n{body}")
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def _wait_for_status(
    manager: RunManager,
    repo_id: str,
    expected_status: str,
    timeout_seconds: float = 5.0,
):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        active = manager.get_active_run(repo_id)
        if active is not None and active.status == expected_status:
            return active
        time.sleep(0.03)
    return manager.get_active_run(repo_id)


def test_live_yes_no_idle_detection_and_recovery_to_running(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "yn-repo")
    os.makedirs(repo_dir)

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "yn-prompt",
        (
            "import sys, time\n"
            "answer = input('Apply migration? [y/N]: ')\n"
            "print(f'WORKING_ON={answer}', flush=True)\n"
            "time.sleep(0.3)\n"
            "print('MIGRATION_COMPLETE', flush=True)\n"
        ),
    )

    notifications: list[NotificationEvent] = []
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
        runner_io=RunnerIOConfig(idle_prompt_seconds=0.15),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config, notification_hook=notifications.append)
    repo = ResolvedRepo(slug="yn-repo", name="yn-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Run migration",
        mode="run_current",
    )

    waiting = _wait_for_status(manager, "yn-repo", "waiting_input", timeout_seconds=3.0)
    assert waiting is not None
    assert waiting.status == "waiting_input"
    assert waiting.pending_prompt == "Apply migration? [y/N]:"
    assert waiting.suggested_actions == ["accept", "reject", "enter"]

    assert len(notifications) == 1
    assert notifications[0].event_type == "input_needed"
    assert notifications[0].status == "waiting_input"
    assert notifications[0].repo_id == "yn-repo"
    assert notifications[0].run_id == started.run_id
    assert notifications[0].prompt_snippet == "Apply migration? [y/N]:"

    manager.send_action("yn-repo", "accept")

    resumed = _wait_for_status(manager, "yn-repo", "running", timeout_seconds=2.0)
    assert resumed is not None
    assert resumed.status == "running"
    assert resumed.pending_prompt is None

    finished = manager.wait_for_run("yn-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0
    assert finished.pending_prompt is None


def test_live_trailing_question_mark_after_idle_timeout(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "question-repo")
    os.makedirs(repo_dir)

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "question-prompt",
        (
            "import sys\n"
            "print('Which database should I use?', flush=True)\n"
            "choice = sys.stdin.readline().strip()\n"
            "print(f'SELECTED={choice}', flush=True)\n"
        ),
    )

    notifications: list[NotificationEvent] = []
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
        runner_io=RunnerIOConfig(idle_prompt_seconds=0.15),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config, notification_hook=notifications.append)
    repo = ResolvedRepo(slug="question-repo", name="question-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Setup db",
        mode="run_current",
    )

    waiting = _wait_for_status(manager, "question-repo", "waiting_input", timeout_seconds=3.0)
    assert waiting is not None
    assert waiting.status == "waiting_input"
    assert waiting.pending_prompt == "Which database should I use?"
    assert len(notifications) == 1
    assert notifications[0].event_type == "input_needed"

    manager.send_input("question-repo", "sqlite")

    finished = manager.wait_for_run("question-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0

    detail = get_run_detail(config.repo_state_dir("question-repo"), started.run_id)
    assert detail is not None
    assert "SELECTED=sqlite" in detail.log_content


def test_long_compilation_pause_does_not_false_trigger_waiting_input(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "compile-repo")
    os.makedirs(repo_dir)

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "slow-compiler",
        (
            "import time\n"
            "print('   Compiling maestro-core v0.1.0', flush=True)\n"
            "time.sleep(0.45)\n"
            "print('    Finished release target in 0.45s', flush=True)\n"
        ),
    )

    notifications: list[NotificationEvent] = []
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
        runner_io=RunnerIOConfig(idle_prompt_seconds=0.12),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config, notification_hook=notifications.append)
    repo = ResolvedRepo(slug="compile-repo", name="compile-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Build project",
        mode="run_current",
    )

    saw_waiting = False
    deadline = time.monotonic() + 3.0
    while manager.is_repo_running("compile-repo") and time.monotonic() < deadline:
        active = manager.get_active_run("compile-repo")
        if active is not None and active.status == "waiting_input":
            saw_waiting = True
        time.sleep(0.03)

    manager.wait_for_run("compile-repo", timeout_seconds=5.0)
    detail = get_run_detail(config.repo_state_dir("compile-repo"), started.run_id)
    assert saw_waiting is False
    assert notifications == []
    assert detail is not None
    assert detail.metadata.status == "completed"
    assert detail.metadata.exit_code == 0


def test_post_exit_question_sets_needs_input_persists_session_id_and_preserves_arrow(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "claude-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    original_prompt_content = "-> Add authentication middleware\nWrite deployment docs\n"
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write(original_prompt_content)

    fake_claude = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-claude",
        (
            "import json\n"
            "events = [\n"
            "    {'type': 'system', 'subtype': 'init', 'session_id': 'sess-claude-987'},\n"
            "    {'type': 'result', 'subtype': 'success', 'session_id': 'sess-claude-987',\n"
            "     'result': 'Which auth provider should we use: OAuth or JWT?'},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n"
        ),
    )

    notifications: list[NotificationEvent] = []
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={
            "claude": RunnerConfig(
                binary=fake_claude,
                default_flags=["--output-format", "stream-json", "--verbose"],
                models=["claude-sonnet-4-6"],
            )
        },
    )
    manager = RunManager(config, notification_hook=notifications.append)
    repo = ResolvedRepo(slug="claude-repo", name="claude-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="claude",
        prompt_text="Add authentication middleware",
        mode="run_current",
        prompt_rel_path="prompts.txt",
        prompt_line=1,
    )

    finished = manager.wait_for_run("claude-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.exit_code == 0
    assert finished.status == "needs_input"
    assert finished.session_id == "sess-claude-987"
    assert finished.pending_prompt == "Which auth provider should we use: OAuth or JWT?"

    detail = get_run_detail(config.repo_state_dir("claude-repo"), started.run_id)
    assert detail is not None
    assert detail.metadata.status == "needs_input"
    assert detail.metadata.session_id == "sess-claude-987"
    assert detail.metadata.pending_prompt == "Which auth provider should we use: OAuth or JWT?"

    json_path = os.path.join(config.repo_state_dir("claude-repo"), detail.metadata.metadata_file)
    with open(json_path, "r", encoding="utf-8") as handle:
        raw_sidecar = json.load(handle)
    assert raw_sidecar["status"] == "needs_input"
    assert raw_sidecar["session_id"] == "sess-claude-987"

    with open(prompt_file, "r", encoding="utf-8") as handle:
        assert handle.read() == original_prompt_content

    assert len(notifications) == 1
    assert notifications[0].event_type == "input_needed"
    assert notifications[0].status == "needs_input"
    assert notifications[0].prompt_snippet == "Which auth provider should we use: OAuth or JWT?"


def test_post_exit_completion_persists_codex_session_id_without_needs_input(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "codex-repo")
    os.makedirs(repo_dir)

    fake_codex = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-codex",
        (
            "print('session id: codex-thread-456', flush=True)\n"
            "print('Implemented all requested endpoints and ran pytest.', flush=True)\n"
            "print('tokens used', flush=True)\n"
            "print('2,150', flush=True)\n"
        ),
    )

    notifications: list[NotificationEvent] = []
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"codex": RunnerConfig(binary=fake_codex, models=["gpt-5.4"])},
    )
    manager = RunManager(config, notification_hook=notifications.append)
    repo = ResolvedRepo(slug="codex-repo", name="codex-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="codex",
        prompt_text="Implement endpoints",
        mode="run_current",
    )

    finished = manager.wait_for_run("codex-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.session_id == "codex-thread-456"
    assert finished.pending_prompt is None
    assert notifications == []

    detail = get_run_detail(config.repo_state_dir("codex-repo"), started.run_id)
    assert detail is not None
    assert detail.metadata.session_id == "codex-thread-456"
