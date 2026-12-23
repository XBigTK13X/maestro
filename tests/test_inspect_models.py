from __future__ import annotations

import json
import os
import tomllib

from maestro import inspect_models


def test_parse_agy_models_handles_tabs_spaces_and_spinner() -> None:
    raw = (
        "\r⠋ Fetching available models...\r"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "gemini-4-neon-medium   Gemini 4 Neon (Medium)\n"
        "gemini-4-neon-high\tDuplicate Entry\n"
        "\x1b[32mclaude-opus-5-5-high\x1b[0m\tClaude Opus 5.5 (High)\n"
    )
    parsed = inspect_models.parse_agy_models(raw)
    assert [item.id for item in parsed] == [
        "gemini-4-neon-high",
        "gemini-4-neon-medium",
        "claude-opus-5-5-high",
    ]
    assert parsed[0].display_name == "Gemini 4 Neon (High)"
    assert parsed[1].display_name == "Gemini 4 Neon (Medium)"
    assert parsed[2].display_name == "Claude Opus 5.5 (High)"


def test_parse_claude_models_resolves_default_and_aliases() -> None:
    raw = [
        {"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default"},
        {"value": "opus", "resolvedModel": "claude-opus-5-5", "displayName": "Opus 5.5"},
        {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5", "displayName": "Sonnet 5.5"},
        {"value": "claude-sonnet-4-6", "resolvedModel": "claude-sonnet-4-6", "displayName": "Sonnet 4.6"},
    ]
    parsed = inspect_models.parse_claude_models(raw)
    assert [item.id for item in parsed] == [
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-sonnet-4-6",
    ]
    assert parsed[0].alias == "opus"
    assert parsed[0].is_default is True
    assert parsed[1].alias == "sonnet"
    assert parsed[1].is_default is False
    assert parsed[2].alias is None


def test_parse_codex_app_server_models_skips_hidden() -> None:
    raw = [
        {"id": "gpt-6.3-astra", "displayName": "GPT-6.3-Astra", "hidden": False, "isDefault": True},
        {"id": "gpt-hidden", "displayName": "Hidden", "hidden": True, "isDefault": False},
        {"id": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "hidden": False, "isDefault": False},
    ]
    parsed = inspect_models.parse_codex_app_server_models(raw)
    assert [item.id for item in parsed] == ["gpt-6.3-astra", "gpt-6.2-sol"]
    assert parsed[0].is_default is True
    assert parsed[1].is_default is False


def test_fetch_codex_models_falls_back_to_cache(tmp_path, monkeypatch) -> None:
    cache_file = os.path.join(str(tmp_path), "models_cache.json")
    payload = {
        "models": [
            {"slug": "gpt-6.3-astra", "display_name": "GPT-6.3-Astra", "visibility": "list", "supported_in_api": True},
            {"slug": "gpt-reserve", "display_name": "GPT-Reserve", "visibility": "hide", "supported_in_api": True},
            {"slug": "gpt-no-api", "display_name": "No API", "visibility": "list", "supported_in_api": False},
        ]
    }
    with open(cache_file, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)

    def failing_app_server(binary: str, timeout: float):
        raise RuntimeError("app-server unavailable")

    monkeypatch.setattr(inspect_models, "_fetch_codex_models_app_server", failing_app_server)
    parsed = inspect_models.fetch_codex_models(binary="codex", timeout=5.0, codex_home=str(tmp_path))
    assert [item.id for item in parsed] == ["gpt-6.3-astra"]
    assert parsed[0].display_name == "GPT-6.3-Astra"


def test_format_models_toml_is_valid_toml() -> None:
    results = [
        inspect_models.RunnerModels(
            tool="agy",
            binary="agy",
            models=[inspect_models.ModelEntry(id="gemini-4-neon-high", display_name="Gemini 4 Neon (High)")],
        ),
        inspect_models.RunnerModels(
            tool="claude",
            binary="claude",
            error="binary not found: claude",
        ),
        inspect_models.RunnerModels(
            tool="codex",
            binary="codex",
            models=[inspect_models.ModelEntry(id="gpt-6.3-astra", display_name="GPT-6.3-Astra", is_default=True)],
        ),
    ]
    rendered = inspect_models.format_models_toml(results)
    parsed = tomllib.loads(rendered)
    assert parsed["runners"]["agy"]["models"] == ["gemini-4-neon-high"]
    assert parsed["runners"]["codex"]["models"] == ["gpt-6.3-astra"]
    assert "claude" not in parsed["runners"]


def test_main_cli_output_and_exit_codes(monkeypatch, capsys) -> None:
    fake_results = [
        inspect_models.RunnerModels(
            tool="agy",
            binary="agy",
            models=[inspect_models.ModelEntry(id="gemini-4-neon-high", display_name="Gemini 4 Neon (High)")],
        ),
        inspect_models.RunnerModels(
            tool="claude",
            binary="claude",
            error="binary not found: claude",
        ),
    ]

    def fake_collect(tools=None, binaries=None, timeout=20.0, progress=False):
        return fake_results

    monkeypatch.setattr(inspect_models, "collect_models", fake_collect)
    monkeypatch.setattr(inspect_models, "_resolve_binaries_from_config", lambda config_path: {})

    exit_code = inspect_models.main(["--tools", "agy,claude"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "[runners.agy] (1 models)" in captured.out
    assert "gemini-4-neon-high" in captured.out
    assert "[runners.claude] (error)" in captured.out
    assert "binary not found: claude" in captured.out


def test_parse_opencode_models_handles_ansi_and_duplicates() -> None:
    raw = (
        "\x1b[32mopencode-go/glm-5.4\x1b[0m\n"
        "opencode-go/kimi-k3.1-pro\n"
        "opencode-go/glm-5.4\n"
        "some status line with spaces\n"
        "opencode/big-pickle\n"
    )
    parsed = inspect_models.parse_opencode_models(raw)
    assert [item.id for item in parsed] == [
        "opencode-go/glm-5.4",
        "opencode-go/kimi-k3.1-pro",
        "opencode/big-pickle",
    ]


def test_default_inspect_tools_includes_opencode() -> None:
    assert "opencode" in inspect_models.DEFAULT_INSPECT_TOOLS


def test_parse_pi_models_handles_table_ansi_and_duplicates() -> None:
    raw = (
        "provider    model                         context  max-out  thinking  images\n"
        "-----------------------------------------------------------------------------\n"
        "\x1b[32manthropic\x1b[0m   claude-sonnet-4-5             200K     64K      yes       yes\n"
        "openai      gpt-5.4                       400K     128K     yes       yes\n"
        "anthropic   claude-sonnet-4-5             200K     64K      yes       yes\n"
        "openrouter  anthropic/claude-3.5-sonnet   200K     8K       no        yes\n"
    )
    parsed = inspect_models.parse_pi_models(raw)
    assert [item.id for item in parsed] == [
        "anthropic/claude-sonnet-4-5",
        "openai/gpt-5.4",
        "openrouter/anthropic/claude-3.5-sonnet",
    ]


def test_default_inspect_tools_includes_pi() -> None:
    assert "pi" in inspect_models.DEFAULT_INSPECT_TOOLS
