from __future__ import annotations

import pytest

from maestro.pty_io import (
    ACTION_PAYLOADS,
    AnsiStreamNormalizer,
    resolve_action,
    strip_ansi,
)


def test_strip_ansi_removes_csi_osc_and_normalizes_newlines():
    raw_text = (
        "\x1b]0;Agent Title\x07"
        "\x1b[1;32mSuccess:\x1b[0m build done\r\n"
        "\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\\r\n"
        "progress 50%\rprogress 100%\r\n"
    )
    cleaned = strip_ansi(raw_text)
    assert "\x1b" not in cleaned
    assert "\r" not in cleaned
    assert "Success: build done\n" in cleaned
    assert "link\n" in cleaned
    assert "progress 50%\nprogress 100%\n" in cleaned


def test_ansi_stream_normalizer_handles_split_escapes_and_crlf():
    normalizer = AnsiStreamNormalizer()
    chunks = [
        "Hello \x1b[3",
        "1mred\x1b[0",
        "m world\r",
        "\nNext \x1b]0;win",
        "dow\x1b\\line\r",
        "overwrite",
    ]
    collected = "".join(normalizer.feed(chunk) for chunk in chunks)
    collected += normalizer.flush()

    assert "\x1b" not in collected
    assert "\r" not in collected
    assert collected == "Hello red world\nNext line\noverwrite"


def test_resolve_action_mappings_and_validation():
    assert resolve_action("accept") == (b"y\n", "accept (y)")
    assert resolve_action("REJECT") == (b"n\n", "reject (n)")
    assert resolve_action("enter") == (b"\n", "enter")
    assert resolve_action("ctrl_c") == (b"\x03", "ctrl_c")
    assert set(ACTION_PAYLOADS.keys()) == {"accept", "reject", "enter", "ctrl_c"}

    with pytest.raises(ValueError, match="Unknown action"):
        resolve_action("invalid_action")
