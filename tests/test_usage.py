from datetime import datetime
import json
import subprocess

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
    reset_time,
    resolve_claude_cwd,
)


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
