from __future__ import annotations

import json

from maestro.input_detector import (
    detect_live_prompt,
    detect_post_exit_needs_input,
    extract_final_assistant_message,
    extract_session_id,
)


def test_detect_live_prompt_matches_interactive_patterns():
    yes_no_match = detect_live_prompt("Modifying 3 files.\nApply changes? [y/N]: ")
    assert yes_no_match is not None
    assert yes_no_match.pending_prompt == "Apply changes? [y/N]:"
    assert yes_no_match.suggested_actions == ("accept", "reject", "enter")

    upper_yes_match = detect_live_prompt("Overwrite config.toml? [Y/n]")
    assert upper_yes_match is not None
    assert upper_yes_match.suggested_actions == ("accept", "reject", "enter")

    paren_match = detect_live_prompt("Delete old artifacts (yes/no)? ")
    assert paren_match is not None
    assert paren_match.suggested_actions == ("accept", "reject", "enter")

    enter_match = detect_live_prompt("Press Enter to continue...")
    assert enter_match is not None
    assert enter_match.suggested_actions == ("enter",)

    allow_match = detect_live_prompt("Allow bash command `pytest` once")
    assert allow_match is not None
    assert allow_match.suggested_actions == ("accept", "reject", "enter")

    approve_match = detect_live_prompt("Approve edit to src/app.py")
    assert approve_match is not None
    assert approve_match.suggested_actions == ("accept", "reject", "enter")

    select_match = detect_live_prompt("Select target environment:")
    assert select_match is not None
    assert select_match.suggested_actions == ("enter",)


def test_detect_live_prompt_trailing_question_and_colon():
    question_no_nl = detect_live_prompt("Which port should the server bind to? ")
    assert question_no_nl is not None
    assert question_no_nl.reason == "trailing_question"

    question_with_nl = detect_live_prompt("Which port should the server bind to?\n")
    assert question_with_nl is not None
    assert question_with_nl.reason == "trailing_question"

    colon_no_nl = detect_live_prompt("Enter deployment token: ")
    assert colon_no_nl is not None
    assert colon_no_nl.reason == "trailing_colon"

    colon_with_nl = detect_live_prompt("Build summary:\n")
    assert colon_with_nl is None


def test_detect_live_prompt_ignores_build_and_log_output():
    non_prompts = [
        "Compiling maestro v0.1.0 (/home/dev/maestro)\n",
        "   Compiling serde_json v1.0.120\n",
        "Building wheel for pydantic (pyproject.toml)...",
        "[12/40] Building CXX object src/core.cpp.o",
        "Downloading packages: 45%",
        "warning: unused variable `count`\n",
        "Compiling:",
        "Step 1/5:",
        "All tests passed. Let me know if you have any questions?",
        "",
        "   \n\n",
    ]
    for sample in non_prompts:
        assert detect_live_prompt(sample) is None, f"Unexpected match for: {sample!r}"


def test_extract_session_id_from_claude_codex_and_plain_text():
    claude_stream = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "sess-init-001"}),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "session_id": "sess-final-002",
                    "result": "All done.",
                }
            ),
        ]
    )
    assert extract_session_id(claude_stream, runner_name="claude") == "sess-final-002"

    codex_jsonl = json.dumps({"type": "thread.started", "thread_id": "thread-abc-123"})
    assert extract_session_id(codex_jsonl, runner_name="codex") == "thread-abc-123"

    codex_text = "OpenAI Codex v0.1\nsession id: 0195a2b3-4c5d-7e8f-9a0b-1c2d3e4f5a6b\nDone.\n"
    assert extract_session_id(codex_text, runner_name="codex") == "0195a2b3-4c5d-7e8f-9a0b-1c2d3e4f5a6b"

    agy_text = "conversation_id=conv_987654\nCompleted edits.\n"
    assert extract_session_id(agy_text, runner_name="agy") == "conv_987654"

    opencode_jsonl = "\n".join(
        [
            json.dumps(
                {
                    "type": "step_start",
                    "sessionID": "ses_opencode_123",
                    "part": {"type": "step-start", "sessionID": "ses_opencode_123"},
                }
            ),
            json.dumps(
                {
                    "type": "text",
                    "sessionID": "ses_opencode_123",
                    "part": {"type": "text", "text": "Should I overwrite the existing migration?"},
                }
            ),
        ]
    )
    assert extract_session_id(opencode_jsonl, runner_name="opencode") == "ses_opencode_123"
    opencode_detected = detect_post_exit_needs_input(opencode_jsonl, runner_name="opencode")
    assert opencode_detected.needs_input is True
    assert opencode_detected.session_id == "ses_opencode_123"
    assert opencode_detected.pending_prompt == "Should I overwrite the existing migration?"

    pi_jsonl = "\n".join(
        [
            json.dumps(
                {
                    "type": "session",
                    "version": 3,
                    "id": "pi-sess-789",
                    "cwd": "/tmp/demo",
                }
            ),
            json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Should I run the database migration now?"}
                        ],
                    },
                }
            ),
        ]
    )
    assert extract_session_id(pi_jsonl, runner_name="pi") == "pi-sess-789"
    pi_detected = detect_post_exit_needs_input(pi_jsonl, runner_name="pi")
    assert pi_detected.needs_input is True
    assert pi_detected.session_id == "pi-sess-789"
    assert pi_detected.pending_prompt == "Should I run the database migration now?"

    assert extract_session_id("Just regular output without identifiers.\n") is None


def test_post_exit_detection_claude_stream_json_question_and_completion():
    question_stream = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-42"}),
            json.dumps(
                {
                    "type": "assistant",
                    "session_id": "claude-sess-42",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "text",
                                "text": "I found two config formats. Which one should I keep?",
                            }
                        ],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "session_id": "claude-sess-42",
                    "result": "I found two config formats. Which one should I keep?",
                }
            ),
        ]
    )
    detected = detect_post_exit_needs_input(question_stream, runner_name="claude")
    assert detected.needs_input is True
    assert detected.session_id == "claude-sess-42"
    assert detected.pending_prompt == "I found two config formats. Which one should I keep?"

    completed_stream = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-99"}),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "session_id": "claude-sess-99",
                    "result": "Implemented the new endpoint and verified all 18 tests pass.",
                }
            ),
        ]
    )
    completed = detect_post_exit_needs_input(completed_stream, runner_name="claude")
    assert completed.needs_input is False
    assert completed.session_id == "claude-sess-99"
    assert completed.pending_prompt is None


def test_post_exit_detection_codex_footer_clarification_and_signoffs():
    codex_question = (
        "session id: codex-sess-77\n"
        "I inspected the migration scripts.\n"
        "Should I drop the legacy table or keep it for rollback?\n"
        "tokens used\n"
        "1,420\n"
    )
    assert (
        extract_final_assistant_message(codex_question, runner_name="codex")
        == "session id: codex-sess-77\nI inspected the migration scripts.\nShould I drop the legacy table or keep it for rollback?"
    )
    detected = detect_post_exit_needs_input(codex_question, runner_name="codex")
    assert detected.needs_input is True
    assert detected.session_id == "codex-sess-77"
    assert detected.pending_prompt == "Should I drop the legacy table or keep it for rollback?"

    explicit_choice = (
        "Before I modify the deployment manifest, please confirm which option you prefer:\n"
        "1. Keep single-node SQLite\n"
        "2. Switch to Postgres\n"
    )
    choice_detected = detect_post_exit_needs_input(explicit_choice, runner_name="agy")
    assert choice_detected.needs_input is True
    assert choice_detected.reason == "clarification_request"

    polite_signoff = "All checks are green. Let me know if you have any other questions!"
    assert detect_post_exit_needs_input(polite_signoff, runner_name="agy").needs_input is False

    ending_code_block = "Updated helper:\n```python\nvalue = flag ? 1 : 2\n```\n"
    assert detect_post_exit_needs_input(ending_code_block, runner_name="agy").needs_input is False


def test_post_exit_detection_flags_claude_permission_denials():
    denied_stream = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-denied"}),
            json.dumps(
                {
                    "type": "system",
                    "subtype": "permission_denied",
                    "tool_name": "Bash",
                    "session_id": "claude-sess-denied",
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "session_id": "claude-sess-denied",
                    "result": "I could not edit files without permission.",
                    "permission_denials": [
                        {"tool_name": "Edit"},
                        {"tool_name": "Write"},
                    ],
                }
            ),
        ]
    )
    detected = detect_post_exit_needs_input(denied_stream, runner_name="claude")
    assert detected.needs_input is True
    assert detected.reason == "permission_denied"
    assert detected.session_id == "claude-sess-denied"
    assert detected.pending_prompt == "Permission denied for: Bash, Edit, Write"

    refused_result = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "result": "Stopped because tools were blocked.",
            "tool_calls": {
                "refused": {"read_only": 0, "sent": 0, "may_change": 11},
                "not_refused": {"read_only": 22, "sent": 0, "may_change": 1},
            },
        }
    )
    refused_detected = detect_post_exit_needs_input(refused_result, runner_name="claude")
    assert refused_detected.needs_input is True
    assert refused_detected.reason == "permission_denied"
    assert "11 refused tool call(s)" in (refused_detected.pending_prompt or "")


def _claude_result_stream(result_text: str, subtype: str = "success") -> str:
    return "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init", "session_id": "claude-sess-7"}),
            json.dumps(
                {
                    "type": "result",
                    "subtype": subtype,
                    "session_id": "claude-sess-7",
                    "result": result_text,
                }
            ),
        ]
    )


def test_post_exit_claude_ignores_trailing_list_of_open_questions():
    report = (
        "I wrote the spec and checked off the task.\n\n"
        "**Checks:** validation passed.\n\n"
        "**Open questions for your walkthrough** (none blocks the next task)\n"
        "1. Do the two lines really play over each other?\n"
        "2. Is the character really absent until the greeting starts?\n"
        "3. Does the talking animation loop when a line runs longer than it does?"
    )
    detected = detect_post_exit_needs_input(_claude_result_stream(report), runner_name="claude")
    assert detected.needs_input is False
    assert detected.session_id == "claude-sess-7"

    bulleted = "Done.\n\nThings to verify:\n- Does the cache expire?\n- Is the log rotated?"
    assert detect_post_exit_needs_input(_claude_result_stream(bulleted), runner_name="claude").needs_input is False


def test_post_exit_claude_ignores_question_under_heading_or_long_paragraph():
    under_heading = "Finished the migration.\n\n## Open question\n\nShould the legacy table be archived later?"
    assert detect_post_exit_needs_input(_claude_result_stream(under_heading), runner_name="claude").needs_input is False

    multi_line = "All tests pass.\nOne thing I noticed is odd.\nIs that intended?"
    assert detect_post_exit_needs_input(_claude_result_stream(multi_line), runner_name="claude").needs_input is False

    long_question = "Wrapped up. " + ("x " * 200) + "ok?"
    assert detect_post_exit_needs_input(_claude_result_stream(long_question), runner_name="claude").needs_input is False


def test_post_exit_claude_flags_standalone_question():
    report = "I found two config formats and compared them.\n\nWhich one should I keep, YAML or TOML?"
    detected = detect_post_exit_needs_input(_claude_result_stream(report), runner_name="claude")
    assert detected.needs_input is True
    assert detected.reason == "direct_question"
    assert detected.pending_prompt == "Which one should I keep, YAML or TOML?"


def test_post_exit_list_questions_still_flagged_for_other_runners():
    report = "Done.\n\nOpen questions:\n1. Does the cache expire?"
    assert detect_post_exit_needs_input(report, runner_name="codex").needs_input is True
