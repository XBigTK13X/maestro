from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time

import anyio

from maestro.config import (
    MaestroConfig,
    ProjectConfig,
    ProjectsConfig,
    RunnerConfig,
)
from maestro.history import get_run_detail, list_runs
from maestro.main import create_app
from maestro.runner import RunManager, build_continuation_prompt, build_runner_command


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


def _write_script(bin_dir: str, name: str, body: str) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(f"#!{sys.executable}\n{body}")
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def test_agy_command_and_continuation_prompt_with_session_id():
    agy_cfg = RunnerConfig(
        binary="agy",
        default_flags=["--output-format", "stream-json"],
        models=["gemini-4-neon-medium"],
    )
    resumed_cmd = build_runner_command(
        "agy",
        agy_cfg,
        "Switch to SQLite",
        model="gemini-4-neon-medium",
        continue_session=True,
        session_id="conv-agy-123",
    )
    assert resumed_cmd == [
        "agy",
        "-p",
        "Switch to SQLite",
        "--resume",
        "conv-agy-123",
        "--model",
        "gemini-4-neon-medium",
        "--output-format",
        "stream-json",
    ]

    continued_cmd = build_runner_command(
        "agy",
        agy_cfg,
        "Switch to SQLite",
        model="gemini-4-neon-medium",
        continue_session=True,
        session_id=None,
    )
    assert "--continue" in continued_cmd
    assert "--resume" not in continued_cmd

    assert (
        build_continuation_prompt(
            "agy",
            "Switch to SQLite",
            "Setup DB",
            None,
            session_id="conv-agy-123",
        )
        == "Switch to SQLite"
    )


def test_interrupt_active_agy_run_resumes_same_session(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "interrupt-agy-repo")
    os.makedirs(repo_dir)
    prompt_file = os.path.join(repo_dir, "prompts.txt")
    original_prompts = "-> Refactor entire codebase\nNext task\n"
    with open(prompt_file, "w", encoding="utf-8") as handle:
        handle.write(original_prompts)

    fake_agy = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy-interrupt",
        (
            "import json, sys, time\n"
            "args = sys.argv[1:]\n"
            "if '--resume' in args:\n"
            "    print(json.dumps({'event': 'init', 'conversation_id': 'conv-live-777'}), flush=True)\n"
            "    print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'RESUMED_ARGS=' + json.dumps(args)}}), flush=True)\n"
            "else:\n"
            "    print(json.dumps({'event': 'init', 'conversation_id': 'conv-live-777'}), flush=True)\n"
            "    print('WORKING_ON_INITIAL_TASK', flush=True)\n"
            "    time.sleep(30)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={
            "agy": RunnerConfig(
                binary=fake_agy,
                default_flags=["--output-format", "stream-json"],
                models=["gemini-4-neon-medium"],
            )
        },
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/interrupt-agy-repo/run-current",
        {"runner": "agy"},
    )
    assert start_code == 200
    first_run_id = start_body["run"]["run_id"]

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        detail = get_run_detail(config.repo_state_dir("interrupt-agy-repo"), first_run_id)
        if detail is not None and "WORKING_ON_INITIAL_TASK" in detail.log_content:
            break
        time.sleep(0.03)
    else:
        raise AssertionError("Initial run never emitted expected log output")

    interrupt_code, interrupt_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/interrupt-agy-repo/runs/{first_run_id}/interrupt",
        {"prompt": "Stop and only update the README"},
    )
    assert interrupt_code == 200
    assert interrupt_body["interrupted_run"]["run_id"] == first_run_id
    assert interrupt_body["interrupted_run"]["status"] == "stopped"
    assert interrupt_body["interrupted_run"]["session_id"] == "conv-live-777"

    continued_run = interrupt_body["run"]
    assert continued_run["run_id"] != first_run_id
    assert continued_run["mode"] == "continuation"
    assert continued_run["prompt_text"] == "Stop and only update the README"
    assert "--resume" in continued_run["command"]
    assert "conv-live-777" in continued_run["command"]

    finished = run_manager.wait_for_run("interrupt-agy-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"

    continued_detail = get_run_detail(
        config.repo_state_dir("interrupt-agy-repo"),
        continued_run["run_id"],
    )
    assert continued_detail is not None
    assert "RESUMED_ARGS=" in continued_detail.log_content
    assert "Stop and only update the README" in continued_detail.log_content

    with open(prompt_file, "r", encoding="utf-8") as handle:
        assert handle.read() == original_prompts


def test_interrupt_waiting_claude_control_run_resumes_same_session(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "interrupt-claude-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Inspect build\n")

    fake_claude = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-claude-interrupt",
        (
            "import json, sys, time\n"
            "args = sys.argv[1:]\n"
            "first_line = sys.stdin.readline()\n"
            "user_msg = json.loads(first_line)\n"
            "if '--resume' in args:\n"
            "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-claude-888'}), flush=True)\n"
            "    print(json.dumps({'type': 'result', 'subtype': 'success', 'session_id': 'sess-claude-888', 'result': 'RESUMED:' + user_msg['message']['content']}), flush=True)\n"
            "else:\n"
            "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-claude-888'}), flush=True)\n"
            "    print(json.dumps({\n"
            "        'type': 'control_request',\n"
            "        'request_id': 'req-1',\n"
            "        'request': {'subtype': 'can_use_tool', 'tool_name': 'Bash', 'input': {'command': 'rm -rf build'}}\n"
            "    }), flush=True)\n"
            "    time.sleep(30)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={
            "claude": RunnerConfig(
                binary=fake_claude,
                default_flags=[
                    "--output-format",
                    "stream-json",
                    "--input-format",
                    "stream-json",
                    "--permission-prompt-tool",
                    "stdio",
                    "--verbose",
                ],
                models=["claude-sonnet-5-5"],
            )
        },
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/interrupt-claude-repo/run-current",
        {"runner": "claude"},
    )
    assert start_code == 200
    first_run_id = start_body["run"]["run_id"]

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        active = run_manager.get_active_run("interrupt-claude-repo")
        if active is not None and active.status == "waiting_input":
            break
        time.sleep(0.03)
    else:
        raise AssertionError("Claude run never entered waiting_input")

    interrupt_code, interrupt_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/interrupt-claude-repo/runs/{first_run_id}/interrupt",
        {"prompt": "Do not delete build, just run pytest"},
    )
    assert interrupt_code == 200
    assert interrupt_body["interrupted_run"]["status"] == "stopped"
    assert interrupt_body["interrupted_run"]["session_id"] == "sess-claude-888"
    assert "--resume" in interrupt_body["run"]["command"]
    assert "sess-claude-888" in interrupt_body["run"]["command"]

    finished = run_manager.wait_for_run("interrupt-claude-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"

    continued_detail = get_run_detail(
        config.repo_state_dir("interrupt-claude-repo"),
        interrupt_body["run"]["run_id"],
    )
    assert continued_detail is not None
    assert "RESUMED:Do not delete build, just run pytest" in continued_detail.log_content


def test_interrupt_preserves_queue_for_continuation(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "interrupt-queue-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> First task\n")

    fake_agent = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-queue-agent",
        (
            "import json, sys, time\n"
            "args = sys.argv[1:]\n"
            "joined = ' '.join(args)\n"
            "if 'First task' in joined:\n"
            "    print(json.dumps({'event': 'init', 'conversation_id': 'conv-q-1'}), flush=True)\n"
            "    print('READY_FOR_INTERRUPT', flush=True)\n"
            "    time.sleep(30)\n"
            "print('DONE:' + joined, flush=True)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"agy": RunnerConfig(binary=fake_agent, models=["gemini-4-neon-medium"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/interrupt-queue-repo/queue",
        {"mode": "run_current", "runner": "agy"},
    )
    assert start_code == 200
    first_run_id = start_body["run"]["run_id"]

    queue_code, queue_body = _asgi_json(
        app,
        "POST",
        "/api/repos/interrupt-queue-repo/queue",
        {"mode": "feedback", "runner": "agy", "prompt": "Queued follow-up"},
    )
    assert queue_code == 200
    assert queue_body["status"] == "QUEUED"

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        detail = get_run_detail(config.repo_state_dir("interrupt-queue-repo"), first_run_id)
        if detail is not None and "READY_FOR_INTERRUPT" in detail.log_content:
            break
        time.sleep(0.03)

    interrupt_code, _interrupt_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/interrupt-queue-repo/runs/{first_run_id}/interrupt",
        {"prompt": "Adjusted first task"},
    )
    assert interrupt_code == 200

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        runs = list_runs(config.repo_state_dir("interrupt-queue-repo"))
        if len(runs) == 3 and all(item.status != "running" for item in runs):
            break
        time.sleep(0.05)

    runs = list_runs(config.repo_state_dir("interrupt-queue-repo"))
    assert len(runs) == 3
    assert runs[0].status == "completed"
    assert runs[0].prompt_text == "Queued follow-up"
    assert runs[1].status == "completed"
    assert runs[1].mode == "continuation"
    assert runs[2].status == "stopped"


def test_interrupt_validation_errors(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "interrupt-err-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Quick task\n")

    fake_agy = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy-fast",
        "print('Done.', flush=True)\n",
    )
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"agy": RunnerConfig(binary=fake_agy, models=["gemini-4-neon-medium"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    _code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/interrupt-err-repo/run-current",
        {"runner": "agy"},
    )
    run_id = start_body["run"]["run_id"]
    run_manager.wait_for_run("interrupt-err-repo", timeout_seconds=5.0)

    empty_code, _empty_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/interrupt-err-repo/runs/{run_id}/interrupt",
        {"prompt": "   "},
    )
    assert empty_code == 400

    missing_code, _missing_body = _asgi_json(
        app,
        "POST",
        "/api/repos/interrupt-err-repo/runs/nonexistent/interrupt",
        {"prompt": "Hello"},
    )
    assert missing_code == 404

    completed_code, _completed_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/interrupt-err-repo/runs/{run_id}/interrupt",
        {"prompt": "Too late"},
    )
    assert completed_code == 409


def test_interrupt_ui_markup_and_js_logic(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "interrupt-ui-repo")
    os.makedirs(repo_dir)
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
    )
    app = create_app(config=config, hydrate_env=False, run_manager=RunManager(config))

    index_code, _headers, index_bytes = _asgi_raw_request(app, "GET", "/")
    assert index_code == 200
    html = index_bytes.decode("utf-8")
    for element_id in ("run-interrupt-form", "run-interrupt-input", "run-interrupt-btn"):
        assert f'id="{element_id}"' in html

    css_code, _css_headers, css_bytes = _asgi_raw_request(app, "GET", "/static/styles.css")
    assert css_code == 200
    css_text = css_bytes.decode("utf-8")
    assert ".run-interrupt-form" in css_text
    assert ".btn-warning" in css_text

    api_code, _api_headers, api_bytes = _asgi_raw_request(app, "GET", "/static/api.js")
    assert api_code == 200
    assert "interruptRunApi" in api_bytes.decode("utf-8")

    static_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "src", "maestro", "static")
    )
    with open(os.path.join(static_dir, "render.js"), "r", encoding="utf-8") as handle:
        render_source = handle.read()
    with open(os.path.join(static_dir, "interactive.js"), "r", encoding="utf-8") as handle:
        interactive_source = handle.read()

    node_script = (
        "const renderSource = " + json.dumps(render_source) + ";\n"
        "const interactiveSource = " + json.dumps(interactive_source) + ";\n"
        "const strippedInteractive = interactiveSource.replace(/^import .*$/gm, '');\n"
        "const combined = renderSource.replace(/^export /gm, '') + '\\n' + strippedInteractive.replace(/^export /gm, '');\n"
        "const loader = new Function(combined + '\\nreturn { canInterruptRun, renderInterruptRunForm };');\n"
        "const api = loader();\n"
        "const runningRepo = { active_run: { run_id: 'r1', status: 'running' } };\n"
        "if (!api.canInterruptRun(runningRepo, { run_id: 'r1', status: 'running' })) throw new Error('running should be interruptible');\n"
        "if (!api.canInterruptRun(runningRepo, { run_id: 'r1', status: 'waiting_input' })) throw new Error('waiting_input should be interruptible');\n"
        "if (api.canInterruptRun(runningRepo, { run_id: 'r2', status: 'running' })) throw new Error('different run_id should not be interruptible');\n"
        "if (api.canInterruptRun(runningRepo, { run_id: 'r1', status: 'completed' })) throw new Error('completed should not be interruptible');\n"
        "if (api.canInterruptRun({ active_run: null }, { run_id: 'r1', status: 'running' })) throw new Error('null active_run should not be interruptible');\n"
        "const formClasses = new Set(['hidden']);\n"
        "const fakeEls = {\n"
        "  formEl: { classList: { toggle(name, force) { if (force) formClasses.add(name); else formClasses.delete(name); } } },\n"
        "  inputEl: { disabled: false },\n"
        "  submitBtn: { disabled: false, textContent: '' },\n"
        "};\n"
        "api.renderInterruptRunForm(fakeEls, true, false);\n"
        "if (formClasses.has('hidden') || fakeEls.inputEl.disabled || fakeEls.submitBtn.textContent !== 'Interrupt & Send') throw new Error('bad visible state');\n"
        "api.renderInterruptRunForm(fakeEls, true, true);\n"
        "if (!fakeEls.inputEl.disabled || !fakeEls.submitBtn.disabled || fakeEls.submitBtn.textContent !== 'Interrupting...') throw new Error('bad submitting state');\n"
        "api.renderInterruptRunForm(fakeEls, false, false);\n"
        "if (!formClasses.has('hidden') || !fakeEls.inputEl.disabled) throw new Error('bad hidden state');\n"
        "console.log('INTERRUPT_UI_JS_OK');\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "INTERRUPT_UI_JS_OK" in completed.stdout
