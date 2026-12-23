import json
import os
import stat
import subprocess
import sys

import pytest

from maestro.config import MaestroConfig, ProjectsConfig, ResolvedRepo, RunnerConfig
from maestro.history import get_run_detail, list_runs
from maestro.runner import (
    PID_LOCK_FILENAME,
    RepoBusyError,
    RunManager,
    build_runner_command,
)
from maestro.runner_support import build_runner_env


def _write_script(bin_dir: str, name: str, body: str) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(f"#!{sys.executable}\n{body}")
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def test_build_runner_command_for_all_runners():
    agy_cfg = RunnerConfig(binary="agy", default_flags=[], models=["gemini-2.5-pro"])
    assert build_runner_command("agy", agy_cfg, "hello world", model="gemini-2.5-pro") == [
        "agy",
        "-p",
        "hello world",
        "--model",
        "gemini-2.5-pro",
    ]

    claude_cfg = RunnerConfig(
        binary="claude",
        default_flags=["--output-format", "stream-json", "--verbose"],
        models=["claude-sonnet-4-6"],
    )
    assert build_runner_command("claude", claude_cfg, "fix bug", model="claude-sonnet-4-6") == [
        "claude",
        "-p",
        "fix bug",
        "--model",
        "claude-sonnet-4-6",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    assert build_runner_command(
        "claude",
        claude_cfg,
        "follow up",
        model="claude-sonnet-4-6",
        continue_session=True,
    ) == [
        "claude",
        "-p",
        "follow up",
        "--continue",
        "--model",
        "claude-sonnet-4-6",
        "--output-format",
        "stream-json",
        "--verbose",
    ]

    codex_cfg = RunnerConfig(
        binary="codex",
        default_flags=["--sandbox", "workspace-write", "--ask-for-approval", "never"],
        models=["gpt-5.4"],
    )
    assert build_runner_command("codex", codex_cfg, "write tests", model="gpt-5.4") == [
        "codex",
        "--ask-for-approval",
        "never",
        "exec",
        "-m",
        "gpt-5.4",
        "--sandbox",
        "workspace-write",
        "write tests",
    ]
    assert build_runner_command(
        "codex",
        codex_cfg,
        "continue work",
        model="gpt-5.4",
        continue_session=True,
    ) == [
        "codex",
        "--ask-for-approval",
        "never",
        "exec",
        "resume",
        "--last",
        "-m",
        "gpt-5.4",
        "--sandbox",
        "workspace-write",
        "continue work",
    ]

    opencode_cfg = RunnerConfig(
        binary="opencode",
        default_flags=["--format", "json", "--auto"],
        models=["opencode-go/glm-5.4"],
    )
    assert build_runner_command(
        "opencode",
        opencode_cfg,
        "refactor module",
        model="opencode-go/glm-5.4",
    ) == [
        "opencode",
        "run",
        "--model",
        "opencode-go/glm-5.4",
        "--format",
        "json",
        "--auto",
        "refactor module",
    ]
    assert build_runner_command(
        "opencode",
        opencode_cfg,
        "follow up",
        model="opencode-go/glm-5.4",
        continue_session=True,
    ) == [
        "opencode",
        "run",
        "--continue",
        "--model",
        "opencode-go/glm-5.4",
        "--format",
        "json",
        "--auto",
        "follow up",
    ]
    assert build_runner_command(
        "opencode",
        opencode_cfg,
        "resume specific",
        model="opencode-go/glm-5.4",
        continue_session=True,
        session_id="ses_abc123",
    ) == [
        "opencode",
        "run",
        "--session",
        "ses_abc123",
        "--model",
        "opencode-go/glm-5.4",
        "--format",
        "json",
        "--auto",
        "resume specific",
    ]

    pi_cfg = RunnerConfig(
        binary="pi",
        default_flags=["--mode", "json"],
        models=["anthropic/claude-sonnet-4-5"],
    )
    assert build_runner_command(
        "pi",
        pi_cfg,
        "refactor module",
        model="anthropic/claude-sonnet-4-5",
    ) == [
        "pi",
        "-p",
        "--model",
        "anthropic/claude-sonnet-4-5",
        "--mode",
        "json",
        "refactor module",
    ]
    assert build_runner_command(
        "pi",
        pi_cfg,
        "follow up",
        model="anthropic/claude-sonnet-4-5",
        continue_session=True,
    ) == [
        "pi",
        "-p",
        "--continue",
        "--model",
        "anthropic/claude-sonnet-4-5",
        "--mode",
        "json",
        "follow up",
    ]
    assert build_runner_command(
        "pi",
        pi_cfg,
        "resume specific",
        model="anthropic/claude-sonnet-4-5",
        continue_session=True,
        session_id="pi-session-123",
    ) == [
        "pi",
        "-p",
        "--session",
        "pi-session-123",
        "--model",
        "anthropic/claude-sonnet-4-5",
        "--mode",
        "json",
        "resume specific",
    ]


def test_run_manager_streams_logs_persists_sidecar_and_captures_git(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "demo")
    os.makedirs(repo_dir)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as handle:
        handle.write("init\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    fake_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy",
        (
            "import os, sys\n"
            "print('stdout line:', ' '.join(sys.argv[1:]), flush=True)\n"
            "print('stderr line: working', file=sys.stderr, flush=True)\n"
            "with open('created.txt', 'w', encoding='utf-8') as out:\n"
            "    out.write('touched\\n')\n"
        ),
    )

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=fake_bin, models=["gemini-2.5-pro"])},
    )

    manager = RunManager(config)
    repo = ResolvedRepo(slug="demo", name="demo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Implement feature",
        mode="run_current",
        prompt_rel_path="round-1/prompts.txt",
        prompt_line=1,
    )
    assert started.status == "running"
    assert started.pid is not None

    finished = manager.wait_for_run("demo", timeout_seconds=10.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0
    assert finished.duration_seconds is not None
    assert "created.txt" in finished.git_summary.changed_files

    repo_state_dir = config.repo_state_dir("demo")
    assert not os.path.exists(os.path.join(repo_state_dir, PID_LOCK_FILENAME))

    runs = list_runs(repo_state_dir)
    assert len(runs) == 1
    assert runs[0].run_id == started.run_id
    assert runs[0].status == "completed"

    detail = get_run_detail(repo_state_dir, started.run_id)
    assert detail is not None
    assert "stdout line:" in detail.log_content
    assert "Implement feature" in detail.log_content
    assert "stderr line: working" in detail.log_content


def test_run_manager_blocks_concurrent_runs_and_stops_cleanly(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "slow-repo")
    os.makedirs(repo_dir)

    sleep_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "slow-agent",
        (
            "import time\n"
            "print('started sleeping', flush=True)\n"
            "time.sleep(30)\n"
        ),
    )

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=sleep_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config)
    repo = ResolvedRepo(slug="slow-repo", name="slow-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Long running task",
        mode="run_current",
    )
    assert manager.is_repo_running("slow-repo") is True

    with pytest.raises(RepoBusyError):
        manager.start_run(
            repo=repo,
            runner_name="agy",
            prompt_text="Concurrent task",
            mode="feedback",
        )

    stopped = manager.stop_run("slow-repo", timeout_seconds=2.0)
    assert stopped is not None
    assert stopped.run_id == started.run_id
    assert stopped.status == "stopped"
    assert manager.is_repo_running("slow-repo") is False


def test_run_manager_escalates_sigterm_to_sigkill(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "stubborn-repo")
    os.makedirs(repo_dir)

    stubborn_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "stubborn-agent",
        (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ignoring sigterm', flush=True)\n"
            "time.sleep(30)\n"
        ),
    )

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=stubborn_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config)
    repo = ResolvedRepo(slug="stubborn-repo", name="stubborn-repo", path=repo_dir)

    manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Stubborn task",
        mode="run_current",
    )
    stopped = manager.stop_run("stubborn-repo", timeout_seconds=0.3)
    assert stopped is not None
    assert stopped.status == "stopped"
    assert manager.is_repo_running("stubborn-repo") is False


def test_stale_pid_lock_is_reconciled(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "stale-repo")
    os.makedirs(repo_dir)
    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
    )
    repo_state_dir = config.repo_state_dir("stale-repo")
    os.makedirs(repo_state_dir, exist_ok=True)
    lock_path = os.path.join(repo_state_dir, PID_LOCK_FILENAME)
    with open(lock_path, "w", encoding="utf-8") as handle:
        json.dump({"pid": 99999999, "run_id": "deadrun", "started_at": "2026-12-14T00:00:00+00:00"}, handle)

    manager = RunManager(config)
    assert manager.is_repo_running("stale-repo") is False
    assert not os.path.exists(lock_path)


def test_build_runner_env_strips_venv_vars_and_paths(tmp_path):
    maestro_venv = os.path.join(str(tmp_path), "maestro", ".venv")
    maestro_venv_bin = os.path.join(maestro_venv, "bin")
    uv_venv = os.path.join(str(tmp_path), "custom-uv-venv")
    uv_venv_bin = os.path.join(uv_venv, "bin")
    prefix_venv = os.path.join(str(tmp_path), "prefix-venv")
    prefix_venv_bin = os.path.join(prefix_venv, "bin")
    os.makedirs(maestro_venv_bin)
    os.makedirs(uv_venv_bin)
    os.makedirs(prefix_venv_bin)

    base_env = {
        "VIRTUAL_ENV": maestro_venv,
        "VIRTUAL_ENV_PROMPT": "(maestro) ",
        "PYTHONHOME": "/some/python/home",
        "UV_PROJECT_ENVIRONMENT": uv_venv,
        "PATH": os.pathsep.join([
            maestro_venv_bin,
            uv_venv_bin,
            prefix_venv_bin,
            "/usr/local/bin",
            "/usr/bin",
        ]),
        "HOME": "/home/tester",
    }

    cleaned = build_runner_env(
        base_env,
        current_prefix=prefix_venv,
        current_base_prefix="/usr",
    )

    assert "VIRTUAL_ENV" not in cleaned
    assert "VIRTUAL_ENV_PROMPT" not in cleaned
    assert "PYTHONHOME" not in cleaned
    assert "UV_PROJECT_ENVIRONMENT" not in cleaned
    assert cleaned["PATH"] == os.pathsep.join(["/usr/local/bin", "/usr/bin"])
    assert cleaned["HOME"] == "/home/tester"
    assert cleaned["TERM"] == "xterm-256color"

    system_cleaned = build_runner_env(
        {"PATH": os.pathsep.join(["/usr/local/bin", "/usr/bin"]), "TERM": "screen-256color"},
        current_prefix="/usr",
        current_base_prefix="/usr",
    )
    assert system_cleaned["PATH"] == os.pathsep.join(["/usr/local/bin", "/usr/bin"])
    assert system_cleaned["TERM"] == "screen-256color"


def test_run_manager_strips_maestro_venv_from_subprocess_env(tmp_path, monkeypatch):
    repo_dir = os.path.join(str(tmp_path), "target-repo")
    os.makedirs(repo_dir)
    fake_venv = os.path.join(str(tmp_path), "maestro-venv")
    fake_venv_bin = os.path.join(fake_venv, "bin")
    os.makedirs(fake_venv_bin)

    output_path = os.path.join(repo_dir, "captured_env.json")
    env_dump_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "env-agent",
        (
            "import json, os\n"
            f"with open({output_path!r}, 'w', encoding='utf-8') as handle:\n"
            "    json.dump({\n"
            "        'VIRTUAL_ENV': os.environ.get('VIRTUAL_ENV'),\n"
            "        'VIRTUAL_ENV_PROMPT': os.environ.get('VIRTUAL_ENV_PROMPT'),\n"
            "        'PYTHONHOME': os.environ.get('PYTHONHOME'),\n"
            "        'UV_PROJECT_ENVIRONMENT': os.environ.get('UV_PROJECT_ENVIRONMENT'),\n"
            "        'PATH': os.environ.get('PATH', ''),\n"
            "    }, handle)\n"
        ),
    )

    monkeypatch.setenv("VIRTUAL_ENV", fake_venv)
    monkeypatch.setenv("VIRTUAL_ENV_PROMPT", "(maestro) ")
    monkeypatch.setenv("PYTHONHOME", "/tmp/fake-python-home")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", fake_venv)
    monkeypatch.setenv("PATH", os.pathsep.join([fake_venv_bin, os.environ.get("PATH", "")]))

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=env_dump_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config)
    repo = ResolvedRepo(slug="target-repo", name="target-repo", path=repo_dir)

    manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Check env",
        mode="run_current",
    )
    finished = manager.wait_for_run("target-repo", timeout_seconds=10.0)
    assert finished is not None
    assert finished.status == "completed"

    with open(output_path, "r", encoding="utf-8") as handle:
        captured = json.load(handle)

    assert captured["VIRTUAL_ENV"] is None
    assert captured["VIRTUAL_ENV_PROMPT"] is None
    assert captured["PYTHONHOME"] is None
    assert captured["UV_PROJECT_ENVIRONMENT"] is None
    path_entries = captured["PATH"].split(os.pathsep)
    assert fake_venv_bin not in path_entries
