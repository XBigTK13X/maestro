from datetime import datetime
import io
import json
import os
import pty
import sqlite3
import subprocess
import threading
import time

import pytest

from maestro.terminal_screen import TerminalScreen
from maestro.usage import (
    Limit,
    collect_usage,
    fetch_agy_summary,
    panel_complete,
    parse_agy,
    parse_agy_json,
    parse_agy_panel,
    parse_panel,
    plain_text,
    read_panel,
    reset_time,
    resolve_claude_cwd,
)
from maestro.usage_balances import (
    ApiBalance,
    BalanceEntry,
    collect_aimlapi_balance,
    collect_deepseek_balance,
    fetch_aimlapi_balance,
    fetch_deepseek_balance,
    format_balance,
    load_aimlapi_key,
    load_deepseek_key,
)
from maestro.usage_delta import balance_provider_for_run


def test_plain_text_strips_ansi_sequences():
    raw = b"\x1b]0;Title\x07\x1b[32mHello\x1b[0m\x1b[2CWorld"
    assert plain_text(raw) == "Hello World"


def test_reset_time_parses_durations_dates_and_weekdays():
    now = datetime(2026, 12, 14, 10, 0, 0)
    assert reset_time("Resets in 2h 30m", now) == "Dec 14 12:30"
    assert reset_time("Refreshes Dec 20 14:15", now) == "Dec 20 14:15"
    assert reset_time("Resets at 2pm", now) == "Dec 14 14:00"
    assert reset_time("Resets tomorrow 8:30am", now) == "Dec 15 08:30"
    assert reset_time("Resets Wed 09:00", now) == "Dec 16 09:00"
    assert reset_time("No reset info here", now) == "-"


def test_parse_agy_text_output():
    now = datetime(2026, 12, 14, 10, 0, 0)
    sample = "\n".join(
        [
            "GEMINI MODELS",
            "5-hour limit",
            "85% remaining",
            "Resets in 3h",
            "Weekly limit: 60% remaining (resets Dec 20 00:00)",
            "CLAUDE AND GPT MODELS",
            "5-hour limit: 100% remaining",
            "Weekly limit: 20% remaining (resets in 2d)",
        ]
    )
    groups = parse_agy(sample, now=now)
    assert "agy (Gemini)" in groups
    assert "agy (Claude and GPT)" in groups
    assert groups["agy (Gemini)"]["Window"] == Limit(used=15.0, reset="Dec 14 13:00")
    assert groups["agy (Gemini)"]["Weekly"] == Limit(used=40.0, reset="Dec 20 00:00")
    assert groups["agy (Claude and GPT)"]["Window"] == Limit(used=0.0, reset="-")
    assert groups["agy (Claude and GPT)"]["Weekly"] == Limit(used=80.0, reset="Dec 16 10:00")
    assert panel_complete("agy", groups) is True


def test_parse_agy_panel_compact_tui():
    now = datetime(2026, 12, 14, 10, 0, 0)
    sample = (
        "Gemini Models "
        "5-hour limit remaining 90% refreshes in 1h "
        "Weekly limit remaining 50% refreshes in 6d 12h "
        "Claude and GPT Models "
        "5-hour limit remaining 100% "
        "Weekly limit remaining 75% refreshes in 4d "
        "Within each group limits are shared"
    )
    groups = parse_agy_panel(sample, now=now)
    assert groups["agy (Gemini)"]["Window"] == Limit(used=10.0, reset="Dec 14 11:00")
    assert groups["agy (Gemini)"]["Weekly"] == Limit(used=50.0, reset="Dec 20 22:00")
    assert groups["agy (Claude and GPT)"]["Window"] == Limit(used=0.0, reset="-")
    assert groups["agy (Claude and GPT)"]["Weekly"] == Limit(used=25.0, reset="Dec 18 10:00")


def test_parse_panel_claude_and_codex():
    now = datetime(2026, 12, 14, 10, 0, 0)
    claude_text = (
        "Current session  25% used  Resets in 2h\n"
        "Current week (all models)  40% used  Resets Dec 20 00:00\n"
        "Current week (Sonnet only)  90% used  Resets Dec 20 00:00\n"
        "Extra usage  10% used\n"
    )
    claude_parsed = parse_panel("claude", claude_text, now=now)
    assert claude_parsed["Window"] == Limit(used=25.0, reset="Dec 14 12:00")
    assert claude_parsed["Weekly"] == Limit(used=40.0, reset="Dec 20 00:00")

    codex_text = (
        "5h limit: 70% remaining (resets in 1h 30m)\n"
        "Weekly limit: 85% remaining (resets Dec 19 18:00)\n"
        "Context window: 12% used\n"
        "Credits: 50% remaining\n"
    )
    codex_parsed = parse_panel("codex", codex_text, now=now)
    assert codex_parsed["Window"] == Limit(used=30.0, reset="Dec 14 11:30")
    assert codex_parsed["Weekly"] == Limit(used=15.0, reset="Dec 19 18:00")


def test_fetch_agy_summary_fills_missing_reset_from_json(monkeypatch):
    text_output = (
        b"GEMINI MODELS\n"
        b"5-hour limit: 75% remaining\n"
        b"Weekly limit: 50% remaining (resets Dec 20 00:00)\n"
    )
    json_payload = json.dumps(
        {
            "buckets": [
                {
                    "remaining_percentage": 75,
                    "reset_time": "2026-12-14T15:30:00+00:00",
                }
            ]
        }
    ).encode("utf-8")

    calls: list[list[str]] = []

    def fake_run(cmd, cwd, capture_output, timeout, check):
        calls.append(cmd)
        if "--json" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=json_payload, stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=text_output, stderr=b"")

    monkeypatch.setattr("maestro.usage.subprocess.run", fake_run)

    groups = fetch_agy_summary(binary="/opt/bin/agy")
    assert calls[0] == ["/opt/bin/agy", "usage"]
    assert calls[1] == ["/opt/bin/agy", "usage", "--json"]
    assert groups["agy (Gemini)"]["Window"] is not None
    assert groups["agy (Gemini)"]["Window"].used == 25.0
    assert groups["agy (Gemini)"]["Window"].reset != "-"


def test_collect_usage_aggregates_and_handles_errors(monkeypatch):
    seen_calls: list[tuple[str, str | None]] = []

    def fake_fetch_usage(tool, binary=None, cwd=None):
        seen_calls.append((tool, binary))
        if tool == "agy":
            return {
                "agy (Gemini)": {
                    "Window": Limit(used=20.0, reset="Dec 14 13:00"),
                    "Weekly": Limit(used=85.0, reset="Dec 20 00:00"),
                }
            }
        if tool == "claude":
            raise FileNotFoundError("claude binary missing")
        return {
            "codex": {
                "Window": Limit(used=10.0, reset="Dec 14 14:00"),
                "Weekly": Limit(used=30.0, reset="Dec 19 18:00"),
            }
        }

    monkeypatch.setattr("maestro.usage.fetch_usage", fake_fetch_usage)

    report = collect_usage(
        tools=["agy", "claude", "codex"],
        binaries={"agy": "/custom/agy", "claude": "claude", "codex": "codex"},
    )

    assert len(report.services) == 3
    by_name = {service.name: service for service in report.services}

    assert by_name["agy (Gemini)"].available is True
    assert by_name["agy (Gemini)"].limits["Window"].remaining == 80.0
    assert by_name["agy (Gemini)"].limits["Window"].warning is False
    assert by_name["agy (Gemini)"].limits["Weekly"].warning is True

    assert by_name["claude"].available is False
    assert by_name["claude"].error == "claude binary missing"

    assert by_name["codex"].available is True
    assert by_name["codex"].limits["Weekly"].used == 30.0
    assert ("agy", "/custom/agy") in seen_calls


def test_parse_agy_json_splits_gemini_and_claude_groups():
    payload = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 0.88,
                                "reset_time": "2026-12-21T01:47:52Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.57,
                                "reset_time": "2026-12-14T18:49:06Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 1,
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.75,
                            },
                        ],
                    },
                ]
            },
        },
    }
    groups = parse_agy_json(payload)
    assert list(groups.keys()) == ["agy (Gemini)", "agy (Claude and GPT)"]
    assert round(groups["agy (Gemini)"]["Window"].used, 2) == 43.0
    assert round(groups["agy (Gemini)"]["Weekly"].used, 2) == 12.0
    assert groups["agy (Gemini)"]["Window"].reset != "-"
    assert round(groups["agy (Claude and GPT)"]["Window"].used, 2) == 25.0
    assert round(groups["agy (Claude and GPT)"]["Weekly"].used, 2) == 0.0
    assert groups["agy (Claude and GPT)"]["Weekly"].reset == "-"


def test_parse_agy_table_output_parses_iso_reset_and_normalizes_names():
    sample = "\n".join(
        [
            "Quota:",
            "Gemini Models          Weekly Limit Remaining     88%   2026-12-20 19:47 CST",
            "Gemini Models          Five Hour Limit Remaining  57%   2026-12-14 12:49 CST",
            "Claude and GPT models  Weekly Limit Remaining     100%",
            "Claude and GPT models  Five Hour Limit Remaining  100%",
        ]
    )
    groups = parse_agy(sample)
    assert list(groups.keys()) == ["agy (Gemini)", "agy (Claude and GPT)"]
    assert groups["agy (Gemini)"]["Weekly"] == Limit(used=12.0, reset="Dec 20 19:47")
    assert groups["agy (Gemini)"]["Window"] == Limit(used=43.0, reset="Dec 14 12:49")
    assert groups["agy (Claude and GPT)"]["Weekly"] == Limit(used=0.0, reset="-")
    assert groups["agy (Claude and GPT)"]["Window"] == Limit(used=0.0, reset="-")


def test_resolve_claude_cwd_prefers_trusted_directory(tmp_path):
    trusted_dir = tmp_path.joinpath("trusted_project")
    untrusted_dir = tmp_path.joinpath("untrusted_project")
    trusted_dir.mkdir()
    untrusted_dir.mkdir()
    config_file = tmp_path.joinpath("claude.json")
    config_file.write_text(
        json.dumps(
            {
                "projects": {
                    str(trusted_dir): {"hasTrustDialogAccepted": True},
                    str(untrusted_dir): {"hasTrustDialogAccepted": False},
                }
            }
        ),
        encoding="utf-8",
    )

    assert resolve_claude_cwd(str(untrusted_dir), claude_config_path=str(config_file)) == str(trusted_dir)
    assert resolve_claude_cwd(str(trusted_dir), claude_config_path=str(config_file)) == str(trusted_dir)


def test_load_deepseek_key_prefers_opencode_db_then_auth_then_env(tmp_path):
    db_file = os.path.join(str(tmp_path), "opencode.db")
    auth_file = os.path.join(str(tmp_path), "auth.json")

    connection = sqlite3.connect(db_file)
    try:
        connection.execute(
            "CREATE TABLE credential ("
            "integration_id TEXT, active INTEGER, time_updated INTEGER, value TEXT"
            ")"
        )
        connection.execute(
            "INSERT INTO credential VALUES (?, ?, ?, ?)",
            ("deepseek", 1, 100, json.dumps({"key": "older-db-key"})),
        )
        connection.execute(
            "INSERT INTO credential VALUES (?, ?, ?, ?)",
            ("deepseek", 1, 200, json.dumps({"key": "newest-db-key"})),
        )
        connection.execute(
            "INSERT INTO credential VALUES (?, ?, ?, ?)",
            ("deepseek", 0, 300, json.dumps({"key": "inactive-db-key"})),
        )
        connection.commit()
    finally:
        connection.close()

    with open(auth_file, "w", encoding="utf-8") as handle:
        json.dump({"deepseek": {"key": "auth-json-key"}}, handle)

    assert (
        load_deepseek_key(
            db_path=db_file,
            auth_path=auth_file,
            env={"DEEPSEEK_API_KEY": "env-key"},
        )
        == "newest-db-key"
    )

    missing_db = os.path.join(str(tmp_path), "missing.db")
    assert (
        load_deepseek_key(
            db_path=missing_db,
            auth_path=auth_file,
            env={"DEEPSEEK_API_KEY": "env-key"},
        )
        == "auth-json-key"
    )

    missing_auth = os.path.join(str(tmp_path), "missing.json")
    assert (
        load_deepseek_key(
            db_path=missing_db,
            auth_path=missing_auth,
            env={"DEEPSEEK_API_KEY": "env-key"},
        )
        == "env-key"
    )

    with pytest.raises(RuntimeError, match="DeepSeek API key not found"):
        load_deepseek_key(db_path=missing_db, auth_path=missing_auth, env={})


def test_format_balance_matches_agent_script():
    assert format_balance(True, []) == "$0.00"
    assert format_balance(False, []) == "Unavailable"
    assert (
        format_balance(
            True,
            [
                BalanceEntry(
                    currency="USD",
                    total="12.50",
                    granted="2.50",
                    topped_up="10.00",
                )
            ],
        )
        == "$12.50 ($10.00 topped up, $2.50 granted)"
    )
    assert (
        format_balance(
            True,
            [
                BalanceEntry(
                    currency="CNY",
                    total="5.00",
                    granted="5.00",
                    topped_up="0.00",
                )
            ],
        )
        == "5.00 CNY (granted)"
    )
    assert (
        format_balance(
            False,
            [
                BalanceEntry(
                    currency="USD",
                    total="0.00",
                    granted="0.00",
                    topped_up="0.00",
                )
            ],
        )
        == "$0.00 (unavailable)"
    )


def test_fetch_deepseek_balance_queries_api_and_parses_response(tmp_path, monkeypatch):
    auth_file = os.path.join(str(tmp_path), "auth.json")
    with open(auth_file, "w", encoding="utf-8") as handle:
        json.dump({"deepseek": {"key": "sk-test-key"}}, handle)

    captured_request: dict[str, object] = {}

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

    def fake_urlopen(request, timeout=15):
        captured_request["url"] = request.full_url
        captured_request["auth"] = request.get_header("Authorization")
        captured_request["accept"] = request.get_header("Accept")
        captured_request["timeout"] = timeout
        payload = json.dumps(
            {
                "is_available": True,
                "balance_infos": [
                    {
                        "currency": "USD",
                        "total_balance": "9.75",
                        "granted_balance": "1.25",
                        "topped_up_balance": "8.50",
                    }
                ],
            }
        ).encode("utf-8")
        return FakeResponse(payload)

    monkeypatch.setattr("maestro.usage_balances.urllib.request.urlopen", fake_urlopen)

    balance = fetch_deepseek_balance(
        db_path=os.path.join(str(tmp_path), "missing.db"),
        auth_path=auth_file,
        env={},
    )
    assert captured_request["url"] == "https://api.deepseek.com/user/balance"
    assert captured_request["auth"] == "Bearer sk-test-key"
    assert captured_request["accept"] == "application/json"
    assert balance.name == "deepseek"
    assert balance.available is True
    assert balance.error is None
    assert balance.summary == "$9.75 ($8.50 topped up, $1.25 granted)"
    assert len(balance.infos) == 1
    assert balance.infos[0].total == "9.75"


def test_collect_deepseek_balance_returns_error_entry_when_missing(tmp_path):
    balance = collect_deepseek_balance(
        db_path=os.path.join(str(tmp_path), "missing.db"),
        auth_path=os.path.join(str(tmp_path), "missing.json"),
        env={},
    )
    assert balance.name == "deepseek"
    assert balance.available is False
    assert balance.summary == "N/A"
    assert balance.error == "DeepSeek API key not found in opencode credentials"


def test_collect_usage_includes_balances_when_requested(monkeypatch):
    def fake_fetch_usage(tool, binary=None, cwd=None):
        return {
            tool: {
                "Window": Limit(used=15.0, reset="Dec 14 13:00"),
                "Weekly": Limit(used=25.0, reset="Dec 20 00:00"),
            }
        }

    def fake_collect_deepseek():
        return ApiBalance(
            name="deepseek",
            available=True,
            summary="$10.00",
            error=None,
            infos=[
                BalanceEntry(
                    currency="USD",
                    total="10.00",
                    granted="0.00",
                    topped_up="10.00",
                )
            ],
        )

    def fake_collect_aimlapi():
        return ApiBalance(
            name="aimlapi",
            available=True,
            summary="$12.17",
            error=None,
            infos=[
                BalanceEntry(
                    currency="USD",
                    total="12.17",
                    granted="0.00",
                    topped_up="12.17",
                )
            ],
        )

    monkeypatch.setattr("maestro.usage.fetch_usage", fake_fetch_usage)
    monkeypatch.setattr("maestro.usage.collect_deepseek_balance", fake_collect_deepseek)
    monkeypatch.setattr("maestro.usage.collect_aimlapi_balance", fake_collect_aimlapi)

    report = collect_usage(tools=["opencode"], include_balances=True)
    assert len(report.services) == 1
    assert [balance.name for balance in report.balances] == ["deepseek", "aimlapi"]
    assert report.balances[0].summary == "$10.00"
    assert report.balances[1].summary == "$12.17"

    aiml_only = collect_usage(
        tools=[],
        include_balances=True,
        balance_providers=["aimlapi"],
    )
    assert [balance.name for balance in aiml_only.balances] == ["aimlapi"]


def test_load_aimlapi_key_prefers_pi_then_opencode_then_env(tmp_path):
    pi_auth = os.path.join(str(tmp_path), "pi-auth.json")
    opencode_auth = os.path.join(str(tmp_path), "opencode-auth.json")

    with open(pi_auth, "w", encoding="utf-8") as handle:
        json.dump({"aimlapi": {"type": "api_key", "key": "pi-aiml-key"}}, handle)
    with open(opencode_auth, "w", encoding="utf-8") as handle:
        json.dump({"aimlapi": {"key": "opencode-aiml-key"}}, handle)

    assert (
        load_aimlapi_key(
            pi_auth_path=pi_auth,
            opencode_auth_path=opencode_auth,
            env={"AIMLAPI_API_KEY": "env-aiml-key"},
        )
        == "pi-aiml-key"
    )

    missing_pi = os.path.join(str(tmp_path), "missing-pi.json")
    assert (
        load_aimlapi_key(
            pi_auth_path=missing_pi,
            opencode_auth_path=opencode_auth,
            env={"AIMLAPI_API_KEY": "env-aiml-key"},
        )
        == "opencode-aiml-key"
    )

    missing_opencode = os.path.join(str(tmp_path), "missing-opencode.json")
    assert (
        load_aimlapi_key(
            pi_auth_path=missing_pi,
            opencode_auth_path=missing_opencode,
            env={"AIMLAPI_API_KEY": "env-aiml-key"},
        )
        == "env-aiml-key"
    )

    with pytest.raises(RuntimeError, match="AIML API key not found"):
        load_aimlapi_key(
            pi_auth_path=missing_pi,
            opencode_auth_path=missing_opencode,
            env={},
        )


def test_fetch_and_collect_aimlapi_balance(tmp_path, monkeypatch):
    pi_auth = os.path.join(str(tmp_path), "pi-auth.json")
    with open(pi_auth, "w", encoding="utf-8") as handle:
        json.dump({"aimlapi": {"type": "api_key", "key": "aiml-test-key"}}, handle)

    captured_request: dict[str, object] = {}

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

    def fake_urlopen(request, timeout=15):
        captured_request["url"] = request.full_url
        captured_request["auth"] = request.get_header("Authorization")
        payload = json.dumps({"current_balance": 12.17, "currency": "USD"}).encode("utf-8")
        return FakeResponse(payload)

    monkeypatch.setattr("maestro.usage_balances.urllib.request.urlopen", fake_urlopen)

    balance = fetch_aimlapi_balance(
        pi_auth_path=pi_auth,
        opencode_auth_path=os.path.join(str(tmp_path), "missing.json"),
        env={},
    )
    assert captured_request["url"] == "https://api.aimlapi.com/v2/billing"
    assert captured_request["auth"] == "Bearer aiml-test-key"
    assert balance.name == "aimlapi"
    assert balance.available is True
    assert balance.summary == "$12.17"
    assert balance.infos[0].total == "12.17"

    missing = collect_aimlapi_balance(
        pi_auth_path=os.path.join(str(tmp_path), "missing-pi.json"),
        opencode_auth_path=os.path.join(str(tmp_path), "missing-oc.json"),
        env={},
    )
    assert missing.name == "aimlapi"
    assert missing.available is False
    assert missing.summary == "N/A"
    assert missing.error == "AIML API key not found in pi credentials"


def test_balance_provider_for_run():
    assert balance_provider_for_run("pi", "aimlapi/minimax/m2.5") == "aimlapi"
    assert balance_provider_for_run("pi", "deepseek/deepseek-chat") == "deepseek"
    assert balance_provider_for_run("opencode", "deepseek/deepseek-chat") == "deepseek"
    assert balance_provider_for_run("opencode", "aimlapi/gpt-4o") == "aimlapi"
    assert balance_provider_for_run("claude", "claude-sonnet-5-6") is None


def test_collect_usage_excludes_unsupported_tools_like_pi(monkeypatch):
    seen_tools: list[str] = []

    def fake_fetch_usage(tool, binary=None, cwd=None):
        seen_tools.append(tool)
        return {
            tool: {
                "Window": Limit(used=10.0, reset="Dec 14 13:00"),
                "Weekly": Limit(used=20.0, reset="Dec 20 00:00"),
            }
        }

    monkeypatch.setattr("maestro.usage.fetch_usage", fake_fetch_usage)

    report = collect_usage(tools=["agy", "pi", "opencode"])
    assert set(seen_tools) == {"agy", "opencode"}
    assert [service.tool for service in report.services] == ["agy", "opencode"]


def test_terminal_screen_applies_in_place_cursor_updates_and_erases():
    screen = TerminalScreen(rows=10, cols=80)
    screen.feed(
        b"  Current session\r\n"
        b"  bar  13% used\r\n"
        b"  Resets 5:50pm\r\n"
        b"  Refreshing usage\xe2\x80\xa6\r\n"
    )
    assert "13% used" in screen.text()
    assert "Refreshing usage" in screen.text()

    screen.feed(b"\x1b[3A\x1b[8G18\x1b[2B\r\x1b[K")
    rendered = screen.text()
    assert "18% used" in rendered
    assert "13% used" not in rendered
    assert "Refreshing usage" not in rendered


def test_terminal_screen_handles_deferred_wrap_and_split_utf8():
    screen = TerminalScreen(rows=5, cols=6)
    utf8_ellipsis = "…".encode("utf-8")
    screen.feed(b"123456\r\nabc" + utf8_ellipsis[:2])
    screen.feed(utf8_ellipsis[2:])
    lines = screen.text().splitlines()
    assert lines[0] == "123456"
    assert lines[1] == "abc…"


def test_read_panel_claude_waits_for_refresh_and_parses_in_place_update():
    master_fd, slave_fd = pty.openpty()

    class DummyProcess:
        def poll(self):
            return None

    def writer():
        try:
            os.write(slave_fd, b"\xe2\x9d\xaf ")
            received = b""
            deadline = time.monotonic() + 5.0
            while b"/usage" not in received and time.monotonic() < deadline:
                chunk = os.read(slave_fd, 1024)
                if not chunk:
                    break
                received += chunk

            initial_frame = (
                b"\r\n"
                b"  Current session\r\n"
                b"  bar  13% used\r\n"
                b"  Resets 5:50pm (America/Chicago)\r\n"
                b"  Current week (all models)\r\n"
                b"  bar  50% used\r\n"
                b"  Resets Dec 26, 2pm (America/Chicago)\r\n"
                b"  Refreshing usage\xe2\x80\xa6\r\n"
            )
            os.write(slave_fd, initial_frame)
            time.sleep(0.9)
            diff_update = (
                b"\x1b[6A\x1b[8G18"
                b"\x1b[3B\x1b[8G51"
                b"\x1b[2B\r\x1b[K"
            )
            os.write(slave_fd, diff_update)
        finally:
            os.close(slave_fd)

    writer_thread = threading.Thread(target=writer, daemon=True)
    writer_thread.start()
    try:
        values = read_panel("claude", master_fd, DummyProcess(), response_timeout=5.0)
    finally:
        os.close(master_fd)
        writer_thread.join(timeout=2.0)

    assert values["Window"].used == 18.0
    assert values["Weekly"].used == 51.0
