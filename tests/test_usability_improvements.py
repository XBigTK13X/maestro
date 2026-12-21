from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time

import anyio

from maestro.config import MaestroConfig, ProjectConfig, ProjectsConfig, RunnerConfig
from maestro.diagnostics import diagnose_run_outcome
from maestro.history import get_run_detail, list_runs
from maestro.main import create_app
from maestro.runner import RunManager
from maestro.usage import ApiBalance, BalanceEntry, LimitInfo, ServiceUsage, UsageReport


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


def test_diagnostics_explain_failures_and_no_changes():
    model_diag = diagnose_run_outcome(
        runner_name="codex",
        model="gpt-99-unknown",
        status="failed",
        exit_code=1,
        output_text="Error: invalid model 'gpt-99-unknown'\n",
        changed_files=[],
    )
    assert model_diag.failure_reason is not None
    assert "gpt-99-unknown" in model_diag.failure_reason
    assert model_diag.remediation_hint is not None
    assert model_diag.no_changes is True

    no_change_diag = diagnose_run_outcome(
        runner_name="agy",
        model="gemini-4-neon-medium",
        status="completed",
        exit_code=0,
        output_text="I inspected the project and nothing needed to be modified.\n",
        changed_files=[],
    )
    assert no_change_diag.no_changes is True
    assert no_change_diag.failure_reason == "agy completed without modifying any files."
    assert "nothing needed to be modified" in (no_change_diag.action_summary or "")


def test_failed_run_explanation_and_reply_recovery(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "diag-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Build widget\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "flaky-agent",
        (
            "import sys\n"
            "joined = ' '.join(sys.argv[1:])\n"
            "if 'User reply:' in joined:\n"
            "    print('Fixed after reply', flush=True)\n"
            "    sys.exit(0)\n"
            "print('Error: authentication failed - token expired', flush=True)\n"
            "sys.exit(1)\n"
        ),
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-4-neon-medium"])},
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/diag-repo/queue",
        {"mode": "run_current", "runner": "agy"},
    )
    assert start_code == 200
    assert start_body["status"] == "STARTED"
    failed_run_id = start_body["run"]["run_id"]
    finished = run_manager.wait_for_run("diag-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "failed"
    assert finished.failure_reason is not None
    assert "Authentication error" in finished.failure_reason

    reply_code, reply_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/diag-repo/runs/{failed_run_id}/input",
        {"text": "Token refreshed, retry now"},
    )
    assert reply_code == 200
    assert reply_body["mode"] == "continuation"
    recovered = run_manager.wait_for_run("diag-repo", timeout_seconds=5.0)
    assert recovered is not None
    assert recovered.status == "completed"


def test_per_job_usage_before_after_and_delta(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "usage-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Add tests\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-agy",
        "print('Done work', flush=True)\n",
    )

    snapshots = [
        UsageReport(
            checked_at="2026-12-16T18:00:00+00:00",
            services=[
                ServiceUsage(
                    name="agy (Gemini)",
                    tool="agy",
                    available=True,
                    limits={
                        "Window": LimitInfo(used=12.0, remaining=88.0, reset="Dec 16 22:00", warning=False),
                        "Weekly": LimitInfo(used=30.0, remaining=70.0, reset="Dec 20 00:00", warning=False),
                    },
                ),
                ServiceUsage(
                    name="agy (Claude and GPT)",
                    tool="agy",
                    available=True,
                    limits={
                        "Window": LimitInfo(used=5.0, remaining=95.0, reset="Dec 16 22:00", warning=False),
                    },
                ),
            ],
        ),
        UsageReport(
            checked_at="2026-12-16T18:02:00+00:00",
            services=[
                ServiceUsage(
                    name="agy (Gemini)",
                    tool="agy",
                    available=True,
                    limits={
                        "Window": LimitInfo(used=15.5, remaining=84.5, reset="Dec 16 22:00", warning=False),
                        "Weekly": LimitInfo(used=31.0, remaining=69.0, reset="Dec 20 00:00", warning=False),
                    },
                ),
                ServiceUsage(
                    name="agy (Claude and GPT)",
                    tool="agy",
                    available=True,
                    limits={
                        "Window": LimitInfo(used=5.0, remaining=95.0, reset="Dec 16 22:00", warning=False),
                    },
                ),
            ],
        ),
    ]
    recorded_calls: list[list[str]] = []

    def fake_usage_collector(tools=None, binaries=None, cwd=None) -> UsageReport:
        recorded_calls.append(list(tools or []))
        return snapshots.pop(0)

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"agy": RunnerConfig(binary=script_bin, models=["gemini-4-neon-medium"])},
    )
    run_manager = RunManager(config, track_usage=True, usage_collector=fake_usage_collector)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/usage-repo/queue",
        {"mode": "run_current", "runner": "agy", "model": "gemini-4-neon-medium"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]
    finished = run_manager.wait_for_run("usage-repo", timeout_seconds=5.0)
    assert finished is not None
    assert recorded_calls == [["agy"], ["agy"]]
    assert finished.usage is not None
    assert len(finished.usage.delta) == 1
    assert finished.usage.delta[0].service == "agy (Gemini)"
    window_delta = finished.usage.delta[0].periods[0]
    assert window_delta.period == "Window"
    assert window_delta.before_used == 12.0
    assert window_delta.after_used == 15.5
    assert window_delta.spent == 3.5

    detail = get_run_detail(config.repo_state_dir("usage-repo"), run_id)
    assert detail is not None
    assert "[maestro] usage before: agy (Gemini): Window 12%, Weekly 30%" in detail.log_content
    assert "[maestro] usage after: agy (Gemini): Window 15.5%, Weekly 31%" in detail.log_content
    assert "[maestro] usage spent: agy (Gemini): Window 12% -> 15.5% (+3.5%)" in detail.log_content


def test_per_job_deepseek_balance_before_after_and_delta(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "deepseek-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Refactor parser\n")

    script_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-opencode",
        "print('Done deepseek work', flush=True)\n",
    )

    snapshots = [
        UsageReport(
            checked_at="2026-12-21T18:00:00+00:00",
            balances=[
                ApiBalance(
                    name="deepseek",
                    available=True,
                    summary="$10.00",
                    infos=[
                        BalanceEntry(
                            currency="USD",
                            total="10.00",
                            granted="0.00",
                            topped_up="10.00",
                        )
                    ],
                )
            ],
        ),
        UsageReport(
            checked_at="2026-12-21T18:02:00+00:00",
            balances=[
                ApiBalance(
                    name="deepseek",
                    available=True,
                    summary="$9.85",
                    infos=[
                        BalanceEntry(
                            currency="USD",
                            total="9.85",
                            granted="0.00",
                            topped_up="9.85",
                        )
                    ],
                )
            ],
        ),
    ]
    recorded_calls: list[tuple[list[str], bool]] = []

    def fake_usage_collector(tools=None, binaries=None, cwd=None, include_balances=False) -> UsageReport:
        recorded_calls.append((list(tools or []), include_balances))
        return snapshots.pop(0)

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={"opencode": RunnerConfig(binary=script_bin, models=["deepseek/deepseek-chat"])},
    )
    run_manager = RunManager(config, track_usage=True, usage_collector=fake_usage_collector)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    start_code, start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/deepseek-repo/queue",
        {"mode": "run_current", "runner": "opencode", "model": "deepseek/deepseek-chat"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]
    finished = run_manager.wait_for_run("deepseek-repo", timeout_seconds=5.0)
    assert finished is not None
    assert recorded_calls == [([], True), ([], True)]
    assert finished.usage is not None
    assert finished.usage.delta == []
    assert len(finished.usage.balance_delta) == 1
    balance_entry = finished.usage.balance_delta[0]
    assert balance_entry.service == "deepseek"
    assert balance_entry.currency == "USD"
    assert balance_entry.before_total == 10.0
    assert balance_entry.after_total == 9.85
    assert balance_entry.spent == 0.15
    assert balance_entry.before_summary == "$10.00"
    assert balance_entry.after_summary == "$9.85"

    detail = get_run_detail(config.repo_state_dir("deepseek-repo"), run_id)
    assert detail is not None
    assert "[maestro] usage before: deepseek: $10.00" in detail.log_content
    assert "[maestro] usage after: deepseek: $9.85" in detail.log_content
    assert "[maestro] usage spent: deepseek: $10.00 -> $9.85 (-$0.15)" in detail.log_content


def test_job_queue_runs_sequentially_and_pauses_on_failure(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "queue-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Step one\nStep two\n")

    slow_ok = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "slow-ok",
        "import time; time.sleep(0.25); print('STEP_DONE', flush=True)\n",
    )
    fast_fail = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fast-fail",
        "import sys; print('Error: boom', flush=True); sys.exit(2)\n",
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={
            "agy": RunnerConfig(binary=slow_ok, models=["gemini-4-neon-medium"]),
            "claude": RunnerConfig(binary=fast_fail, models=["claude-sonnet-5-5"]),
        },
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    first_code, first_body = _asgi_json(
        app,
        "POST",
        "/api/repos/queue-repo/queue",
        {"mode": "run_current", "runner": "agy", "model": "gemini-4-neon-medium"},
    )
    assert first_code == 200
    assert first_body["status"] == "STARTED"

    second_code, second_body = _asgi_json(
        app,
        "POST",
        "/api/repos/queue-repo/queue",
        {"mode": "feedback", "runner": "claude", "model": "claude-sonnet-5-5", "prompt": "fail next"},
    )
    assert second_code == 200
    assert second_body["status"] == "QUEUED"

    third_code, third_body = _asgi_json(
        app,
        "POST",
        "/api/repos/queue-repo/queue",
        {"mode": "feedback", "runner": "agy", "prompt": "run after resume"},
    )
    assert third_code == 200
    assert third_body["status"] == "QUEUED"
    assert len(third_body["queue"]["items"]) == 2

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        queue_code, queue_body = _asgi_json(app, "GET", "/api/repos/queue-repo/queue")
        assert queue_code == 200
        if queue_body["paused"] and len(queue_body["items"]) == 1:
            break
        time.sleep(0.05)

    queue_code, queue_body = _asgi_json(app, "GET", "/api/repos/queue-repo/queue")
    assert queue_code == 200
    assert queue_body["paused"] is True
    assert len(queue_body["items"]) == 1

    resume_code, resume_body = _asgi_json(app, "POST", "/api/repos/queue-repo/queue/resume")
    assert resume_code == 200
    assert resume_body["status"] == "STARTED"
    run_manager.wait_for_run("queue-repo", timeout_seconds=5.0)

    runs = list_runs(config.repo_state_dir("queue-repo"))
    assert len(runs) == 3
    assert runs[0].status == "completed"
    assert runs[1].status == "failed"
    assert runs[2].status == "completed"


def test_simplified_top_dropdown_ui_and_no_auto_usage_polling(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "ui-simple-repo")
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
        "project-select",
        "view-select",
        "view-jobs-btn",
        "controls-panel",
        "run-launch-controls",
        "advance-run-btn",
        "prompt-file-path",
        "markdown-file-select",
        "queue-panel",
        "run-detail-usage",
        "run-output-toolbar",
        "run-final-output",
        "toggle-full-log-btn",
        "agent-prompt-summary",
        "agent-prompt-hint",
    ):
        assert f'id="{element_id}"' in html
    assert 'id="prompt-file-select"' not in html
    assert 'id="usage-bar"' not in html
    assert 'id="refresh-usage-btn"' not in html
    assert 'class="tab-bar"' not in html
    assert 'id="move-forward-btn"' not in html
    assert 'id="run-current-btn"' not in html
    assert 'id="selected-repo-name"' not in html
    assert 'id="selected-repo-path"' not in html
    assert html.index('id="view-jobs-btn"') < html.index('id="usage-nav-btn"')
    assert html.index('id="view-jobs-btn"') < html.index('class="top-nav-grid"')
    assert html.index('id="run-output-section"') < html.index('id="run-detail-git"')
    assert html.index('id="run-final-output"') < html.index('id="run-detail-git"')
    controls_grid_start = html.index('class="controls-grid"')
    controls_grid_end = html.index('</form>', controls_grid_start)
    assert controls_grid_start < html.index('id="advance-run-btn"') < html.index('id="feedback-form"') < controls_grid_end

    app_code, _app_headers, app_bytes = _asgi_raw_request(app, "GET", "/static/app.js")
    assert app_code == 200
    app_text = app_bytes.decode("utf-8")
    assert "fetchUsage" not in app_text
    assert "queueJobApi" in app_text
    assert 'dom.runLaunchControls.classList.toggle("hidden", isRunning)' in app_text
    assert "Queue Next" not in app_text
    assert "Queue Current" not in app_text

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
        "const loader = new Function(combined + '\\nreturn { resolveInteractiveRunContext, formatJobUsageSummary, formatCompactUsageSpent, formatStreamJsonLine };');\n"
        "const api = loader();\n"
        "const failedCtx = api.resolveInteractiveRunContext({ status: 'FAILED', active_run: null, last_run: { run_id: 'f1', status: 'failed', failure_reason: 'Model rejected', runner: 'codex' } });\n"
        "if (!failedCtx || failedCtx.mode !== 'FAILED' || failedCtx.pendingPrompt !== 'Model rejected') throw new Error('bad failed context');\n"
        "const noActCtx = api.resolveInteractiveRunContext({ status: 'IDLE', active_run: null, last_run: { run_id: 'c1', status: 'completed', failure_reason: 'No files changed', runner: 'agy' } });\n"
        "if (!noActCtx || noActCtx.mode !== 'NO_ACTION' || noActCtx.replyTransport !== 'feedback') throw new Error('bad no-action context');\n"
        "const summary = api.formatJobUsageSummary({ delta: [{ service: 'agy (Gemini)', periods: [{ period: 'Window', before_used: 10, after_used: 12.5, spent: 2.5 }] }] });\n"
        "if (!summary.includes('Window 10% -> 12.5% (+2.5%)')) throw new Error('bad usage summary');\n"
        "const balanceSummary = api.formatJobUsageSummary({ balance_delta: [{ service: 'deepseek', currency: 'USD', before_total: 10, after_total: 9.85, spent: 0.15, before_summary: '$10.00', after_summary: '$9.85' }] });\n"
        "if (balanceSummary !== 'deepseek: $10.00 -> $9.85 (-$0.15)') throw new Error('bad balance usage summary: ' + balanceSummary);\n"
        "const compactBalance = api.formatCompactUsageSpent({ balance_delta: [{ service: 'deepseek', currency: 'USD', spent: 0.15 }] });\n"
        "if (compactBalance !== 'deepseek -$0.15') throw new Error('bad compact balance spent: ' + compactBalance);\n"
        "const toolLines = api.formatStreamJsonLine(JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text: 'Checking files' }, { type: 'tool_use', name: 'Bash', input: { command: 'pytest -q' } }] } }));\n"
        "if (!toolLines || toolLines.length !== 2 || toolLines[0].text !== 'Checking files' || toolLines[1].text !== '[tool] Bash: pytest -q') throw new Error('bad stream json assistant formatting');\n"
        "const plainLine = api.formatStreamJsonLine('plain codex output');\n"
        "if (plainLine !== null) throw new Error('plain line should pass through');\n"
        "console.log('USABILITY_JS_OK');\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "USABILITY_JS_OK" in completed.stdout


def test_single_prompt_file_and_markdown_dir_scanning(tmp_path):
    from maestro.repo_files import resolve_markdown_dir, resolve_prompt_file, scan_repo_state
    import pytest

    repo_dir = os.path.join(str(tmp_path), "docs-repo")
    md_dir = os.path.join(repo_dir, "airef", "rrk")
    os.makedirs(md_dir)
    prompt_abs = os.path.join(md_dir, "prompt.txt")
    with open(prompt_abs, "w", encoding="utf-8") as handle:
        handle.write("-> Do step 1\nDo step 2\n")
    with open(os.path.join(md_dir, "10-late.md"), "w", encoding="utf-8") as handle:
        handle.write("- [ ] Late task\n")
    with open(os.path.join(md_dir, "2-early.md"), "w", encoding="utf-8") as handle:
        handle.write("- [x] Early task\n")
    with open(os.path.join(md_dir, "ignore.txt"), "w", encoding="utf-8") as handle:
        handle.write("not markdown\n")

    assert resolve_prompt_file(repo_dir, prompt_abs) == ["airef/rrk/prompt.txt"]
    assert resolve_markdown_dir(repo_dir, md_dir) == [
        "airef/rrk/2-early.md",
        "airef/rrk/10-late.md",
    ]
    assert resolve_markdown_dir(repo_dir, "airef/rrk") == [
        "airef/rrk/2-early.md",
        "airef/rrk/10-late.md",
    ]

    state = scan_repo_state(repo_dir, prompt_file=prompt_abs, markdown_dir=md_dir)
    assert [item.rel_path for item in state.prompt_files] == ["airef/rrk/prompt.txt"]
    assert [item.rel_path for item in state.markdown_files] == [
        "airef/rrk/2-early.md",
        "airef/rrk/10-late.md",
    ]

    with pytest.raises(ValueError):
        resolve_markdown_dir(repo_dir, "../outside")


def test_live_config_reload_picks_up_prompt_and_markdown_changes(tmp_path):
    from maestro.config import load_config

    repo_dir = os.path.join(str(tmp_path), "reload-repo")
    docs_v1 = os.path.join(repo_dir, "v1")
    docs_v2 = os.path.join(repo_dir, "v2")
    os.makedirs(docs_v1)
    os.makedirs(docs_v2)

    with open(os.path.join(docs_v1, "prompt.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> V1 prompt\n")
    with open(os.path.join(docs_v1, "01.md"), "w", encoding="utf-8") as handle:
        handle.write("- [ ] V1 task\n")
    with open(os.path.join(docs_v2, "prompt.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> V2 prompt\n")
    with open(os.path.join(docs_v2, "02.md"), "w", encoding="utf-8") as handle:
        handle.write("- [ ] V2 task\n")

    config_path = os.path.join(str(tmp_path), "maestro.toml")
    state_dir = os.path.join(str(tmp_path), "state")
    with open(config_path, "w", encoding="utf-8") as handle:
        handle.write(
            f'state_dir = "{state_dir}"\n\n'
            "[[projects.paths]]\n"
            f'path = "{repo_dir}"\n'
            'prompt_file = "v1/prompt.txt"\n'
            'markdown_dir = "v1"\n'
        )

    initial_cfg = load_config(config_path)
    app = create_app(
        config=initial_cfg,
        config_path=config_path,
        hydrate_env=False,
        run_manager=RunManager(initial_cfg),
    )

    state_code_1, state_body_1 = _asgi_json(app, "GET", "/api/repos/reload-repo/state")
    assert state_code_1 == 200
    assert state_body_1["files"]["active_prompt_file"] == "v1/prompt.txt"
    assert [item["rel_path"] for item in state_body_1["files"]["markdown_files"]] == ["v1/01.md"]

    with open(config_path, "w", encoding="utf-8") as handle:
        handle.write(
            f'state_dir = "{state_dir}"\n\n'
            "[[projects.paths]]\n"
            f'path = "{repo_dir}"\n'
            'prompt_file = "v2/prompt.txt"\n'
            'markdown_dir = "v2"\n'
        )

    reload_code, reload_body = _asgi_json(app, "POST", "/api/config/reload")
    assert reload_code == 200
    assert reload_body["reloaded"] is True
    assert reload_body["repo_count"] == 1

    state_code_2, state_body_2 = _asgi_json(app, "GET", "/api/repos/reload-repo/state")
    assert state_code_2 == 200
    assert state_body_2["files"]["active_prompt_file"] == "v2/prompt.txt"
    assert [item["rel_path"] for item in state_body_2["files"]["markdown_files"]] == ["v2/02.md"]

    with open(config_path, "w", encoding="utf-8") as handle:
        handle.write("not valid = [ toml\n")

    bad_code, _bad_body = _asgi_json(app, "POST", "/api/config/reload")
    assert bad_code == 400

    state_code_3, state_body_3 = _asgi_json(app, "GET", "/api/repos/reload-repo/state")
    assert state_code_3 == 200
    assert state_body_3["files"]["active_prompt_file"] == "v2/prompt.txt"

    index_code, _headers, index_bytes = _asgi_raw_request(app, "GET", "/")
    assert index_code == 200
    assert 'id="reload-config-btn"' in index_bytes.decode("utf-8")


def test_project_default_runner_and_model_exposed_via_api(tmp_path):
    from maestro.config import load_config

    repo_dir = os.path.join(str(tmp_path), "defaults-repo")
    os.makedirs(repo_dir)
    config_path = os.path.join(str(tmp_path), "maestro.toml")
    with open(config_path, "w", encoding="utf-8") as handle:
        handle.write(
            f'state_dir = "{os.path.join(str(tmp_path), "state")}"\n\n'
            "[[projects.paths]]\n"
            f'path = "{repo_dir}"\n'
            'default_runner = "codex"\n'
            'default_model = "gpt-5.4"\n'
        )

    cfg = load_config(config_path)
    app = create_app(
        config=cfg,
        config_path=config_path,
        hydrate_env=False,
        run_manager=RunManager(cfg),
    )

    repos_code, repos_body = _asgi_json(app, "GET", "/api/repos")
    assert repos_code == 200
    assert repos_body[0]["default_runner"] == "codex"
    assert repos_body[0]["default_model"] == "gpt-5.4"

    state_code, state_body = _asgi_json(app, "GET", "/api/repos/defaults-repo/state")
    assert state_code == 200
    assert state_body["repo"]["default_runner"] == "codex"
    assert state_body["repo"]["default_model"] == "gpt-5.4"


def test_claude_stream_json_control_protocol_interactive_approval(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "claude-ctrl-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Survey animations\n")

    fake_claude = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-claude-ctrl",
        (
            "import json, sys\n"
            "first_line = sys.stdin.readline()\n"
            "user_msg = json.loads(first_line)\n"
            "assert user_msg['type'] == 'user'\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-ctrl-1'}), flush=True)\n"
            "print(json.dumps({\n"
            "    'type': 'control_request',\n"
            "    'request_id': 'req-bash-1',\n"
            "    'request': {'subtype': 'can_use_tool', 'tool_name': 'Bash', 'input': {'command': 'tools/game_context.sh rrk'}}\n"
            "}), flush=True)\n"
            "resp1 = json.loads(sys.stdin.readline())\n"
            "assert resp1['type'] == 'control_response'\n"
            "assert resp1['response']['request_id'] == 'req-bash-1'\n"
            "assert resp1['response']['response']['behavior'] == 'allow'\n"
            "print(json.dumps({\n"
            "    'type': 'control_request',\n"
            "    'request_id': 'req-write-2',\n"
            "    'request': {'subtype': 'can_use_tool', 'tool_name': 'Write', 'input': {'file_path': 'work/scratch/peek.py'}}\n"
            "}), flush=True)\n"
            "resp2 = json.loads(sys.stdin.readline())\n"
            "assert resp2['response']['request_id'] == 'req-write-2'\n"
            "assert resp2['response']['response']['behavior'] == 'deny'\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'session_id': 'sess-ctrl-1', 'result': 'Survey complete.'}), flush=True)\n"
            "sys.stdin.read()\n"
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
        "/api/repos/claude-ctrl-repo/queue",
        {"mode": "run_current", "runner": "claude", "model": "claude-sonnet-5-5"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        active = run_manager.get_active_run("claude-ctrl-repo")
        if active is not None and active.status == "waiting_input":
            break
        time.sleep(0.02)

    status_code_1, status_body_1 = _asgi_json(app, "GET", "/api/repos/claude-ctrl-repo/status")
    assert status_code_1 == 200
    assert status_body_1["status"] == "WAITING_INPUT"
    assert status_body_1["pending_prompt"] == "Allow Bash: tools/game_context.sh rrk"

    accept_code, _accept_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/claude-ctrl-repo/runs/{run_id}/input",
        {"action": "accept"},
    )
    assert accept_code == 200

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        active = run_manager.get_active_run("claude-ctrl-repo")
        if active is not None and active.status == "waiting_input" and "Write" in (active.pending_prompt or ""):
            break
        time.sleep(0.02)

    status_code_2, status_body_2 = _asgi_json(app, "GET", "/api/repos/claude-ctrl-repo/status")
    assert status_code_2 == 200
    assert status_body_2["pending_prompt"] == "Allow Write: work/scratch/peek.py"

    reject_code, _reject_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/claude-ctrl-repo/runs/{run_id}/input",
        {"action": "reject"},
    )
    assert reject_code == 200

    finished = run_manager.wait_for_run("claude-ctrl-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"
    assert finished.exit_code == 0

    detail = get_run_detail(config.repo_state_dir("claude-ctrl-repo"), run_id)
    assert detail is not None
    assert "[USER INPUT] accept (allow Bash)" in detail.log_content
    assert "[USER INPUT] reject (deny Write)" in detail.log_content


def test_force_kill_and_dismiss_failed_run(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "kill-repo")
    os.makedirs(repo_dir)
    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Do work\n")

    fail_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fail-now",
        "import sys; print('Error: failed', flush=True); sys.exit(1)\n",
    )
    sleep_bin = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "sleep-now",
        "import time; print('sleeping', flush=True); time.sleep(30)\n",
    )

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[ProjectConfig(path=repo_dir, prompt_file="prompts.txt")]
        ),
        runners={
            "agy": RunnerConfig(binary=fail_bin, models=["gemini-4-neon-medium"]),
            "codex": RunnerConfig(binary=sleep_bin, models=["gpt-6.3-astra"]),
        },
    )
    run_manager = RunManager(config)
    app = create_app(config=config, hydrate_env=False, run_manager=run_manager)

    _code, _body = _asgi_json(
        app,
        "POST",
        "/api/repos/kill-repo/queue",
        {"mode": "run_current", "runner": "agy"},
    )
    run_manager.wait_for_run("kill-repo", timeout_seconds=5.0)

    status_before, status_body_before = _asgi_json(app, "GET", "/api/repos/kill-repo/status")
    assert status_before == 200
    assert status_body_before["status"] == "FAILED"

    dismiss_code, dismiss_body = _asgi_json(app, "POST", "/api/repos/kill-repo/dismiss")
    assert dismiss_code == 200
    assert dismiss_body["stopped"] is True
    assert dismiss_body["run"]["status"] == "stopped"

    status_after, status_body_after = _asgi_json(app, "GET", "/api/repos/kill-repo/status")
    assert status_after == 200
    assert status_body_after["status"] == "IDLE"

    _start_code, _start_body = _asgi_json(
        app,
        "POST",
        "/api/repos/kill-repo/queue",
        {"mode": "run_current", "runner": "codex"},
    )
    kill_code, kill_body = _asgi_json(
        app,
        "POST",
        "/api/repos/kill-repo/stop",
        {"force": True},
    )
    assert kill_code == 200
    assert kill_body["stopped"] is True
    assert kill_body["run"]["status"] == "stopped"
    assert run_manager.is_repo_running("kill-repo") is False


def test_claude_permissions_whitelist_matching_and_auto_approve(tmp_path):
    from maestro.claude_permissions import load_claude_permissions, match_claude_auto_approve

    repo_dir = os.path.join(str(tmp_path), "perm-repo")
    claude_dir = os.path.join(repo_dir, ".claude")
    os.makedirs(claude_dir)

    user_settings = os.path.join(str(tmp_path), "user-settings.json")
    with open(user_settings, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "permissions": {
                    "allow": ["Bash(uv run:*)", "Bash(grep:*)", "Bash(sed:*)"],
                    "deny": ["Bash(rm -rf:*)"],
                }
            },
            handle,
        )

    with open(os.path.join(claude_dir, "settings.local.json"), "w", encoding="utf-8") as handle:
        json.dump(
            {
                "permissions": {
                    "allow": ["Bash(tools/game_context.sh:*)", "Write(work/**)"],
                }
            },
            handle,
        )

    perms = load_claude_permissions(repo_dir, user_settings_path=user_settings)
    assert match_claude_auto_approve("Bash", {"command": "uv run pytest"}, repo_dir, perms) == "Bash(uv run:*)"
    assert match_claude_auto_approve("Bash", {"command": "tools/game_context.sh rrk"}, repo_dir, perms) == "Bash(tools/game_context.sh:*)"
    assert match_claude_auto_approve("Bash", {"command": "grep foo bar.py | sed s/a/b/"}, repo_dir, perms) is not None
    assert match_claude_auto_approve("Bash", {"command": "rm -rf /tmp/x"}, repo_dir, perms) is None
    assert match_claude_auto_approve("Bash", {"command": "uv run pytest && rm -rf /"}, repo_dir, perms) is None
    assert match_claude_auto_approve("Write", {"file_path": "work/scratch/ani.py"}, repo_dir, perms) == "Write(work/**)"
    assert match_claude_auto_approve("Write", {"file_path": "src/main.py"}, repo_dir, perms) is None

    with open(os.path.join(repo_dir, "prompts.txt"), "w", encoding="utf-8") as handle:
        handle.write("-> Run context then edit\n")

    fake_claude = _write_script(
        os.path.join(str(tmp_path), "bin"),
        "fake-claude-whitelist",
        (
            "import json, sys\n"
            "sys.stdin.readline()\n"
            "print(json.dumps({\n"
            "    'type': 'control_request',\n"
            "    'request_id': 'req-auto-1',\n"
            "    'request': {'subtype': 'can_use_tool', 'tool_name': 'Bash', 'input': {'command': 'tools/game_context.sh rrk'}}\n"
            "}), flush=True)\n"
            "resp1 = json.loads(sys.stdin.readline())\n"
            "assert resp1['response']['response']['behavior'] == 'allow'\n"
            "print(json.dumps({\n"
            "    'type': 'control_request',\n"
            "    'request_id': 'req-manual-2',\n"
            "    'request': {'subtype': 'can_use_tool', 'tool_name': 'Write', 'input': {'file_path': 'src/new.py'}}\n"
            "}), flush=True)\n"
            "resp2 = json.loads(sys.stdin.readline())\n"
            "assert resp2['response']['response']['behavior'] == 'allow'\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'Done.'}), flush=True)\n"
            "sys.stdin.read()\n"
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
        "/api/repos/perm-repo/queue",
        {"mode": "run_current", "runner": "claude"},
    )
    assert start_code == 200
    run_id = start_body["run"]["run_id"]

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        active = run_manager.get_active_run("perm-repo")
        if active is not None and active.status == "waiting_input":
            break
        time.sleep(0.02)

    status_code, status_body = _asgi_json(app, "GET", "/api/repos/perm-repo/status")
    assert status_code == 200
    assert status_body["status"] == "WAITING_INPUT"
    assert status_body["pending_prompt"] == "Allow Write: src/new.py"

    accept_code, _accept_body = _asgi_json(
        app,
        "POST",
        f"/api/repos/perm-repo/runs/{run_id}/input",
        {"action": "accept"},
    )
    assert accept_code == 200
    finished = run_manager.wait_for_run("perm-repo", timeout_seconds=5.0)
    assert finished is not None
    assert finished.status == "completed"

    detail = get_run_detail(config.repo_state_dir("perm-repo"), run_id)
    assert detail is not None
    assert "[maestro] auto-approved Bash (Bash(tools/game_context.sh:*))" in detail.log_content
    assert "[USER INPUT] accept (allow Write)" in detail.log_content


def test_navigating_to_prompts_or_markdown_reads_latest_from_disk(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "fresh-disk-repo")
    docs_dir = os.path.join(repo_dir, "docs")
    os.makedirs(docs_dir)
    prompt_path = os.path.join(repo_dir, "prompts.txt")
    md_path = os.path.join(docs_dir, "plan.md")

    with open(prompt_path, "w", encoding="utf-8") as handle:
        handle.write("-> Initial prompt\n")
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write("- [ ] Initial item\n")

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[
                ProjectConfig(
                    path=repo_dir,
                    prompt_file="prompts.txt",
                    markdown_dir="docs",
                )
            ]
        ),
    )
    app = create_app(config=config, hydrate_env=False, run_manager=RunManager(config))

    code_1, headers_1, body_1 = _asgi_raw_request(app, "GET", "/api/repos/fresh-disk-repo/state")
    assert code_1 == 200
    assert headers_1.get("cache-control") == "no-store"
    payload_1 = json.loads(body_1.decode("utf-8"))
    assert payload_1["files"]["current_prompt"] == "Initial prompt"
    assert payload_1["files"]["markdown_files"][0]["content"] == "- [ ] Initial item\n"

    with open(prompt_path, "w", encoding="utf-8") as handle:
        handle.write("-> Updated prompt from disk\nNext prompt\n")
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write("- [x] Updated item from disk\n")
    with open(os.path.join(docs_dir, "second.md"), "w", encoding="utf-8") as handle:
        handle.write("- [ ] Newly added markdown\n")

    code_2, headers_2, body_2 = _asgi_raw_request(app, "GET", "/api/repos/fresh-disk-repo/state")
    assert code_2 == 200
    assert headers_2.get("cache-control") == "no-store"
    payload_2 = json.loads(body_2.decode("utf-8"))
    assert payload_2["files"]["current_prompt"] == "Updated prompt from disk"
    assert payload_2["files"]["next_prompt"] == "Next prompt"
    md_by_path = {item["rel_path"]: item for item in payload_2["files"]["markdown_files"]}
    assert md_by_path["docs/plan.md"]["content"] == "- [x] Updated item from disk\n"
    assert md_by_path["docs/plan.md"]["completed_items"] == 1
    assert md_by_path["docs/second.md"]["content"] == "- [ ] Newly added markdown\n"

    api_code, _api_headers, api_bytes = _asgi_raw_request(app, "GET", "/static/api.js")
    assert api_code == 200
    assert 'cache: "no-store"' in api_bytes.decode("utf-8")

    app_code, _app_headers, app_bytes = _asgi_raw_request(app, "GET", "/static/app.js")
    assert app_code == 200
    app_text = app_bytes.decode("utf-8")
    assert "refreshRepoFilesFromDisk" in app_text
    assert 'nextView === "prompts" || nextView === "markdown"' in app_text


def test_url_project_tracking_and_runner_defaults(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "url-repo")
    os.makedirs(repo_dir)
    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[
                ProjectConfig(
                    path=repo_dir,
                    default_runner="codex",
                    default_model="gpt-6.3-astra",
                )
            ]
        ),
    )
    app = create_app(config=config, hydrate_env=False, run_manager=RunManager(config))

    asset_code, _asset_headers, asset_bytes = _asgi_raw_request(app, "GET", "/static/project_url.js")
    assert asset_code == 200
    project_url_source = asset_bytes.decode("utf-8")

    app_code, _app_headers, app_bytes = _asgi_raw_request(app, "GET", "/static/app.js")
    assert app_code == 200
    app_text = app_bytes.decode("utf-8")
    assert "getProjectFromSearch" in app_text
    assert "resolveSelectedProject" in app_text
    assert "resolveProjectRunnerDefaults" in app_text
    assert 'window.addEventListener("popstate"' in app_text
    assert "window.history.pushState" in app_text
    assert "window.history.replaceState" in app_text

    usage_code, _usage_headers, usage_bytes = _asgi_raw_request(app, "GET", "/static/usage.js")
    assert usage_code == 200
    usage_text = usage_bytes.decode("utf-8")
    assert "getProjectFromSearch" in usage_text
    assert "buildHomeUrl" in usage_text

    node_script = (
        "const source = " + json.dumps(project_url_source) + ";\n"
        "const stripped = source.replace(/^export /gm, '');\n"
        "const loader = new Function(stripped + '\\nreturn { getProjectFromSearch, buildProjectUrl, buildUsageUrl, buildHomeUrl, resolveSelectedProject, resolveProjectRunnerDefaults };');\n"
        "const api = loader();\n"
        "if (api.getProjectFromSearch('?project=tlc-portal') !== 'tlc-portal') throw new Error('bad search parse');\n"
        "if (api.getProjectFromSearch('?other=1') !== null) throw new Error('expected null when missing');\n"
        "if (api.getProjectFromSearch('?project=   ') !== null) throw new Error('expected null when blank');\n"
        "if (api.buildProjectUrl('http://localhost:8420/?foo=bar#top', 'watt-web') !== '/?foo=bar&project=watt-web#top') throw new Error('bad buildProjectUrl');\n"
        "if (api.buildProjectUrl('http://localhost:8420/?project=watt-web', null) !== '/') throw new Error('bad buildProjectUrl remove');\n"
        "if (api.buildUsageUrl('tlc-portal') !== '/usage?project=tlc-portal') throw new Error('bad buildUsageUrl');\n"
        "if (api.buildHomeUrl('tlc-portal') !== '/?project=tlc-portal') throw new Error('bad buildHomeUrl');\n"
        "const repos = [{ slug: 'frolicfolk', default_runner: 'codex', default_model: 'gpt-6.3-astra' }, { slug: 'tlc-portal', default_runner: 'claude', default_model: 'claude-sonnet-5-5' }];\n"
        "if (api.resolveSelectedProject(repos, { urlProject: 'tlc-portal', currentProject: 'frolicfolk', savedProject: 'frolicfolk' }) !== 'tlc-portal') throw new Error('url must win over saved');\n"
        "if (api.resolveSelectedProject(repos, { urlProject: 'missing', currentProject: null, savedProject: 'tlc-portal' }) !== 'tlc-portal') throw new Error('fallback to saved failed');\n"
        "if (api.resolveSelectedProject(repos, { urlProject: 'missing', currentProject: null, savedProject: 'also-missing' }) !== 'frolicfolk') throw new Error('fallback to first failed');\n"
        "if (api.resolveSelectedProject([], { urlProject: 'tlc-portal' }) !== null) throw new Error('empty repos should return null');\n"
        "const runners = [\n"
        "  { name: 'agy', models: ['gemini-4-neon-medium', 'claude-opus-5-5-medium'], default_model: 'gemini-4-neon-medium' },\n"
        "  { name: 'claude', models: ['claude-sonnet-5-5', 'claude-opus-5-5'], default_model: 'claude-sonnet-5-5' },\n"
        "  { name: 'codex', models: ['gpt-6.3-astra'], default_model: 'gpt-6.3-astra' },\n"
        "];\n"
        "const claudeDefaults = api.resolveProjectRunnerDefaults(repos[1], runners);\n"
        "if (claudeDefaults.runnerName !== 'claude' || claudeDefaults.modelName !== 'claude-sonnet-5-5') throw new Error('bad project defaults');\n"
        "const fallbackDefaults = api.resolveProjectRunnerDefaults({ slug: 'x', default_runner: 'unknown', default_model: 'nope' }, runners);\n"
        "if (fallbackDefaults.runnerName !== 'agy' || fallbackDefaults.modelName !== 'gemini-4-neon-medium') throw new Error('bad fallback defaults');\n"
        "const runnerModelFallback = api.resolveProjectRunnerDefaults({ slug: 'y', default_runner: 'claude', default_model: 'invalid-model' }, runners);\n"
        "if (runnerModelFallback.runnerName !== 'claude' || runnerModelFallback.modelName !== 'claude-sonnet-5-5') throw new Error('bad runner model fallback');\n"
        "console.log('PROJECT_URL_JS_OK');\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "PROJECT_URL_JS_OK" in completed.stdout


