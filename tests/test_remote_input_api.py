from __future__ import annotations

import json
import os
import stat
import sys
import time

import anyio

from maestro.config import (
    MaestroConfig,
    ProjectConfig,
    ProjectsConfig,
    RunnerConfig,
    RunnerIOConfig,
)
from maestro.history import get_run_detail
from maestro.main import create_app
from maestro.runner import (
    NotificationEvent,
    RunManager,
    build_continuation_prompt,
    build_runner_command,
)


def _asgi_request(app, method: str, path: str, body: dict | None = None) -> tuple[int, dict | list]:
    status_holder: dict[str, int] = {}
    body_chunks: list[bytes] = []
    encoded_body = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [(b"content-type", b"application/json")] if body is not None else []

    async def run_request() -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        sent_body = False

        async def receive() -> dict:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": encoded_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
            elif message["type"] == "http.response.body":
                body_chunks.append(message.get("body", b""))

        await app(scope, receive, send)

    anyio.run(run_request)
    return status_holder["code"], json.loads(b"".join(body_chunks).decode("utf-8"))


def _write_script(bin_dir: str, name: str, body: str) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(f"#!{sys.executable}\n{body}")
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def _poll_repo_status(app, repo_id: str, expected_status: str, timeout_seconds: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_seconds
    last_body: dict = {}
    while time.monotonic() < deadline:
        code, body = _asgi_request(app, "GET", f"/api/repos/{repo_id}/status")
        assert code == 200
        last_body = body
        if body["status"] == expected_status:
            return body
        time.sleep(0.03)
    return last_body


def test_continuation_command_and_prompt_builders():
    claude_cfg = RunnerConfig(
        binary="claude",
        default_flags=["--output-format", "stream-json"],
        models=["claude-sonnet-4-6"],
    )
    resumed_cmd = build_runner_command(
        "claude",
        claude_cfg,
        "Use SQLite",
        model="claude-sonnet-4-6",
        continue_session=True,
        session_id="sess-abc-123",
    )
    assert resumed_cmd == [
        "claude",
        "-p",
        "Use SQLite",
        "--resume",
        "sess-abc-123",
        "--model",
        "claude-sonnet-4-6",
        "--output-format",
        "stream-json",
    ]

    continued_cmd = build_runner_command(
        "claude",
        claude_cfg,
        "Use SQLite",
        model="claude-sonnet-4-6",
        continue_session=True,
        session_id=None,
    )
    assert "--continue" in continued_cmd
    assert "--resume" not in continued_cmd

    codex_cfg = RunnerConfig(
        binary="codex",
        default_flags=["--sandbox", "workspace-write"],
        models=["gpt-5.4"],
    )
    codex_cmd = build_runner_command(
        "codex",
        codex_cfg,
        "Use SQLite",
        model="gpt-5.4",
        continue_session=True,
        session_id="thread-999",
    )
    assert codex_cmd[:4] == ["codex", "exec", "resume", "--last"]
    assert codex_cmd[-1] == "Use SQLite"

    assert build_continuation_prompt("claude", "Use SQLite", "Setup DB", "Which DB?") == "Use SQLite"
    assert build_continuation_prompt("codex", "Use SQLite", "Setup DB", "Which DB?") == "Use SQLite"
    agy_prompt = build_continuation_prompt("agy", "Use SQLite", "Setup DB", "Which DB?")
    assert "Setup DB" in agy_prompt
    assert "Which DB?" in agy_prompt
    assert "Use SQLite" in agy_prompt


def test_live_waiting_input_status_notification_and_accept_action(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "yn-api-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write("-> Apply schema migration\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy",
        (
            "answer = input('Apply schema migration? [y/N]: ')\n"
            "print(f'RECEIVED={answer}', flush=True)\n"
            "print('ALL_DONE', flush=True)\n"
        ),
    )

    notifications: list[NotificationEvent] = []
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runner_io=RunnerIOConfig(idle_prompt_seconds=0.12),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    run_manager = RunManager(config, notification_hook=notifications.append)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_request(
        app,
        "POST",
        "/api/repos/yn-api-repo/run-current",
        {"runner": "agy"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]

    status_body = _poll_repo_status(app, "yn-api-repo", "WAITING_INPUT", timeout_seconds=3.0)
    assert status_body["status"] == "WAITING_INPUT"
    assert status_body["active_run_id"] == run_id
    assert status_body["runner"] == "agy"
    assert status_body["pending_prompt"] == "Apply schema migration? [y/N]:"
    assert status_body["suggested_actions"] == ["accept", "reject", "enter"]

    assert len(notifications) == 1
    event = notifications[0]
    assert event.repo_name == "yn-api-repo"
    assert event.runner == "agy"
    assert event.prompt_snippet == "Apply schema migration? [y/N]:"
    assert "yn-api-repo" in event.message
    assert "agy" in event.message
    assert "Apply schema migration? [y/N]:" in event.message
    payload = event.to_payload()
    assert payload["event_type"] == "input_needed"
    assert payload["status"] == "waiting_input"

    input_code, input_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/yn-api-repo/runs/{run_id}/input",
        {"action": "accept"},
    )
    assert input_code == 200
    assert input_body["mode"] == "pty_input"
    assert input_body["run"]["run_id"] == run_id

    finished = run_manager.wait_for_run("yn-api-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0

    detail = get_run_detail(config.repo_state_dir("yn-api-repo"), run_id)
    assert detail is not None
    assert "[USER INPUT] accept (y)" in detail.log_content
    assert "RECEIVED=y" in detail.log_content
    assert "ALL_DONE" in detail.log_content

    idle_code, idle_body = _asgi_request(app, "GET", "/api/repos/yn-api-repo/status")
    assert idle_code == 200
    assert idle_body["status"] == "IDLE"
    assert idle_body["active_run_id"] is None
    assert idle_body["pending_prompt"] is None
    assert idle_body["suggested_actions"] == []


def test_live_waiting_input_freeform_text_endpoint(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "text-api-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write("-> Configure database\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy-text",
        (
            "import sys\n"
            "print('Enter database name:', end='', flush=True)\n"
            "choice = sys.stdin.readline().strip()\n"
            "print(f'DB_NAME={choice}', flush=True)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runner_io=RunnerIOConfig(idle_prompt_seconds=0.12),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    _code, start_body = _asgi_request(
        app,
        "POST",
        "/api/repos/text-api-repo/run-current",
        {"runner": "agy"},
    )
    run_id = start_body["run"]["run_id"]

    waiting_status = _poll_repo_status(app, "text-api-repo", "WAITING_INPUT", timeout_seconds=3.0)
    assert waiting_status["status"] == "WAITING_INPUT"
    assert waiting_status["pending_prompt"] == "Enter database name:"

    input_code, input_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/text-api-repo/runs/{run_id}/input",
        {"text": "maestro_test", "append_newline": True},
    )
    assert input_code == 200
    assert input_body["mode"] == "pty_input"

    finished = run_manager.wait_for_run("text-api-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"

    detail = get_run_detail(config.repo_state_dir("text-api-repo"), run_id)
    assert detail is not None
    assert "DB_NAME=maestro_test" in detail.log_content


def test_needs_input_continuation_resumes_claude_session_without_moving_arrow(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "claude-cont-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    original_prompts = "-> Add persistence tests\nWrite release notes\n"
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write(original_prompts)

    fake_claude = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-claude",
        (
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if '--resume' in args or '--continue' in args:\n"
            "    print(json.dumps({'type': 'result', 'session_id': 'sess-claude-321', 'result': 'Added tests with args: ' + json.dumps(args)}), flush=True)\n"
            "else:\n"
            "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-claude-321'}), flush=True)\n"
            "    print(json.dumps({'type': 'result', 'session_id': 'sess-claude-321', 'result': 'Which database should I use for tests?'}), flush=True)\n"
        ),
    )

    notifications: list[NotificationEvent] = []
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={
            "claude": RunnerConfig(
                binary=fake_claude,
                default_flags=["--output-format", "stream-json"],
                models=["claude-sonnet-4-6"],
            )
        },
    )
    run_manager = RunManager(config, notification_hook=notifications.append)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_request(
        app,
        "POST",
        "/api/repos/claude-cont-repo/run-current",
        {"runner": "claude"},
    )
    assert start_code == 200
    first_run_id = start_body["run"]["run_id"]

    first_finished = run_manager.wait_for_run("claude-cont-repo", timeout_seconds=5.0)
    assert first_finished is not None
    assert first_finished.status == "needs_input"
    assert first_finished.session_id == "sess-claude-321"

    status_code, status_body = _asgi_request(app, "GET", "/api/repos/claude-cont-repo/status")
    assert status_code == 200
    assert status_body["status"] == "NEEDS_INPUT"
    assert status_body["active_run_id"] is None
    assert status_body["last_run_id"] == first_run_id
    assert status_body["runner"] == "claude"
    assert status_body["pending_prompt"] == "Which database should I use for tests?"

    assert len(notifications) == 1
    assert notifications[0].status == "needs_input"
    assert notifications[0].repo_name == "claude-cont-repo"
    assert notifications[0].runner == "claude"
    assert "Which database should I use for tests?" in notifications[0].message

    reply_code, reply_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/claude-cont-repo/runs/{first_run_id}/input",
        {"text": "Use SQLite in-memory for tests"},
    )
    assert reply_code == 200
    assert reply_body["mode"] == "continuation"
    assert reply_body["continued_from_run_id"] == first_run_id
    second_run = reply_body["run"]
    assert second_run["mode"] == "continuation"
    assert "--resume" in second_run["command"]
    assert "sess-claude-321" in second_run["command"]
    assert "Use SQLite in-memory for tests" in second_run["command"]

    second_finished = run_manager.wait_for_run("claude-cont-repo", timeout_seconds=5.0)
    assert second_finished is not None
    assert second_finished.status == "completed"
    assert second_finished.exit_code == 0

    with open(prompt_file, "r", encoding="utf-8") as handle:
        assert handle.read() == original_prompts

    final_status_code, final_status_body = _asgi_request(
        app,
        "GET",
        "/api/repos/claude-cont-repo/status",
    )
    assert final_status_code == 200
    assert final_status_body["status"] == "IDLE"


def test_needs_input_continuation_for_codex_and_agy(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "multi-cont-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    original_prompts = "-> Implement caching layer\n"
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write(original_prompts)

    fake_codex = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-codex",
        (
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if 'resume' in args:\n"
            "    print('RESUMED_CODEX=' + json.dumps(args), flush=True)\n"
            "else:\n"
            "    print('Should cache entries expire after 5 minutes?', flush=True)\n"
        ),
    )
    fake_agy = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy",
        (
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "joined = ' '.join(args)\n"
            "if 'User reply:' in joined:\n"
            "    print('RESUMED_AGY=' + json.dumps(args), flush=True)\n"
            "else:\n"
            "    print('Should we use Redis or memory cache?', flush=True)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={
            "codex": RunnerConfig(binary=fake_codex, models=["gpt-5.4"]),
            "agy": RunnerConfig(binary=fake_agy, models=["gemini-2.5-pro"]),
        },
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    _code, codex_start = _asgi_request(
        app,
        "POST",
        "/api/repos/multi-cont-repo/run-current",
        {"runner": "codex"},
    )
    codex_run_id = codex_start["run"]["run_id"]
    run_manager.wait_for_run("multi-cont-repo", timeout_seconds=5.0)

    codex_reply_code, codex_reply_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/multi-cont-repo/runs/{codex_run_id}/input",
        {"text": "Yes, use a 5 minute TTL"},
    )
    assert codex_reply_code == 200
    assert codex_reply_body["mode"] == "continuation"
    assert codex_reply_body["run"]["command"][1:4] == ["exec", "resume", "--last"]
    run_manager.wait_for_run("multi-cont-repo", timeout_seconds=5.0)

    _code, agy_start = _asgi_request(
        app,
        "POST",
        "/api/repos/multi-cont-repo/run-current",
        {"runner": "agy"},
    )
    agy_run_id = agy_start["run"]["run_id"]
    run_manager.wait_for_run("multi-cont-repo", timeout_seconds=5.0)

    agy_reply_code, agy_reply_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/multi-cont-repo/runs/{agy_run_id}/input",
        {"text": "Use in-memory cache"},
    )
    assert agy_reply_code == 200
    assert agy_reply_body["mode"] == "continuation"
    continued_prompt = agy_reply_body["run"]["prompt_text"]
    assert "Implement caching layer" in continued_prompt
    assert "Should we use Redis or memory cache?" in continued_prompt
    assert "Use in-memory cache" in continued_prompt
    run_manager.wait_for_run("multi-cont-repo", timeout_seconds=5.0)

    with open(prompt_file, "r", encoding="utf-8") as handle:
        assert handle.read() == original_prompts


def test_input_and_status_endpoint_validation_errors(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "err-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write("-> Quick task\n")

    fake_agy = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy",
        "print('Completed successfully.', flush=True)\n",
    )
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"agy": RunnerConfig(binary=fake_agy, models=["gemini-2.5-pro"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    missing_repo_code, _missing_body = _asgi_request(app, "GET", "/api/repos/nope/status")
    assert missing_repo_code == 404

    _code, start_body = _asgi_request(
        app,
        "POST",
        "/api/repos/err-repo/run-current",
        {"runner": "agy"},
    )
    run_id = start_body["run"]["run_id"]
    run_manager.wait_for_run("err-repo", timeout_seconds=5.0)

    both_code, _both_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/err-repo/runs/{run_id}/input",
        {"text": "hi", "action": "accept"},
    )
    assert both_code == 400

    neither_code, _neither_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/err-repo/runs/{run_id}/input",
        {},
    )
    assert neither_code == 400

    missing_run_code, _missing_run_body = _asgi_request(
        app,
        "POST",
        "/api/repos/err-repo/runs/doesnotexist/input",
        {"text": "hi"},
    )
    assert missing_run_code == 404

    completed_code, _completed_body = _asgi_request(
        app,
        "POST",
        f"/api/repos/err-repo/runs/{run_id}/input",
        {"text": "too late"},
    )
    assert completed_code == 409
