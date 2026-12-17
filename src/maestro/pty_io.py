from __future__ import annotations

import errno
import fcntl
import os
import pty
import re
import select
import struct
import termios


DEFAULT_PTY_COLS = 120
DEFAULT_PTY_ROWS = 40

ACTION_PAYLOADS: dict[str, tuple[bytes, str]] = {
    "accept": (b"y\n", "accept (y)"),
    "reject": (b"n\n", "reject (n)"),
    "enter": (b"\n", "enter"),
    "ctrl_c": (b"\x03", "ctrl_c"),
}

_CSI_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_OSC_PATTERN = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CHARSET_PATTERN = re.compile(r"\x1b[()][A-Za-z0-9]")
_TWO_BYTE_ESC_PATTERN = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_CHAR_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]")


def set_pty_window_size(fd: int, rows: int = DEFAULT_PTY_ROWS, cols: int = DEFAULT_PTY_COLS) -> None:
    packed = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def open_pty_pair(rows: int = DEFAULT_PTY_ROWS, cols: int = DEFAULT_PTY_COLS) -> tuple[int, int]:
    master_fd, slave_fd = pty.openpty()
    try:
        set_pty_window_size(slave_fd, rows=rows, cols=cols)
    except OSError:
        safe_close_fd(master_fd)
        safe_close_fd(slave_fd)
        raise
    return master_fd, slave_fd


def safe_close_fd(fd: int | None) -> None:
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def attach_controlling_tty() -> None:
    try:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    except OSError:
        pass


def write_all_fd(fd: int, payload: bytes, timeout_seconds: float = 2.0) -> None:
    view = memoryview(payload)
    total_written = 0
    total_length = len(payload)
    while total_written < total_length:
        try:
            written = os.write(fd, view[total_written:])
            if written <= 0:
                raise OSError(errno.EIO, "PTY write returned zero bytes")
            total_written += written
        except BlockingIOError:
            _readable, writable_fds, _errored = select.select([], [fd], [], timeout_seconds)
            if not writable_fds:
                raise TimeoutError("Timed out waiting for PTY to become writable")


def resolve_action(action: str) -> tuple[bytes, str]:
    normalized = action.strip().lower()
    if normalized not in ACTION_PAYLOADS:
        valid = ", ".join(sorted(ACTION_PAYLOADS.keys()))
        raise ValueError(f"Unknown action '{action}'. Expected one of: {valid}")
    return ACTION_PAYLOADS[normalized]


def _find_trailing_incomplete_escape(text: str) -> int:
    last_osc = text.rfind("\x1b]")
    if last_osc != -1:
        osc_tail = text[last_osc:]
        if not _OSC_PATTERN.match(osc_tail) and len(osc_tail) <= 256:
            return last_osc

    last_esc = text.rfind("\x1b")
    if last_esc == -1:
        return len(text)

    tail = text[last_esc:]
    if len(tail) == 1:
        return last_esc

    second = tail[1]
    if second == "[":
        if _CSI_PATTERN.match(tail):
            return len(text)
        if len(tail) <= 32:
            return last_esc
        return len(text)

    if second == "]":
        if _OSC_PATTERN.match(tail):
            return len(text)
        if len(tail) <= 256:
            return last_esc
        return len(text)

    if second in ("(", ")"):
        if len(tail) < 3:
            return last_esc
        return len(text)

    return len(text)


def strip_ansi(text: str) -> str:
    cleaned = _OSC_PATTERN.sub("", text)
    cleaned = _CSI_PATTERN.sub("", cleaned)
    cleaned = _CHARSET_PATTERN.sub("", cleaned)
    cleaned = _TWO_BYTE_ESC_PATTERN.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHAR_PATTERN.sub("", cleaned)
    return cleaned


class AnsiStreamNormalizer:
    def __init__(self) -> None:
        self._pending_escape = ""
        self._pending_cr = False

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""

        combined = self._pending_escape + chunk
        self._pending_escape = ""

        if self._pending_cr:
            self._pending_cr = False
            if combined.startswith("\n"):
                combined = "\r" + combined
            else:
                combined = "\n" + combined

        split_index = _find_trailing_incomplete_escape(combined)
        if split_index < len(combined):
            self._pending_escape = combined[split_index:]
            combined = combined[:split_index]

        if combined.endswith("\r"):
            self._pending_cr = True
            combined = combined[:-1]

        return strip_ansi(combined)

    def flush(self) -> str:
        output = ""
        if self._pending_cr:
            self._pending_cr = False
            output += "\n"
        if self._pending_escape:
            remaining = self._pending_escape
            self._pending_escape = ""
            output += strip_ansi(remaining)
        return output
