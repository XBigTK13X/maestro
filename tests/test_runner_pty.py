from __future__ import annotations

import errno
import os
import stat
import sys
import time

import pytest

from maestro.config import MaestroConfig, ProjectsConfig, ResolvedRepo, RunnerConfig
from maestro.history import get_run_detail
from maestro.pty_io import DEFAULT_PTY_COLS, DEFAULT_PTY_ROWS
from maestro.runner import NoActiveRunError, RunManager


def _write_script(bin_dir: str, name: str, body: str) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(f"#!{sys.executable}\n{body}")
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def _wait_for_log_substring(log_path: str, expected: str, timeout_seconds: float = 5.0) -> str:
    deadline = time.monotonic() + timeout_seconds
    content = ""
    while time.monotonic() < deadline:
        if os.path.isfile(log_path):
            with open(log_path, "r", encoding="utf-8") as handle:
                content = handle.read()
            if expected in content:
                return content
        time.sleep(0.05)
    return content


def test_pty_allocates_tty_with_default_window_size_and_strips_ansi(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "pty-repo")
    os.makedirs(repo_dir)

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "tty-check",
        (
            "import os, sys\n"
            "size = os.get_terminal_size(sys.stdout.fileno())\n"
            "print(f'\\x1b[32mISATTY={sys.stdin.isatty()},{sys.stdout.isatty()}\\x1b[0m', flush=True)\n"
            "print(f'WINSIZE={size.columns}x{size.lines}', flush=True)\n"
        ),
    )

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config)
    repo = ResolvedRepo(slug="pty-repo", name="pty-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Check tty",
        mode="run_current",
    )
    finished = manager.wait_for_run("pty-repo", timeout_seconds=10.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0

    detail = get_run_detail(config.repo_state_dir("pty-repo"), started.run_id)
    assert detail is not None
    assert "\x1b" not in detail.log_content
    assert "ISATTY=True,True" in detail.log_content
    assert f"WINSIZE={DEFAULT_PTY_COLS}x{DEFAULT_PTY_ROWS}" in detail.log_content


def test_interactive_prompt_streams_live_accepts_action_and_logs_audit(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "interactive-repo")
    os.makedirs(repo_dir)

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "interactive-confirm",
        (
            "import sys\n"
            "answer = input('Apply changes? [y/N]: ')\n"
            "if answer.strip().lower() == 'y':\n"
            "    print('CHANGES_APPLIED', flush=True)\n"
            "    sys.exit(0)\n"
            "print('CHANGES_REJECTED', flush=True)\n"
            "sys.exit(2)\n"
        ),
    )

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config)
    repo = ResolvedRepo(slug="interactive-repo", name="interactive-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Apply edit",
        mode="run_current",
    )
    active_handle = manager.get_active_run_handle("interactive-repo")
    assert active_handle is not None
    master_fd = active_handle.master_fd
    assert isinstance(master_fd, int)

    live_log = _wait_for_log_substring(active_handle.log_path, "Apply changes? [y/N]: ")
    assert "Apply changes? [y/N]: " in live_log
    assert manager.is_repo_running("interactive-repo") is True

    manager.send_action("interactive-repo", "accept")

    finished = manager.wait_for_run("interactive-repo", timeout_seconds=10.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0
    assert active_handle.master_fd is None

    with pytest.raises(OSError) as fd_error:
        os.fstat(master_fd)
    assert fd_error.value.errno == errno.EBADF

    detail = get_run_detail(config.repo_state_dir("interactive-repo"), started.run_id)
    assert detail is not None
    assert "Apply changes? [y/N]: " in detail.log_content
    assert "[USER INPUT] accept (y)" in detail.log_content
    assert "CHANGES_APPLIED" in detail.log_content


def test_send_input_utf8_and_append_newline_flag(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "input-repo")
    os.makedirs(repo_dir)

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "interactive-text",
        (
            "reply = input('Enter plan name: ')\n"
            "print(f'RECEIVED:{reply}', flush=True)\n"
        ),
    )

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config)
    repo = ResolvedRepo(slug="input-repo", name="input-repo", path=repo_dir)

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Ask name",
        mode="run_current",
    )
    active_handle = manager.get_active_run_handle("input-repo")
    assert active_handle is not None

    live_log = _wait_for_log_substring(active_handle.log_path, "Enter plan name: ")
    assert "Enter plan name: " in live_log

    manager.send_input("input-repo", "café ", append_newline=False)
    manager.send_input("input-repo", "v2", append_newline=True)

    finished = manager.wait_for_run("input-repo", timeout_seconds=10.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0

    detail = get_run_detail(config.repo_state_dir("input-repo"), started.run_id)
    assert detail is not None
    assert "RECEIVED:café v2" in detail.log_content
    assert "[USER INPUT] café " in detail.log_content
    assert "[USER INPUT] v2" in detail.log_content


def test_send_action_reject_enter_ctrl_c_and_no_active_run_error(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "actions-repo")
    os.makedirs(repo_dir)

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "interactive-actions",
        (
            "import sys, time\n"
            "first = input('Proceed? [y/N]: ')\n"
            "print(f'FIRST={first}', flush=True)\n"
            "second = input('Press enter: ')\n"
            "print(f'SECOND_EMPTY={second == \"\"}', flush=True)\n"
            "print('WAIT_SIGINT', flush=True)\n"
            "try:\n"
            "    time.sleep(30)\n"
            "except KeyboardInterrupt:\n"
            "    print('GOT_CTRL_C', flush=True)\n"
            "    sys.exit(0)\n"
        ),
    )

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    manager = RunManager(config)
    repo = ResolvedRepo(slug="actions-repo", name="actions-repo", path=repo_dir)

    with pytest.raises(NoActiveRunError):
        manager.send_input("actions-repo", "hello")
    with pytest.raises(NoActiveRunError):
        manager.send_action("actions-repo", "accept")

    started = manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Test actions",
        mode="run_current",
    )
    active_handle = manager.get_active_run_handle("actions-repo")
    assert active_handle is not None

    assert "Proceed? [y/N]: " in _wait_for_log_substring(active_handle.log_path, "Proceed? [y/N]: ")
    manager.send_action("actions-repo", "reject")

    assert "Press enter: " in _wait_for_log_substring(active_handle.log_path, "Press enter: ")
    manager.send_action("actions-repo", "enter")

    assert "WAIT_SIGINT" in _wait_for_log_substring(active_handle.log_path, "WAIT_SIGINT")
    manager.send_action("actions-repo", "ctrl_c")

    finished = manager.wait_for_run("actions-repo", timeout_seconds=10.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0

    detail = get_run_detail(config.repo_state_dir("actions-repo"), started.run_id)
    assert detail is not None
    assert "FIRST=n" in detail.log_content
    assert "SECOND_EMPTY=True" in detail.log_content
    assert "GOT_CTRL_C" in detail.log_content
    assert "[USER INPUT] reject (n)" in detail.log_content
    assert "[USER INPUT] enter" in detail.log_content
    assert "[USER INPUT] ctrl_c" in detail.log_content


def test_stop_run_closes_master_fd_on_sigterm_and_sigkill(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "close-fd-repo")
    os.makedirs(repo_dir)

    stubborn_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "stubborn-pty",
        (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('READY_STUBBORN', flush=True)\n"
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
    repo = ResolvedRepo(slug="close-fd-repo", name="close-fd-repo", path=repo_dir)

    manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="Stubborn task",
        mode="run_current",
    )
    active_handle = manager.get_active_run_handle("close-fd-repo")
    assert active_handle is not None
    master_fd = active_handle.master_fd
    assert isinstance(master_fd, int)
    assert "READY_STUBBORN" in _wait_for_log_substring(active_handle.log_path, "READY_STUBBORN")

    stopped = manager.stop_run("close-fd-repo", timeout_seconds=0.3)
    assert stopped is not None
    assert stopped.status == "stopped"
    assert active_handle.master_fd is None

    with pytest.raises(OSError) as fd_error:
        os.fstat(master_fd)
    assert fd_error.value.errno == errno.EBADF
