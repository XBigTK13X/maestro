import json
import os
import stat
import sys

import anyio

from maestro.config import MaestroConfig, ProjectConfig, ProjectsConfig, RunnerConfig
from maestro.main import create_app
from maestro.runner import RunManager


def _asgi_raw_request(
    app,
    method: str,
    path: str,
    body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    status_holder: dict[str, int] = {}
    response_headers: dict[str, str] = {}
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
        disconnect_event = anyio.Event()

        async def receive() -> dict:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": encoded_body, "more_body": False}
            await disconnect_event.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
                for raw_key, raw_val in message.get("headers", []):
                    response_headers[raw_key.decode("latin-1").lower()] = raw_val.decode("latin-1")
            elif message["type"] == "http.response.body":
                body_chunks.append(message.get("body", b""))

        await app(scope, receive, send)

    anyio.run(run_request)
    return status_holder["code"], response_headers, b"".join(body_chunks)


def _asgi_json(app, method: str, path: str, body: dict | None = None) -> tuple[int, dict | list]:
    code, _headers, raw_body = _asgi_raw_request(app, method, path, body)
    return code, json.loads(raw_body.decode("utf-8"))


def _make_fake_agent(bin_dir: str, name: str, exit_code: int = 0, lines: list[str] | None = None) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    output_lines = lines if lines is not None else ["line one", "line two"]
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(
            f"#!{sys.executable}\n"
            "import sys, time\n"
            f"for item in {output_lines!r}:\n"
            "    print(item, flush=True)\n"
            "    time.sleep(0.05)\n"
            f"sys.exit({exit_code})\n"
        )
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_static_frontend_and_runners_endpoint(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "demo")
    os.makedirs(repo_dir)
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={
            "agy": RunnerConfig(binary="agy", models=["gemini-2.5-pro", "gpt-5.4"]),
            "claude": RunnerConfig(binary="claude", models=["claude-sonnet-4-6"]),
        },
    )
    app = create_app(config=config, hydrate_env=False, run_manager=RunManager(config))

    index_code, index_headers, index_body = _asgi_raw_request(app, "GET", "/")
    assert index_code == 200
    assert "text/html" in index_headers.get("content-type", "")
    decoded_html = index_body.decode("utf-8")
    assert "Maestro" in decoded_html
    assert "notify-toggle-btn" not in decoded_html
    assert 'id="usage-nav-btn"' in decoded_html
    assert 'href="/usage"' in decoded_html
    assert "/static/app.js" in decoded_html
    assert "/static/styles.css" in decoded_html

    usage_code, usage_headers, usage_body = _asgi_raw_request(app, "GET", "/usage")
    assert usage_code == 200
    assert "text/html" in usage_headers.get("content-type", "")
    decoded_usage_html = usage_body.decode("utf-8")
    assert "Usage and estimated resets" in decoded_usage_html
    assert "API balance" in decoded_usage_html
    assert "/static/usage.js" in decoded_usage_html
    assert 'id="usage-table"' in decoded_usage_html
    assert 'id="api-balance-table"' in decoded_usage_html

    for asset_path in (
        "/static/styles.css",
        "/static/api.js",
        "/static/render.js",
        "/static/app.js",
        "/static/usage.js",
    ):
        asset_code, _headers, asset_body = _asgi_raw_request(app, "GET", asset_path)
        assert asset_code == 200
        assert len(asset_body) > 0
        if asset_path == "/static/app.js":
            assert b"new Notification" not in asset_body
            assert b"Notification" not in asset_body

    runners_code, runners_body = _asgi_json(app, "GET", "/api/runners")
    assert runners_code == 200
    assert [item["name"] for item in runners_body] == ["agy", "claude"]
    assert runners_body[0]["models"] == ["gemini-2.5-pro", "gpt-5.4"]
    assert runners_body[0]["default_model"] == "gemini-2.5-pro"


def test_repos_state_arrow_mutations_and_markdown_toggle(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "alpha")
    round_one = os.path.join(repo_dir, "round-1")
    round_two = os.path.join(repo_dir, "round-2")
    os.makedirs(round_one)
    os.makedirs(round_two)

    with open(os.path.join(round_one, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("First prompt\n\nSecond prompt\n")
    with open(os.path.join(round_two, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("Round two prompt\n")
    with open(os.path.join(round_one, "01-arch.md"), "w", encoding="utf-8") as handle:
        handle.write("# Arch\n- [ ] Build schema\n- [x] Init repo\n")
    with open(os.path.join(round_one, "02-api.md"), "w", encoding="utf-8") as handle:
        handle.write("# API\n- [ ] Add routes\n")

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[
                ProjectConfig(
                    path=repo_dir,
                    prompt_file="round-1/prompts.txt",
                    markdown_dir="round-1",
                )
            ]
        ),
    )
    app = create_app(config=config, hydrate_env=False, run_manager=RunManager(config))

    repos_code, repos_body = _asgi_json(app, "GET", "/api/repos")
    assert repos_code == 200
    assert len(repos_body) == 1
    assert repos_body[0]["slug"] == "alpha"
    assert repos_body[0]["status"] == "IDLE"
    assert repos_body[0]["next_prompt"] == "First prompt"
    assert repos_body[0]["prompt_file_count"] == 1
    assert repos_body[0]["markdown_file_count"] == 2

    state_code, state_body = _asgi_json(app, "GET", "/api/repos/alpha/state")
    assert state_code == 200
    assert [item["rel_path"] for item in state_body["files"]["prompt_files"]] == [
        "round-1/prompts.txt",
    ]
    assert [item["rel_path"] for item in state_body["files"]["markdown_files"]] == [
        "round-1/01-arch.md",
        "round-1/02-api.md",
    ]

    adv_code_1, adv_body_1 = _asgi_json(
        app,
        "POST",
        "/api/repos/alpha/arrow/advance",
        {"target_file": "round-1/prompts.txt"},
    )
    assert adv_code_1 == 200
    assert adv_body_1["action"] == "initialized"
    assert adv_body_1["current_line"] == 1

    set_code, set_body = _asgi_json(
        app,
        "POST",
        "/api/repos/alpha/arrow/set",
        {"rel_path": "round-1/prompts.txt", "line_number": 3},
    )
    assert set_code == 200
    assert set_body["current_line"] == 3
    assert set_body["current_prompt"] == "Second prompt"

    blank_code, _blank_body = _asgi_json(
        app,
        "POST",
        "/api/repos/alpha/arrow/set",
        {"rel_path": "round-1/prompts.txt", "line_number": 2},
    )
    assert blank_code == 400

    adv_code_2, adv_body_2 = _asgi_json(
        app,
        "POST",
        "/api/repos/alpha/arrow/advance",
        {"target_file": "round-1/prompts.txt"},
    )
    assert adv_code_2 == 200
    assert adv_body_2["action"] == "file_completed"
    assert adv_body_2["completed_file"] == "round-1/prompts.txt"

    toggle_code, toggle_body = _asgi_json(
        app,
        "POST",
        "/api/repos/alpha/markdown/toggle",
        {"rel_path": "round-1/01-arch.md", "line_number": 2},
    )
    assert toggle_code == 200
    assert toggle_body["completed_items"] == 2
    assert toggle_body["status"] == "COMPLETE"


def test_sse_stream_endpoint_and_failed_repo_status(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "stream-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Stream test prompt\n")

    bin_dir = os.path.join(str(tmp_path), "bin")
    fake_ok = _make_fake_agent(bin_dir, "agy", exit_code=0, lines=["hello stream", "second chunk"])
    fake_fail = _make_fake_agent(bin_dir, "claude", exit_code=2, lines=["boom"])

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={
            "agy": RunnerConfig(binary=fake_ok, models=["gemini-2.5-pro"]),
            "claude": RunnerConfig(binary=fake_fail, models=["claude-sonnet-4-6"]),
        },
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/stream-repo/run-current",
        {"runner": "agy"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]

    stream_code, stream_headers, stream_bytes = _asgi_raw_request(
        app,
        "GET",
        f"/api/repos/stream-repo/runs/{run_id}/stream",
    )
    assert stream_code == 200
    assert "text/event-stream" in stream_headers.get("content-type", "")

    events = _parse_sse_events(stream_bytes.decode("utf-8"))
    event_names = [name for name, _payload in events]
    assert event_names[0] == "meta"
    assert "log" in event_names
    assert event_names[-1] == "done"

    combined_logs = "".join(payload["chunk"] for name, payload in events if name == "log")
    assert "hello stream" in combined_logs
    assert "second chunk" in combined_logs
    assert events[-1][1]["status"] == "completed"
    assert events[-1][1]["exit_code"] == 0

    missing_code, _missing_headers, _missing_body = _asgi_raw_request(
        app,
        "GET",
        "/api/repos/stream-repo/runs/nonexistent/stream",
    )
    assert missing_code == 404

    fail_code, _fail_body = _asgi_json(
        app,
        "POST",
        "/api/repos/stream-repo/feedback",
        {"runner": "claude", "prompt": "trigger failure"},
    )
    assert fail_code == 200
    run_manager.wait_for_run("stream-repo", timeout_seconds=10.0)

    repos_code, repos_body = _asgi_json(app, "GET", "/api/repos")
    assert repos_code == 200
    assert repos_body[0]["status"] == "FAILED"


def test_project_title_exposed_in_repo_endpoints(tmp_path):
    titled_dir = os.path.join(str(tmp_path), "character")
    plain_dir = os.path.join(str(tmp_path), "terrain")
    os.makedirs(titled_dir)
    os.makedirs(plain_dir)

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[
                ProjectConfig(path=titled_dir, title="FF Character"),
                ProjectConfig(path=plain_dir),
            ]
        ),
    )
    app = create_app(config=config, hydrate_env=False, run_manager=RunManager(config))

    repos_code, repos_body = _asgi_json(app, "GET", "/api/repos")
    assert repos_code == 200
    assert repos_body[0]["slug"] == "character"
    assert repos_body[0]["title"] == "FF Character"
    assert repos_body[0]["name"] == "FF Character"
    assert repos_body[1]["slug"] == "terrain"
    assert repos_body[1]["title"] is None
    assert repos_body[1]["name"] == "terrain"

    state_code, state_body = _asgi_json(app, "GET", "/api/repos/character/state")
    assert state_code == 200
    assert state_body["repo"]["title"] == "FF Character"
    assert state_body["repo"]["name"] == "FF Character"

    status_code, status_body = _asgi_json(app, "GET", "/api/repos/character/status")
    assert status_code == 200
    assert status_body["repo_name"] == "FF Character"
