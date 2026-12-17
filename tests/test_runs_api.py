import json
import os
import stat
import sys

import anyio

from maestro.config import MaestroConfig, ProjectConfig, ProjectsConfig, RunnerConfig
from maestro.main import create_app
from maestro.repo_files import scan_repo_state
from maestro.runner import RunManager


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


def _make_fake_agent(bin_dir: str, name: str, sleep_seconds: float = 0.0) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(
            f"#!{sys.executable}\n"
            "import json, sys, time\n"
            "print('ARGS=' + json.dumps(sys.argv[1:]), flush=True)\n"
            f"if {sleep_seconds} > 0:\n"
            f"    time.sleep({sleep_seconds})\n"
            "print('DONE', flush=True)\n"
        )
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def test_sequential_run_current_advance_and_run_complete_and_history(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "sample-app")
    round_dir = os.path.join(repo_dir, "round-1")
    os.makedirs(round_dir)
    prompt_file = os.path.join(round_dir, "prompts.txt")
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write("Step one prompt\n\nStep two prompt\n")

    bin_dir = os.path.join(str(tmp_path), "bin")
    fake_agy = _make_fake_agent(bin_dir, "agy")
    fake_claude = _make_fake_agent(bin_dir, "claude")

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="round-1/prompts.txt")]
        ),
        runners={
            "agy": RunnerConfig(binary=fake_agy, models=["gemini-2.5-pro"]),
            "claude": RunnerConfig(
                binary=fake_claude,
                default_flags=["--output-format", "stream-json"],
                models=["claude-sonnet-4-6"],
            ),
        },
    )

    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    code_one, body_one = _asgi_request(
        app,
        "POST",
        "/api/repos/sample-app/run-current",
        {"runner": "agy", "model": "gemini-2.5-pro"},
    )
    assert code_one == 200
    assert body_one["status"] == "STARTED"
    assert body_one["run"]["prompt_rel_path"] == "round-1/prompts.txt"
    assert body_one["run"]["prompt_line"] == 1
    assert body_one["run"]["prompt_text"] == "Step one prompt"
    run_one_id = body_one["run"]["run_id"]

    run_manager.wait_for_run("sample-app", timeout_seconds=10.0)

    code_two, body_two = _asgi_request(
        app,
        "POST",
        "/api/repos/sample-app/advance-and-run",
        {"runner": "claude", "model": "claude-sonnet-4-6"},
    )
    assert code_two == 200
    assert body_two["status"] == "STARTED"
    assert body_two["run"]["mode"] == "advance_and_run"
    assert body_two["run"]["prompt_line"] == 3
    assert body_two["run"]["prompt_text"] == "Step two prompt"
    run_two_id = body_two["run"]["run_id"]

    run_manager.wait_for_run("sample-app", timeout_seconds=10.0)

    code_three, body_three = _asgi_request(
        app,
        "POST",
        "/api/repos/sample-app/advance-and-run",
        {"runner": "agy"},
    )
    assert code_three == 200
    assert body_three["status"] == "FILE_COMPLETE"
    assert body_three["run"] is None
    assert body_three["advance_result"]["completed_file"] == "round-1/prompts.txt"

    repo_state = scan_repo_state(
        repo_dir,
        state_dir=config.repo_state_dir("sample-app"),
        prompt_files=["round-1/prompts.txt"],
    )
    assert repo_state.prompt_files[0].status == "COMPLETE"

    list_code, runs_list = _asgi_request(app, "GET", "/api/repos/sample-app/runs")
    assert list_code == 200
    assert [item["run_id"] for item in runs_list] == [run_two_id, run_one_id]

    detail_code, detail_body = _asgi_request(
        app,
        "GET",
        f"/api/repos/sample-app/runs/{run_one_id}",
    )
    assert detail_code == 200
    assert detail_body["metadata"]["status"] == "completed"
    assert "Step one prompt" in detail_body["log_content"]
    assert "DONE" in detail_body["log_content"]


def test_feedback_leaves_arrow_untouched_and_supports_continue(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "fb-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write("-> Keep this arrow here\nNext line\n")

    bin_dir = os.path.join(str(tmp_path), "bin")
    fake_claude = _make_fake_agent(bin_dir, "claude")
    fake_codex = _make_fake_agent(bin_dir, "codex")

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={
            "claude": RunnerConfig(binary=fake_claude, models=["claude-sonnet-4-6"]),
            "codex": RunnerConfig(binary=fake_codex, models=["gpt-5.4"]),
        },
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    code, body = _asgi_request(
        app,
        "POST",
        "/api/repos/fb-repo/feedback",
        {"runner": "claude", "prompt": "Fix the typo", "continue_session": True},
    )
    assert code == 200
    assert body["status"] == "STARTED"
    assert body["run"]["mode"] == "feedback"
    assert body["run"]["prompt_rel_path"] is None
    assert "--continue" in body["run"]["command"]

    run_manager.wait_for_run("fb-repo", timeout_seconds=10.0)

    with open(prompt_file, "r", encoding="utf-8") as handle:
        assert handle.read() == "-> Keep this arrow here\nNext line\n"

    code_codex, body_codex = _asgi_request(
        app,
        "POST",
        "/api/repos/fb-repo/feedback",
        {"runner": "codex", "prompt": "Check logs", "continue_session": True},
    )
    assert code_codex == 200
    assert body_codex["run"]["command"][1:4] == ["exec", "resume", "--last"]
    run_manager.wait_for_run("fb-repo", timeout_seconds=10.0)


def test_concurrent_request_returns_409_and_stop_endpoint_aborts_run(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "busy-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write("-> Line 1\nLine 2\n")

    bin_dir = os.path.join(str(tmp_path), "bin")
    slow_agy = _make_fake_agent(bin_dir, "agy", sleep_seconds=15.0)

    state_dir = os.path.join(str(tmp_path), "state")
    config = MaestroConfig(
        state_dir=state_dir,
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"agy": RunnerConfig(binary=slow_agy, models=["gemini-2.5-pro"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_request(
        app,
        "POST",
        "/api/repos/busy-repo/run-current",
        {"runner": "agy"},
    )
    assert start_code == 200
    assert start_body["status"] == "STARTED"

    conflict_code, _conflict_body = _asgi_request(
        app,
        "POST",
        "/api/repos/busy-repo/advance-and-run",
        {"runner": "agy"},
    )
    assert conflict_code == 409

    with open(prompt_file, "r", encoding="utf-8") as handle:
        assert handle.read() == "-> Line 1\nLine 2\n"

    stop_code, stop_body = _asgi_request(app, "POST", "/api/repos/busy-repo/stop")
    assert stop_code == 200
    assert stop_body["stopped"] is True
    assert stop_body["run"]["status"] == "stopped"
