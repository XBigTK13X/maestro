from __future__ import annotations

import json
import os
import subprocess

from maestro.diagnostics import diagnose_run_outcome
from maestro.runner_support import build_continuation_prompt


def _sample_pi_stream(response_text: str) -> str:
    events = [
        {
            "type": "session",
            "version": 3,
            "id": "pi-session-42",
            "cwd": "/tmp/demo",
        },
        {
            "type": "tool_execution_start",
            "toolName": "read",
            "args": {"path": "src/app.py"},
        },
        {
            "type": "tool_execution_end",
            "toolName": "read",
            "isError": False,
            "result": {"content": [{"type": "text", "text": "print('ok')\n"}]},
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "text_delta",
                "delta": response_text[:10],
            },
        },
        {
            "type": "message_update",
            "assistantMessageEvent": {
                "type": "text_delta",
                "delta": response_text[10:],
            },
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": response_text}],
                "stopReason": "stop",
                "usage": {
                    "input": 400,
                    "output": 120,
                    "totalTokens": 520,
                    "cost": {"total": 0.0042},
                },
            },
        },
    ]
    return "\n".join(json.dumps(item) for item in events) + "\n"


def test_pi_continuation_prompt_returns_reply_directly():
    reply = build_continuation_prompt(
        "pi",
        "Use option B",
        prior_prompt="Update config",
        pending_prompt="Which option?",
        session_id="pi-session-42",
    )
    assert reply == "Use option B"


def test_diagnostics_handles_pi_message_end_error():
    error_stream = "\n".join(
        [
            json.dumps({"type": "session", "version": 3, "id": "pi-err-1"}),
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [],
                        "stopReason": "error",
                        "errorMessage": "Invalid API key for provider anthropic",
                    },
                }
            ),
        ]
    )
    diag = diagnose_run_outcome(
        runner_name="pi",
        model="anthropic/claude-sonnet-4-5",
        status="failed",
        exit_code=1,
        output_text=error_stream,
        changed_files=[],
    )
    assert diag.failure_reason is not None
    assert "Authentication error from pi" in diag.failure_reason


def test_interactive_js_renders_and_extracts_pi_stream_json():
    static_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "src", "maestro", "static")
    )
    with open(os.path.join(static_dir, "render.js"), "r", encoding="utf-8") as handle:
        render_source = handle.read()
    with open(os.path.join(static_dir, "interactive.js"), "r", encoding="utf-8") as handle:
        interactive_source = handle.read()

    raw_stream = _sample_pi_stream("Updated src/app.py and verified tests pass.")
    node_script = (
        f"const renderSource = {json.dumps(render_source)}\n"
        f"const interactiveSource = {json.dumps(interactive_source)}\n"
        f"const rawStream = {json.dumps(raw_stream)}\n"
        "const strippedInteractive = interactiveSource.replace(/^import .*$/gm, '')\n"
        "const combined = renderSource.replace(/^export /gm, '') + '\\n' + strippedInteractive.replace(/^export /gm, '')\n"
        "const fakeDocument = {\n"
        "  createDocumentFragment() { return { children: [], appendChild(node) { this.children.push(node) } } },\n"
        "  createElement(tag) { return { tag, className: '', textContent: '' } },\n"
        "}\n"
        "const loader = new Function('document', combined + '\\nreturn { renderLogViewer, extractFinalOutputBlock }')\n"
        "const api = loader(fakeDocument)\n"
        "const container = { innerHTML: '', textContent: '', children: [], appendChild(frag) { this.children.push(...frag.children) } }\n"
        "api.renderLogViewer(container, rawStream)\n"
        "const rendered = container.children.map((node) => ({ className: node.className, text: node.textContent }))\n"
        "if (!rendered.some((entry) => entry.text.includes('[pi session] session=pi-session-42'))) throw new Error('missing session line')\n"
        "if (!rendered.some((entry) => entry.text.includes('[tool] read: src/app.py'))) throw new Error('missing tool line')\n"
        "if (!rendered.some((entry) => entry.text === 'Updated src/app.py and verified tests pass.\\n')) throw new Error('delta chunks not coalesced: ' + JSON.stringify(rendered))\n"
        "if (!rendered.some((entry) => entry.text.includes('[done] stop | $0.0042 | 520 tokens'))) throw new Error('missing done line: ' + JSON.stringify(rendered))\n"
        "const finalBlock = api.extractFinalOutputBlock(rawStream)\n"
        "if (finalBlock !== 'Updated src/app.py and verified tests pass.') throw new Error('unexpected final block: ' + finalBlock)\n"
        "console.log('PI_STREAM_JS_OK')\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "PI_STREAM_JS_OK" in completed.stdout
