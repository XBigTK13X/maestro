from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time

import anyio

from maestro.config import (
    MaestroConfig,
    ProjectConfig,
    ProjectsConfig,
    RunnerConfig,
    RunnerIOConfig,
)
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


def _write_script(bin_dir: str, name: str, body: str) -> str:
    os.makedirs(bin_dir, exist_ok=True)
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(f"#!{sys.executable}\n{body}")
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


def test_sse_emits_state_change_for_waiting_input_and_recovery(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "sse-waiting-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Apply schema changes\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-interactive-agent",
        (
            "import time\n"
            "answer = input('Apply changes? [y/N]: ')\n"
            "print(f'ANSWER={answer}', flush=True)\n"
            "time.sleep(0.35)\n"
            "print('FINISHED_OK', flush=True)\n"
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

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/sse-waiting-repo/run-current",
        {"runner": "agy"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]

    responder_errors: list[Exception] = []

    def respond_once_waiting() -> None:
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                active = run_manager.get_active_run("sse-waiting-repo")
                if active is not None and active.status == "waiting_input":
                    time.sleep(0.22)
                    code, _payload = _asgi_json(
                        app,
                        "POST",
                        f"/api/repos/sse-waiting-repo/runs/{run_id}/input",
                        {"action": "accept"},
                    )
                    assert code == 200
                    return
                time.sleep(0.03)
            raise AssertionError("Run never entered waiting_input state")
        except Exception as error:
            responder_errors.append(error)

    responder_thread = threading.Thread(target=respond_once_waiting, daemon=True)
    responder_thread.start()

    stream_code, _headers, stream_bytes = _asgi_raw_request(
        app,
        "GET",
        f"/api/repos/sse-waiting-repo/runs/{run_id}/stream",
    )
    responder_thread.join(timeout=5.0)
    assert not responder_errors
    assert stream_code == 200

    events = _parse_sse_events(stream_bytes.decode("utf-8"))
    state_changes = [payload for name, payload in events if name == "state_change"]
    statuses = [item["status"] for item in state_changes]
    assert "waiting_input" in statuses
    assert "completed" in statuses

    waiting_event = next(item for item in state_changes if item["status"] == "waiting_input")
    assert waiting_event["state"] == "WAITING_INPUT"
    assert waiting_event["pending_prompt"] == "Apply changes? [y/N]:"
    assert waiting_event["suggested_actions"] == ["accept", "reject", "enter"]

    combined_logs = "".join(payload["chunk"] for name, payload in events if name == "log")
    assert "[USER INPUT] accept (y)" in combined_logs
    assert "ANSWER=y" in combined_logs
    assert "FINISHED_OK" in combined_logs

    assert events[-1][0] == "done"
    assert events[-1][1]["status"] == "completed"


def test_sse_emits_state_change_for_needs_input(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "sse-needs-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Migrate records\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-question-agent",
        (
            "import time\n"
            "time.sleep(0.2)\n"
            "print('Should I migrate the existing records too?', flush=True)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/sse-needs-repo/run-current",
        {"runner": "agy"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]

    stream_code, _headers, stream_bytes = _asgi_raw_request(
        app,
        "GET",
        f"/api/repos/sse-needs-repo/runs/{run_id}/stream",
    )
    assert stream_code == 200

    events = _parse_sse_events(stream_bytes.decode("utf-8"))
    state_changes = [payload for name, payload in events if name == "state_change"]
    assert any(
        item["status"] == "needs_input"
        and item["state"] == "NEEDS_INPUT"
        and item["pending_prompt"] == "Should I migrate the existing records too?"
        for item in state_changes
    )
    assert events[-1][0] == "done"
    assert events[-1][1]["status"] == "needs_input"


def test_phase4_static_assets_and_markup(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "ui-phase4-repo")
    os.makedirs(repo_dir)
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
    )
    app = create_app(config=config, hydrate_env=False, run_manager=RunManager(config))

    index_code, _headers, index_bytes = _asgi_raw_request(app, "GET", "/")
    assert index_code == 200
    html = index_bytes.decode("utf-8")
    for element_id in (
        "repo-alert-banner",
        "repo-alert-jump-btn",
        "prompt-progress",
        "prompt-progress-track",
        "prompt-progress-fill",
        "prompt-progress-label",
        "prompt-collapse-bar",
        "toggle-all-prompts-btn",
        "run-prompt-progress",
        "run-prompt-progress-track",
        "run-prompt-progress-fill",
        "run-prompt-progress-label",
        "agent-prompt-card",
        "agent-prompt-text",
        "agent-prompt-quick-actions",
        "prompt-accept-btn",
        "prompt-reject-btn",
        "prompt-enter-btn",
        "agent-reply-form",
        "agent-reply-input",
        "agent-reply-send-btn",
    ):
        assert f'id="{element_id}"' in html
    assert html.index('id="prompt-progress"') < html.index('id="prompt-collapse-bar"') < html.index('id="prompt-lines"')
    assert html.index('id="run-detail-meta"') < html.index('id="run-prompt-progress"') < html.index('id="run-output-section"')

    css_code, _css_headers, css_bytes = _asgi_raw_request(app, "GET", "/static/styles.css")
    assert css_code == 200
    css_text = css_bytes.decode("utf-8")
    for css_token in (
        ".badge-waiting-input",
        ".badge-needs-input",
        "@keyframes pulse-amber",
        ".agent-prompt-card",
        ".log-line-user-input",
        ".prompt-progress",
        ".prompt-progress-fill",
        ".prompt-collapse-bar",
    ):
        assert css_token in css_text

    api_code, _api_headers, api_bytes = _asgi_raw_request(app, "GET", "/static/api.js")
    assert api_code == 200
    api_text = api_bytes.decode("utf-8")
    assert "sendRunInputApi" in api_text
    assert 'addEventListener("state_change"' in api_text

    interactive_code, _int_headers, interactive_bytes = _asgi_raw_request(
        app,
        "GET",
        "/static/interactive.js",
    )
    assert interactive_code == 200
    interactive_text = interactive_bytes.decode("utf-8")
    assert "renderInteractivePromptCard" in interactive_text
    assert "renderLogViewer" in interactive_text
    assert "[USER INPUT]" in interactive_text


def test_frontend_javascript_syntax_and_logic():
    static_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "src", "maestro", "static")
    )
    for filename in ("api.js", "render.js", "interactive.js", "app.js", "usage.js"):
        file_path = os.path.join(static_dir, filename)
        completed = subprocess.run(
            ["node", "--check", file_path],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, f"Syntax error in {filename}: {completed.stderr}"

    render_path = os.path.join(static_dir, "render.js")
    interactive_path = os.path.join(static_dir, "interactive.js")
    with open(render_path, "r", encoding="utf-8") as handle:
        render_source = handle.read()
    with open(interactive_path, "r", encoding="utf-8") as handle:
        interactive_source = handle.read()

    node_script = (
        "const renderSource = " + json.dumps(render_source) + ";\n"
        "const interactiveSource = " + json.dumps(interactive_source) + ";\n"
        "const strippedInteractive = interactiveSource.replace(/^import .*$/gm, '');\n"
        "const combined = renderSource.replace(/^export /gm, '') + '\\n' + strippedInteractive.replace(/^export /gm, '');\n"
        "const loader = new Function(combined + '\\nreturn { badgeClassForStatus, computePromptProgress, computeVisiblePromptLines, resolveRunPromptFile, renderRunPromptProgress, isUserInputLogLine, resolveInteractiveRunContext };');\n"
        "const api = loader();\n"
        "if (api.badgeClassForStatus('WAITING_INPUT') !== 'badge badge-waiting-input') throw new Error('bad waiting badge');\n"
        "if (api.badgeClassForStatus('NEEDS_INPUT') !== 'badge badge-needs-input') throw new Error('bad needs badge');\n"
        "const pNull = api.computePromptProgress(null);\n"
        "if (pNull.completed !== 0 || pNull.total !== 0 || pNull.percent !== 0) throw new Error('bad null progress');\n"
        "const pPending = api.computePromptProgress({ status: 'PENDING', total_prompts: 5, remaining_prompts: 5 });\n"
        "if (pPending.completed !== 0 || pPending.total !== 5 || pPending.percent !== 0) throw new Error('bad pending progress');\n"
        "const pActive = api.computePromptProgress({ status: 'ACTIVE', total_prompts: 5, remaining_prompts: 2 });\n"
        "if (pActive.completed !== 3 || pActive.total !== 5 || pActive.percent !== 60) throw new Error('bad active progress');\n"
        "const pLast = api.computePromptProgress({ status: 'ACTIVE', total_prompts: 5, remaining_prompts: 0 });\n"
        "if (pLast.completed !== 5 || pLast.total !== 5 || pLast.percent !== 100) throw new Error('bad last progress');\n"
        "const pComplete = api.computePromptProgress({ status: 'COMPLETE', total_prompts: 5, remaining_prompts: 0 });\n"
        "if (pComplete.completed !== 5 || pComplete.total !== 5 || pComplete.percent !== 100) throw new Error('bad complete progress');\n"
        "const pEmpty = api.computePromptProgress({ status: 'PENDING', total_prompts: 0, remaining_prompts: 0 });\n"
        "if (pEmpty.completed !== 0 || pEmpty.total !== 0 || pEmpty.percent !== 0) throw new Error('bad empty progress');\n"
        "function makeLines(count, arrowLineNumber) {\n"
        "  const result = [];\n"
        "  for (let ii = 1; ii <= count; ii += 1) {\n"
        "    result.push({ line_number: ii, raw_text: 'Prompt ' + ii, is_blank: false, has_arrow: ii === arrowLineNumber });\n"
        "  }\n"
        "  return result;\n"
        "}\n"
        "const visShort = api.computeVisiblePromptLines({ lines: makeLines(5, 5) }, false);\n"
        "if (visShort.canCollapse || visShort.isCollapsed || visShort.lines.length !== 5) throw new Error('should not collapse within first 5 rows');\n"
        "const visNoArrow = api.computeVisiblePromptLines({ lines: makeLines(8, -1) }, false);\n"
        "if (visNoArrow.canCollapse || visNoArrow.lines.length !== 8) throw new Error('should not collapse without arrow');\n"
        "const visCollapsed = api.computeVisiblePromptLines({ lines: makeLines(8, 6) }, false);\n"
        "if (!visCollapsed.canCollapse || !visCollapsed.isCollapsed || visCollapsed.hiddenCount !== 4 || visCollapsed.hiddenPromptCount !== 4 || visCollapsed.lines.length !== 4 || visCollapsed.lines[0].line_number !== 5) throw new Error('bad collapsed slice at row 6');\n"
        "const visExpanded = api.computeVisiblePromptLines({ lines: makeLines(8, 6) }, true);\n"
        "if (!visExpanded.canCollapse || visExpanded.isCollapsed || visExpanded.lines.length !== 8 || visExpanded.hiddenPromptCount !== 4) throw new Error('bad expanded slice');\n"
        "const spacedLines = [\n"
        "  { line_number: 1, raw_text: 'P1', is_blank: false, has_arrow: false },\n"
        "  { line_number: 2, raw_text: '', is_blank: true, has_arrow: false },\n"
        "  { line_number: 3, raw_text: 'P2', is_blank: false, has_arrow: false },\n"
        "  { line_number: 4, raw_text: '', is_blank: true, has_arrow: false },\n"
        "  { line_number: 5, raw_text: 'P3', is_blank: false, has_arrow: false },\n"
        "  { line_number: 6, raw_text: '', is_blank: true, has_arrow: false },\n"
        "  { line_number: 7, raw_text: '-> P4', is_blank: false, has_arrow: true },\n"
        "  { line_number: 8, raw_text: 'P5', is_blank: false, has_arrow: false },\n"
        "];\n"
        "const visSpaced = api.computeVisiblePromptLines({ lines: spacedLines }, false);\n"
        "if (!visSpaced.isCollapsed || visSpaced.hiddenPromptCount !== 2 || visSpaced.lines[0].line_number !== 5 || visSpaced.lines.length !== 4) throw new Error('bad spaced lines collapse');\n"
        "function makeClassList(initial) {\n"
        "  const items = new Set(initial);\n"
        "  return {\n"
        "    add: (name) => items.add(name),\n"
        "    remove: (name) => items.delete(name),\n"
        "    toggle: (name, force) => (force ? items.add(name) : items.delete(name)),\n"
        "    contains: (name) => items.has(name),\n"
        "  };\n"
        "}\n"
        "function makeProgressElements() {\n"
        "  const attrs = {};\n"
        "  return {\n"
        "    progressEl: { classList: makeClassList(['prompt-progress', 'hidden']) },\n"
        "    progressTrackEl: { setAttribute: (key, val) => { attrs[key] = val; }, getAttribute: (key) => attrs[key] },\n"
        "    progressFillEl: { style: { width: '0%' } },\n"
        "    progressLabelEl: { textContent: '' },\n"
        "  };\n"
        "}\n"
        "const samplePromptFiles = [{ rel_path: 'prompts.txt', status: 'ACTIVE', total_prompts: 5, remaining_prompts: 2 }];\n"
        "const runProgressEls = makeProgressElements();\n"
        "const matched = api.renderRunPromptProgress(runProgressEls, samplePromptFiles, { mode: 'run_current', prompt_rel_path: 'prompts.txt', prompt_line: 3 });\n"
        "if (!matched || runProgressEls.progressEl.classList.contains('hidden')) throw new Error('run progress should be visible for prompt-line job');\n"
        "if (runProgressEls.progressFillEl.style.width !== '60%' || runProgressEls.progressTrackEl.getAttribute('aria-valuenow') !== '60') throw new Error('bad run progress width');\n"
        "if (runProgressEls.progressLabelEl.textContent !== '3/5 tasks') throw new Error('bad run progress label');\n"
        "const feedbackMatched = api.renderRunPromptProgress(runProgressEls, samplePromptFiles, { mode: 'feedback', prompt_rel_path: null, prompt_line: null });\n"
        "if (feedbackMatched !== null || !runProgressEls.progressEl.classList.contains('hidden')) throw new Error('run progress should be hidden for feedback job');\n"
        "const unmatched = api.renderRunPromptProgress(runProgressEls, samplePromptFiles, { mode: 'run_current', prompt_rel_path: 'other.txt', prompt_line: 1 });\n"
        "if (unmatched !== null || !runProgressEls.progressEl.classList.contains('hidden')) throw new Error('run progress should be hidden when prompt file missing');\n"
        "if (!api.isUserInputLogLine('[2026-12-14T12:00:00Z] [USER INPUT] accept (y)')) throw new Error('missed user input line');\n"
        "if (api.isUserInputLogLine('normal output line')) throw new Error('false positive user input line');\n"
        "const waitCtx = api.resolveInteractiveRunContext({ status: 'WAITING_INPUT', active_run: { run_id: 'r1', status: 'waiting_input', pending_prompt: 'Proceed? [y/N]:', suggested_actions: ['accept', 'reject', 'enter'], runner: 'agy' }, last_run: null });\n"
        "if (!waitCtx || !waitCtx.isLivePty || waitCtx.mode !== 'WAITING_INPUT') throw new Error('bad waiting context');\n"
        "const needsCtx = api.resolveInteractiveRunContext({ status: 'NEEDS_INPUT', active_run: null, last_run: { run_id: 'r2', status: 'needs_input', pending_prompt: 'Which DB?', suggested_actions: [], runner: 'claude' } });\n"
        "if (!needsCtx || needsCtx.isLivePty || needsCtx.mode !== 'NEEDS_INPUT') throw new Error('bad needs context');\n"
        "const idleCtx = api.resolveInteractiveRunContext({ status: 'IDLE', active_run: null, last_run: { run_id: 'r3', status: 'completed' } });\n"
        "if (idleCtx !== null) throw new Error('expected null for idle');\n"
        "console.log('JS_LOGIC_OK');\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "JS_LOGIC_OK" in completed.stdout


def _asgi_stream_until(
    app,
    path: str,
    stop_when,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
    query_string: bytes = b"",
) -> tuple[int, str]:
    status_holder: dict[str, int] = {}
    body_chunks: list[bytes] = []
    headers = list(extra_headers) if extra_headers is not None else []

    async def run_request() -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query_string,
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
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect_event.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    body_chunks.append(chunk)
                    if stop_when(b"".join(body_chunks).decode("utf-8", errors="replace")):
                        disconnect_event.set()

        await app(scope, receive, send)

    anyio.run(run_request)
    return status_holder["code"], b"".join(body_chunks).decode("utf-8", errors="replace")


def test_sse_replays_file_logs_while_agent_is_idling_and_resumes_from_offset(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "sse-idle-replay-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Long running idle job\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-idling-agent",
        (
            "import sys, time\n"
            "print('EARLY_LINE_ONE', flush=True)\n"
            "print('EARLY_LINE_TWO', flush=True)\n"
            "sys.stdin.readline()\n"
            "print('LATE_LINE_THREE', flush=True)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runner_io=RunnerIOConfig(idle_prompt_seconds=10.0),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-2.5-pro"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/sse-idle-replay-repo/run-current",
        {"runner": "agy"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]

    deadline = time.monotonic() + 5.0
    initial_detail = None
    while time.monotonic() < deadline:
        detail_code, detail_body = _asgi_json(
            app,
            "GET",
            f"/api/repos/sse-idle-replay-repo/runs/{run_id}",
        )
        assert detail_code == 200
        if "EARLY_LINE_TWO" in detail_body["log_content"]:
            initial_detail = detail_body
            break
        time.sleep(0.05)
    else:
        raise AssertionError("Agent never wrote initial log lines to disk")
    assert initial_detail is not None
    assert initial_detail["log_offset"] == len(initial_detail["log_content"].encode("utf-8"))

    stream_path = f"/api/repos/sse-idle-replay-repo/runs/{run_id}/stream"
    code_one, text_one = _asgi_stream_until(
        app,
        stream_path,
        lambda accumulated: "EARLY_LINE_TWO" in accumulated,
    )
    assert code_one == 200
    events_one = _parse_sse_events(text_one)
    log_events_one = [payload for name, payload in events_one if name == "log"]
    combined_one = "".join(item["chunk"] for item in log_events_one)
    assert "EARLY_LINE_ONE" in combined_one
    assert "EARLY_LINE_TWO" in combined_one
    last_offset = log_events_one[-1]["offset"]
    assert isinstance(last_offset, int) and last_offset > 0
    assert f"id: {last_offset}" in text_one

    code_refresh, text_refresh = _asgi_stream_until(
        app,
        stream_path,
        lambda accumulated: "EARLY_LINE_TWO" in accumulated,
    )
    assert code_refresh == 200
    events_refresh = _parse_sse_events(text_refresh)
    combined_refresh = "".join(payload["chunk"] for name, payload in events_refresh if name == "log")
    assert "EARLY_LINE_ONE" in combined_refresh
    assert "EARLY_LINE_TWO" in combined_refresh

    input_code, _input_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/sse-idle-replay-repo/runs/{run_id}/input",
        {"action": "enter"},
    )
    assert input_code == 200

    code_resume, text_resume = _asgi_stream_until(
        app,
        stream_path,
        lambda accumulated: "event: done" in accumulated,
        extra_headers=[(b"last-event-id", str(last_offset).encode("ascii"))],
        query_string=b"offset=0",
    )
    assert code_resume == 200
    events_resume = _parse_sse_events(text_resume)
    combined_resume = "".join(payload["chunk"] for name, payload in events_resume if name == "log")
    assert "EARLY_LINE_ONE" not in combined_resume
    assert "EARLY_LINE_TWO" not in combined_resume
    assert "LATE_LINE_THREE" in combined_resume
    assert events_resume[-1][0] == "done"
