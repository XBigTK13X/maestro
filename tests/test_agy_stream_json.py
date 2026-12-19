from __future__ import annotations

import json
import os
import subprocess

from maestro.config import MaestroConfig
from maestro.diagnostics import diagnose_run_outcome
from maestro.input_detector import (
    detect_live_prompt,
    detect_post_exit_needs_input,
    extract_final_assistant_message,
    extract_session_id,
)


def _sample_agy_stream(response_text: str, status: str = "SUCCESS") -> str:
    events = [
        {
            "event": "init",
            "conversation_id": "conv-agy-1234",
            "init": {
                "model": "gemini-4-neon-medium",
                "cwd": "/tmp/demo",
                "permission_mode": "request-review",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-agy-1234",
                "step_index": 0,
                "state": "DONE",
                "step_type": "user_input",
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-agy-1234",
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "duration_seconds": 2.4,
                "usage": {"thinking_tokens": 52, "total_tokens": 1200},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-agy-1234",
                "step_index": 2,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "read_file",
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": "/tmp/demo/pyproject.toml"},
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-agy-1234",
                "step_index": 2,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "read_file",
                "duration_seconds": 0.1,
                "tool_info": {
                    "name": "read_file",
                    "parameters": {"Path": "/tmp/demo/pyproject.toml"},
                    "output": "27 lines, 503 bytes",
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-agy-1234",
                "step_index": 3,
                "state": "ACTIVE",
                "step_type": "agent_response",
                "text_delta": response_text[:10],
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-agy-1234",
                "step_index": 3,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": response_text[10:],
                "duration_seconds": 3.5,
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-agy-1234",
                "status": status,
                "response": response_text,
                "duration_seconds": 6.0,
                "num_turns": 1,
                "usage": {"total_tokens": 2500},
            },
        },
    ]
    return "\n".join(json.dumps(item) for item in events) + "\n"


def test_default_agy_runner_enables_stream_json():
    config = MaestroConfig()
    assert config.runners["agy"].default_flags == ["--output-format", "stream-json"]


def test_input_detector_handles_agy_stream_json_events():
    completed_stream = _sample_agy_stream("Updated the router and verified tests pass.")
    assert extract_session_id(completed_stream, runner_name="agy") == "conv-agy-1234"
    assert (
        extract_final_assistant_message(completed_stream, runner_name="agy")
        == "Updated the router and verified tests pass."
    )
    completed = detect_post_exit_needs_input(completed_stream, runner_name="agy")
    assert completed.needs_input is False
    assert completed.session_id == "conv-agy-1234"

    question_stream = _sample_agy_stream("Found two entrypoints. Which one should I update?")
    detected = detect_post_exit_needs_input(question_stream, runner_name="agy")
    assert detected.needs_input is True
    assert detected.pending_prompt == "Found two entrypoints. Which one should I update?"
    assert detected.session_id == "conv-agy-1234"

    delta_only_stream = "\n".join(
        [
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-partial",
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "Should I proceed ",
                    },
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-partial",
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "with option A?",
                    },
                }
            ),
        ]
    )
    assert extract_session_id(delta_only_stream, runner_name="agy") == "conv-partial"
    assert (
        extract_final_assistant_message(delta_only_stream, runner_name="agy")
        == "Should I proceed with option A?"
    )


def test_detect_live_prompt_ignores_structured_json_lines():
    tool_json = json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": "echo 'Apply changes? [y/N]'"},
                },
            },
        }
    )
    assert detect_live_prompt(tool_json + "\n") is None


def test_diagnostics_handles_agy_stream_json_success_and_error():
    ok_stream = _sample_agy_stream("Applied the fix to runner.py.")
    ok_diag = diagnose_run_outcome(
        runner_name="agy",
        model="gemini-4-neon-medium",
        status="completed",
        exit_code=0,
        output_text=ok_stream,
        changed_files=["src/maestro/runner.py"],
    )
    assert ok_diag.failure_reason is None
    assert ok_diag.action_summary == "Applied the fix to runner.py."

    err_stream = json.dumps(
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-err",
                "status": "ERROR",
                "error": "Quota exceeded for model",
            },
        }
    )
    err_diag = diagnose_run_outcome(
        runner_name="agy",
        model="gemini-4-neon-medium",
        status="failed",
        exit_code=1,
        output_text=err_stream,
        changed_files=[],
    )
    assert err_diag.failure_reason is not None
    assert "Quota" in err_diag.failure_reason


def test_interactive_js_renders_agy_stream_json_live():
    static_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "src", "maestro", "static")
    )
    with open(os.path.join(static_dir, "render.js"), "r", encoding="utf-8") as handle:
        render_source = handle.read()
    with open(os.path.join(static_dir, "interactive.js"), "r", encoding="utf-8") as handle:
        interactive_source = handle.read()

    raw_stream = _sample_agy_stream("Hello world from agy!\n") + '{"event":"step_update","partial'

    node_script = (
        "const renderSource = " + json.dumps(render_source) + ";\n"
        "const interactiveSource = " + json.dumps(interactive_source) + ";\n"
        "const rawStream = " + json.dumps(raw_stream) + ";\n"
        "const strippedInteractive = interactiveSource.replace(/^import .*$/gm, '');\n"
        "const combined = renderSource.replace(/^export /gm, '') + '\\n' + strippedInteractive.replace(/^export /gm, '');\n"
        "const fakeDocument = {\n"
        "  createDocumentFragment() { return { children: [], appendChild(node) { this.children.push(node) } } },\n"
        "  createElement(tag) { return { tag, className: '', textContent: '' } },\n"
        "};\n"
        "const loader = new Function('document', combined + '\\nreturn { formatStreamJsonLine, renderLogViewer };');\n"
        "const api = loader(fakeDocument);\n"
        "const container = { innerHTML: '', textContent: '', children: [], appendChild(frag) { this.children.push(...frag.children) } };\n"
        "api.renderLogViewer(container, rawStream);\n"
        "const rendered = container.children.map((node) => ({ className: node.className, text: node.textContent }));\n"
        "if (!rendered.some((entry) => entry.text.includes('[agy init] model=gemini-4-neon-medium'))) throw new Error('missing init line');\n"
        "if (!rendered.some((entry) => entry.text.includes('[tool] read_file: /tmp/demo/pyproject.toml'))) throw new Error('missing tool line');\n"
        "if (!rendered.some((entry) => entry.text.includes('-> 27 lines, 503 bytes (0.1s)'))) throw new Error('missing tool output line');\n"
        "if (!rendered.some((entry) => entry.text === 'Hello world from agy!\\n')) throw new Error('delta chunks were not coalesced: ' + JSON.stringify(rendered));\n"
        "if (!rendered.some((entry) => entry.text.includes('[done] success | 6.0s | 1 turn'))) throw new Error('missing done line');\n"
        "if (rendered.some((entry) => entry.text.includes('partial'))) throw new Error('partial trailing json should be hidden while streaming');\n"
        "console.log('AGY_STREAM_JS_OK');\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "AGY_STREAM_JS_OK" in completed.stdout


def test_extract_final_output_block_across_runners():
    static_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "src", "maestro", "static")
    )
    with open(os.path.join(static_dir, "render.js"), "r", encoding="utf-8") as handle:
        render_source = handle.read()
    with open(os.path.join(static_dir, "interactive.js"), "r", encoding="utf-8") as handle:
        interactive_source = handle.read()

    agy_stream = _sample_agy_stream("Updated header layout.\nAll 115 tests passed.")
    claude_stream = "\n".join(
        [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "Checking files first."},
                            {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}},
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [{"type": "tool_result", "content": "10 passed"}]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "Completed the refactor.\n- Simplified routes\n- Verified tests"},
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "result": "Completed the refactor.\n- Simplified routes\n- Verified tests",
                }
            ),
            "[maestro] usage after: claude: Window 20%",
        ]
    )
    opencode_stream = "\n".join(
        [
            json.dumps({"type": "text", "part": {"text": "Running checks..."}}),
            json.dumps({"type": "tool_use", "part": {"tool": "bash", "state": {"input": {"command": "pytest"}}}}),
            json.dumps({"type": "text", "part": {"text": "Finished opencode task."}}),
            json.dumps({"type": "step_finish", "part": {"reason": "stop"}}),
        ]
    )
    codex_plain = "\n".join(
        [
            "[maestro] usage before: codex: Window 5%",
            "thinking",
            "Let me run tests.",
            "exec",
            "/bin/bash -lc 'pytest -q'",
            "5 passed",
            "codex",
            "Finished updating the layout.",
            "Verified with pytest.",
            "tokens used",
            "3,210",
            "[maestro] usage after: codex: Window 6%",
        ]
    )

    node_script = (
        "const renderSource = " + json.dumps(render_source) + ";\n"
        "const interactiveSource = " + json.dumps(interactive_source) + ";\n"
        "const agyStream = " + json.dumps(agy_stream) + ";\n"
        "const claudeStream = " + json.dumps(claude_stream) + ";\n"
        "const opencodeStream = " + json.dumps(opencode_stream) + ";\n"
        "const codexPlain = " + json.dumps(codex_plain) + ";\n"
        "const strippedInteractive = interactiveSource.replace(/^import .*$/gm, '');\n"
        "const combined = renderSource.replace(/^export /gm, '') + '\\n' + strippedInteractive.replace(/^export /gm, '');\n"
        "const loader = new Function(combined + '\\nreturn { extractFinalOutputBlock };');\n"
        "const api = loader();\n"
        "const agyOut = api.extractFinalOutputBlock(agyStream);\n"
        "if (agyOut !== 'Updated header layout.\\nAll 115 tests passed.') throw new Error('bad agy out: ' + agyOut);\n"
        "const claudeOut = api.extractFinalOutputBlock(claudeStream);\n"
        "if (claudeOut !== 'Completed the refactor.\\n- Simplified routes\\n- Verified tests') throw new Error('bad claude out: ' + claudeOut);\n"
        "const opencodeOut = api.extractFinalOutputBlock(opencodeStream);\n"
        "if (opencodeOut !== 'Finished opencode task.') throw new Error('bad opencode out: ' + opencodeOut);\n"
        "const codexOut = api.extractFinalOutputBlock(codexPlain);\n"
        "if (codexOut !== 'Finished updating the layout.\\nVerified with pytest.') throw new Error('bad codex out: ' + codexOut);\n"
        "console.log('FINAL_OUTPUT_EXTRACT_OK');\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "FINAL_OUTPUT_EXTRACT_OK" in completed.stdout


def test_interactive_js_preserves_full_agy_tool_output_without_truncation():
    static_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "src", "maestro", "static")
    )
    with open(os.path.join(static_dir, "render.js"), "r", encoding="utf-8") as handle:
        render_source = handle.read()
    with open(os.path.join(static_dir, "interactive.js"), "r", encoding="utf-8") as handle:
        interactive_source = handle.read()

    long_command = "python3 -c '" + ("x = 1; " * 40) + "print(\"FINAL_CMD_MARKER\")'"
    long_output = "\n".join(
        [
            "Command exited with code 0.",
            "Line one " + ("alpha " * 30),
            "Line two " + ("beta " * 30),
            "FINAL_OUTPUT_MARKER",
        ]
    )
    long_error = "Failure detail: " + ("stack frame " * 35) + "FINAL_ERROR_MARKER"
    events = [
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": long_command},
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "duration_seconds": 1.2,
                "tool_info": {
                    "name": "run_command",
                    "parameters": {"CommandLine": long_command},
                    "output": long_output,
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "ERROR",
                "step_type": "tool",
                "tool_name": "run_command",
                "error": long_error,
                "tool_info": {"name": "run_command"},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "update_steps",
                "tool_info": {
                    "name": "update_steps",
                    "parameters": {
                        "steps": [
                            {"title": "Inspect logs", "status": "done"},
                            {"title": "Remove truncation", "status": "in_progress"},
                        ]
                    },
                },
            },
        },
    ]
    raw_stream = "\n".join(json.dumps(item) for item in events) + "\n"

    node_script = (
        "const renderSource = " + json.dumps(render_source) + ";\n"
        "const interactiveSource = " + json.dumps(interactive_source) + ";\n"
        "const rawStream = " + json.dumps(raw_stream) + ";\n"
        "const strippedInteractive = interactiveSource.replace(/^import .*$/gm, '');\n"
        "const combined = renderSource.replace(/^export /gm, '') + '\\n' + strippedInteractive.replace(/^export /gm, '');\n"
        "const fakeDocument = {\n"
        "  createDocumentFragment() { return { children: [], appendChild(node) { this.children.push(node) } } },\n"
        "  createElement(tag) { return { tag, className: '', textContent: '' } },\n"
        "};\n"
        "const loader = new Function('document', combined + '\\nreturn { renderLogViewer };');\n"
        "const api = loader(fakeDocument);\n"
        "const container = { innerHTML: '', textContent: '', children: [], appendChild(frag) { this.children.push(...frag.children) } };\n"
        "api.renderLogViewer(container, rawStream);\n"
        "const combinedText = container.children.map((node) => node.textContent).join('');\n"
        "if (!combinedText.includes('FINAL_CMD_MARKER')) throw new Error('command input was truncated');\n"
        "if (!combinedText.includes('FINAL_OUTPUT_MARKER')) throw new Error('tool output was truncated');\n"
        "if (!combinedText.includes('FINAL_ERROR_MARKER')) throw new Error('tool error was truncated');\n"
        "if (combinedText.includes('...')) throw new Error('unexpected ellipsis truncation: ' + combinedText);\n"
        "if (!combinedText.includes('[done] Inspect logs | [in_progress] Remove truncation')) throw new Error('bad update_steps format: ' + combinedText);\n"
        "if (combinedText.includes('[object Object]')) throw new Error('object Object leaked into log');\n"
        "console.log('FULL_LOG_NO_TRUNCATE_OK');\n"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "FULL_LOG_NO_TRUNCATE_OK" in completed.stdout
