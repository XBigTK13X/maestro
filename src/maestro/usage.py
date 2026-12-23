from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import errno
import json
import os
import pty
import re
import select
import signal
import subprocess
import termios
import time
from typing import Any, Iterable, Mapping

from pydantic import BaseModel, Field

from maestro.terminal_screen import TerminalScreen
from maestro.usage_balances import (
    ApiBalance,
    BalanceEntry,
    DEFAULT_BALANCE_PROVIDERS,
    collect_aimlapi_balance,
    collect_deepseek_balance,
)


DEFAULT_USAGE_TOOLS = ("agy", "claude", "codex", "opencode")
PERIODS = ("Window", "Weekly", "Monthly")
WARNING_PERCENT = 80
PANEL_ROWS = 60
PANEL_COLS = 150


def supports_usage(tool: str) -> bool:
    return tool.strip().lower() in DEFAULT_USAGE_TOOLS

PERCENT_PATTERN = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*%\s*(used|left|remaining)?", re.I)
WINDOW_PATTERN = r"(?:5|five)[-\s]*(?:hours?|hrs?|h)|sliding\s*window|current\s*session"
WEEK_PATTERN = r"current\s*week|weekly|7[-\s]*days?"
MONTH_PATTERN = r"current\s*month|monthly|30[-\s]*days?"

MONTH_NAME_PATTERN = r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
DURATION_PATTERN = re.compile(
    r"(\d+)\s*(days?|hrs?|hours?|minutes?|mins?|seconds?|secs?|[dhms])(?![a-z])",
    re.I,
)
CLOCK_PATTERN = re.compile(r"(?<!\d)(\d{1,2})(?::(\d{2})\s*(am|pm)?|\s*(am|pm))", re.I)
ISO_DATETIME_PATTERN = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})")
CLAUDE_TRUST_PROMPT_PATTERN = re.compile(
    r"quick\s*safety\s*check|trust\s*this\s*folder|enter\s*to\s*confirm",
    re.I,
)
CLAUDE_REFRESHING_PATTERN = re.compile(r"refreshing\s+usage", re.I)


@dataclass(frozen=True)
class Limit:
    used: float
    reset: str


class LimitInfo(BaseModel):
    used: float
    remaining: float
    reset: str
    warning: bool


class ServiceUsage(BaseModel):
    name: str
    tool: str
    available: bool
    error: str | None = None
    limits: dict[str, LimitInfo] = Field(default_factory=dict)


class UsageReport(BaseModel):
    checked_at: str
    warning_percent: int = WARNING_PERCENT
    services: list[ServiceUsage] = Field(default_factory=list)
    balances: list[ApiBalance] = Field(default_factory=list)


def reset_time(content: str, now: datetime) -> str:
    iso_match = ISO_DATETIME_PATTERN.search(content)
    if iso_match:
        try:
            parsed_dt = datetime(
                int(iso_match[1]),
                int(iso_match[2]),
                int(iso_match[3]),
                int(iso_match[4]),
                int(iso_match[5]),
            )
            return parsed_dt.strftime("%b %d %H:%M")
        except ValueError:
            pass

    marker = re.search(r"\b(?:resets?|refreshes?|renews?)\s*:?\s*(?:in|at|on)?\s*", content, re.I)
    if marker:
        detail = content[marker.end():].lower()
    else:
        duration = DURATION_PATTERN.search(content)
        if not duration:
            return "-"
        detail = content[duration.start():].lower()

    if DURATION_PATTERN.match(detail):
        seconds = 0
        unit_seconds = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        while match := DURATION_PATTERN.match(detail):
            seconds += int(match[1]) * unit_seconds[match[2][0]]
            detail = detail[match.end():].lstrip(" ,")
        return datetime.fromtimestamp(now.timestamp() + seconds).strftime("%b %d %H:%M")

    detail = re.split(r"[│|)%\n]", detail, maxsplit=1)[0].strip()
    day = re.search(
        rf"({MONTH_NAME_PATTERN})[a-z]*\s*(\d{{1,2}})(?!\d|:)|(?<![:\d])(\d{{1,2}})\s*({MONTH_NAME_PATTERN})",
        detail,
    )
    clock = CLOCK_PATTERN.search(detail)
    if day:
        month = (day[1] or day[4]).title()
        date_text = f"{month} {int(day[2] or day[3]):02d}"
        if not clock:
            return date_text
    elif not clock:
        return "-"

    hour = int(clock[1])
    minute = int(clock[2] or 0)
    suffix = clock[3] or clock[4]
    if suffix:
        hour = hour % 12 + (12 if suffix == "pm" else 0)
    if hour > 23 or minute > 59:
        return "-"

    if not day:
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        weekday = re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)", detail)
        if weekday:
            days = ("mon tue wed thu fri sat sun".split().index(weekday[0]) - now.weekday()) % 7
            target += timedelta(days=days)
            if target < now:
                target += timedelta(days=7)
        elif "tomorrow" in detail or (target < now and "today" not in detail):
            target += timedelta(days=1)
        date_text = target.strftime("%b %d")
    return f"{date_text} {hour:02d}:{minute:02d}"


def plain_text(data: bytes) -> str:
    text = data.decode(errors="ignore")
    text = re.sub(r"\x1b\].*?(?:\x07|\x1b\\)", "", text, flags=re.S)
    text = re.sub(r"\x1b\[\d*;?\d*[CHfE]", " ", text)
    return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)


def parse_limit(
    match: re.Match[str],
    remaining: bool,
    content: str,
    now: datetime | None = None,
) -> Limit | None:
    value = float(match[1])
    if value > 100:
        return None
    if match[2]:
        remaining = match[2].lower() != "used"
    current_time = datetime.now() if now is None else now
    return Limit(100 - value if remaining else value, reset_time(content, current_time))


def _normalize_agy_group_name(raw_name: str) -> str:
    cleaned = raw_name.strip(" │|:•\t")
    cleaned = re.sub(r"\s+models$", "", cleaned, flags=re.I).strip()
    if not cleaned:
        return "agy"
    if cleaned.isupper():
        cleaned = cleaned.title().replace(" And ", " and ").replace("Gpt", "GPT")
    else:
        cleaned = re.sub(r"\bgpt\b", "GPT", cleaned, flags=re.I)
    return f"agy ({cleaned})"


def parse_agy_json(payload: Any, now: datetime | None = None) -> dict[str, dict[str, Limit | None]]:
    if not isinstance(payload, Mapping):
        return {}
    command_data = payload.get("command")
    if isinstance(command_data, Mapping) and isinstance(command_data.get("data"), Mapping):
        raw_groups = command_data["data"].get("groups")
    else:
        raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list):
        return {}

    current_time = datetime.now() if now is None else now
    groups: dict[str, dict[str, Limit | None]] = {}
    for entry in raw_groups:
        if not isinstance(entry, Mapping):
            continue
        group_name = _normalize_agy_group_name(str(entry.get("name", "")))
        buckets = entry.get("buckets")
        if not isinstance(buckets, list):
            continue
        row = groups.setdefault(group_name, {})
        for bucket in buckets:
            if not isinstance(bucket, Mapping):
                continue
            window_text = f"{bucket.get('window', '')} {bucket.get('name', '')}"
            if str(bucket.get("window", "")).lower() == "5h" or re.search(WINDOW_PATTERN, window_text, re.I):
                period = "Window"
            elif str(bucket.get("window", "")).lower() == "weekly" or re.search(WEEK_PATTERN, window_text, re.I):
                period = "Weekly"
            elif str(bucket.get("window", "")).lower() == "monthly" or re.search(MONTH_PATTERN, window_text, re.I):
                period = "Monthly"
            else:
                continue

            try:
                if "remaining_percentage" in bucket:
                    remaining = float(bucket["remaining_percentage"])
                elif "remaining_fraction" in bucket:
                    remaining = 100.0 * float(bucket["remaining_fraction"])
                else:
                    continue
            except (TypeError, ValueError):
                continue
            used = max(0.0, min(100.0, 100.0 - remaining))

            reset_label = "-"
            raw_reset = bucket.get("reset_time")
            if raw_reset:
                try:
                    reset_dt = datetime.fromisoformat(str(raw_reset).replace("Z", "+00:00")).astimezone()
                    reset_label = reset_dt.strftime("%b %d %H:%M")
                except (TypeError, ValueError, OSError, OverflowError):
                    reset_label = "-"
            elif bucket.get("reset_in_seconds") is not None:
                try:
                    reset_dt = datetime.fromtimestamp(current_time.timestamp() + float(bucket["reset_in_seconds"]))
                    reset_label = reset_dt.strftime("%b %d %H:%M")
                except (TypeError, ValueError, OSError, OverflowError):
                    reset_label = "-"

            row[period] = Limit(used, reset_label)
    return {name: limits for name, limits in groups.items() if limits}


def parse_agy(text: str, now: datetime | None = None) -> dict[str, dict[str, Limit | None]]:
    groups: dict[str, dict[str, Limit | None]] = {}
    group = "agy"
    lines = text.splitlines()
    for line_index, line in enumerate(lines):
        heading = line.strip(" │|:•\t")
        if heading.upper().endswith(" MODELS") and heading.isupper():
            group = _normalize_agy_group_name(heading)
            continue
        period = re.search(
            f"(?P<Weekly>{WEEK_PATTERN})|(?P<Monthly>{MONTH_PATTERN})|(?P<Window>{WINDOW_PATTERN})",
            line,
            re.I,
        )
        if not period:
            continue
        content = line[period.end():]
        following = line_index + 1
        if not PERCENT_PATTERN.search(content) and "limit" in content.lower() and following < len(lines):
            content += " " + lines[following].strip()
            following += 1
        amount = PERCENT_PATTERN.search(content)
        if not amount:
            continue
        if following < len(lines) and re.match(r"^[ │|\t]*(?:refreshes|resets|renews)\b", lines[following], re.I):
            content += " " + lines[following].strip()
        label = line[:period.start()].strip(" │|:•\t")
        if label:
            group = _normalize_agy_group_name(label)
        values = groups.setdefault(group, {})
        if period.lastgroup:
            values[period.lastgroup] = parse_limit(amount, True, content, now=now)
    return groups


def parse_agy_panel(text: str, now: datetime | None = None) -> dict[str, dict[str, Limit]]:
    compact = re.sub(r"\s+", "", text.lower())
    labels = {
        "geminimodels": "agy (Gemini)",
        "claudeandgptmodels": "agy (Claude and GPT)",
        "weeklylimitremaining": "Weekly",
        "fivehourlimitremaining": "Window",
        "5-hourlimitremaining": "Window",
        "monthlylimitremaining": "Monthly",
    }
    sections = re.split(f"({'|'.join(labels)})", compact)
    groups: dict[str, dict[str, Limit]] = {}
    group: str | None = None
    for heading, content in zip(sections[1::2], sections[2::2]):
        label = labels[heading]
        if label not in PERIODS:
            group = label
            continue
        amount = PERCENT_PATTERN.search(content)
        if group and amount:
            detail = content[amount.end():].split("withineachgroup", 1)[0]
            limit = parse_limit(amount, True, detail, now=now)
            if limit:
                groups.setdefault(group, {})[label] = limit
    return groups


def parse_panel(tool: str, text: str, now: datetime | None = None) -> dict[str, Limit | None]:
    lowered = text.lower()
    positions = [idx for idx, char in enumerate(lowered) if not char.isspace()]
    compact = "".join(lowered[idx] for idx in positions)
    positions.append(len(lowered))
    label_patterns = {
        "claude": r"currentsession|currentweek|extrausage",
        "codex": r"5-?h(?:ours?)?limit|weeklylimit|contextwindow|credits",
        "opencode": r"5-hour|weekly",
    }
    if tool not in label_patterns:
        return {}
    sections = list(re.finditer(f"{label_patterns[tool]}|currentmonth|monthly(?:limit)?|30-?days?limit", compact))
    values: dict[str, Limit | None] = {}
    for idx, section in enumerate(sections):
        label = section[0]
        end = sections[idx + 1].start() if idx + 1 < len(sections) else len(compact)
        content = compact[section.end():end]
        if label in ("credits", "contextwindow", "extrausage"):
            continue
        if (
            label in ("currentweek", "currentmonth")
            and content.startswith("(")
            and not content.startswith("(allmodels)")
        ):
            continue
        original = lowered[positions[section.end()]:positions[end]]
        amount = PERCENT_PATTERN.search(original) or PERCENT_PATTERN.search(content)
        if amount:
            if "month" in label or label.startswith("30"):
                period = "Monthly"
            elif "week" in label:
                period = "Weekly"
            else:
                period = "Window"
            values[period] = parse_limit(amount, tool == "codex", original, now=now)
    return values


def has_limits(values: Mapping[str, Limit | None]) -> bool:
    return all(values.get(period) is not None for period in PERIODS[:2])


def panel_complete(tool: str, rows: Mapping[str, Mapping[str, Limit | None]]) -> bool:
    expected = ("agy (Gemini)", "agy (Claude and GPT)") if tool == "agy" else (tool,)
    return all(has_limits(rows.get(name, {})) for name in expected) and all(
        limit.reset != "-" or limit.used == 0
        for row in rows.values()
        for limit in row.values()
        if limit is not None
    )


def merge_limits(row: dict[str, Limit | None], limits: Mapping[str, Limit | None]) -> None:
    for period, limit in limits.items():
        existing = row.get(period)
        if limit and (limit.reset != "-" or existing is None or existing.reset == "-"):
            row[period] = limit


def send_panel_command(tool: str, master_fd: int) -> None:
    command = b"/status" if tool == "codex" else b"/usage"
    if tool in ("agy", "opencode"):
        for character in command:
            os.write(master_fd, bytes([character]))
            time.sleep(0.025)
    else:
        os.write(master_fd, command)
    time.sleep(0.1)
    os.write(master_fd, b"\r")


def read_panel(
    tool: str,
    master_fd: int,
    process: subprocess.Popen[bytes],
    response_timeout: float,
) -> dict[str, Any]:
    prompt_pattern = (
        r"ask\s*anything|type\s*a\s*message|ctrl\+p|tab\s*(?:switch|agents)|for\s*commands"
        if tool == "opencode"
        else r"for\s*shortcuts|[❯›]"
    )
    buffer = bytearray()
    screen = TerminalScreen(rows=PANEL_ROWS, cols=PANEL_COLS) if tool == "claude" else None
    sent = False
    refresh_at: float | None = None
    settle_at: float | None = None
    deadline = time.monotonic() + 10
    values: dict[str, Any] = {}

    while time.monotonic() < deadline:
        if settle_at is not None and time.monotonic() >= settle_at:
            break
        if refresh_at is not None and settle_at is None and time.monotonic() >= refresh_at:
            if process.poll() is not None:
                break
            send_panel_command(tool, master_fd)
            refresh_at = None
        if not select.select([master_fd], [], [], 0.15)[0]:
            if process.poll() is not None:
                break
            continue
        try:
            chunk = os.read(master_fd, 65536)
        except OSError as error:
            if error.errno == errno.EIO:
                break
            raise
        if not chunk:
            break
        if screen is not None:
            screen.feed(chunk)
        if b"\x1b[6n" in chunk:
            if screen is not None:
                os.write(master_fd, f"\x1b[{screen.row + 1};{screen.col + 1}R".encode("ascii"))
            else:
                os.write(master_fd, b"\x1b[1;1R")
        buffer.extend(chunk)
        text = plain_text(bytes(buffer))
        if not sent:
            if tool == "claude" and CLAUDE_TRUST_PROMPT_PATTERN.search(text):
                break
            ready = bool(re.search(prompt_pattern, text, re.I))
            if tool in ("agy", "opencode") and b"\x1b[?1049h" in buffer and len(text.strip()) > 100:
                ready = True
            if not ready:
                continue
            time.sleep(0.5 if tool in ("agy", "opencode") else 0.25)
            send_panel_command(tool, master_fd)
            buffer.clear()
            sent = True
            deadline = time.monotonic() + response_timeout
            if tool == "codex":
                refresh_at = time.monotonic() + 4
            continue
        if tool == "agy":
            for name, limits in parse_agy_panel(text).items():
                merge_limits(values.setdefault(name, {}), limits)
            if settle_at is None and panel_complete(tool, values):
                settle_at = time.monotonic() + 0.75
            continue
        if tool == "claude" and screen is not None:
            screen_text = screen.text()
            is_refreshing = bool(CLAUDE_REFRESHING_PATTERN.search(screen_text))
            parsed = parse_panel(tool, screen_text)
            for period, limit in parsed.items():
                if limit is not None:
                    values[period] = limit
            if is_refreshing:
                settle_at = None
            elif panel_complete(tool, {tool: values}):
                if values.get("Monthly") is not None:
                    break
                if settle_at is None:
                    settle_at = time.monotonic() + 0.75
            if re.search(r"load\s*usage\s*data.*?retry", screen_text, re.I | re.S):
                break
            continue
        parsed = parse_panel(tool, text)
        if tool == "codex":
            merge_limits(values, parsed)
            complete = panel_complete(tool, {tool: values})
        else:
            values = parsed
            complete = has_limits(values)
        if complete:
            if values.get("Monthly") is not None:
                break
            if settle_at is None:
                settle_at = time.monotonic() + (2 if tool == "opencode" else 0.75)
        if re.search(r"load\s*usage\s*data.*?retry", text, re.I | re.S):
            break
    return values


def fetch_panel(
    tool: str,
    binary: str | None = None,
    cwd: str | None = None,
    response_timeout: float = 12,
) -> dict[str, Any]:
    executable = binary or tool
    master_fd, slave_fd = pty.openpty()
    try:
        termios.tcsetwinsize(slave_fd, (PANEL_ROWS, PANEL_COLS))
        try:
            process = subprocess.Popen(
                [executable],
                cwd=cwd,
                env=dict(os.environ, TERM="xterm-256color"),
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
            )
        finally:
            os.close(slave_fd)
        try:
            return read_panel(tool, master_fd, process, response_timeout)
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
    finally:
        os.close(master_fd)


def quota_buckets(data: Any) -> Iterable[dict[str, Any]]:
    if isinstance(data, dict):
        if "remaining_percentage" in data or "remaining_fraction" in data:
            yield data
        for child in data.values():
            yield from quota_buckets(child)
    elif isinstance(data, list):
        for child in data:
            yield from quota_buckets(child)


def fetch_agy_summary(binary: str = "agy", cwd: str | None = None) -> dict[str, dict[str, Limit | None]]:
    def run_usage(*flags: str) -> bytes:
        return subprocess.run(
            [binary, "usage", *flags],
            cwd=cwd,
            capture_output=True,
            timeout=20,
            check=True,
        ).stdout

    groups = parse_agy(plain_text(run_usage()))
    missing = [
        (row, period, limit)
        for row in groups.values()
        for period, limit in row.items()
        if limit and limit.used > 0 and limit.reset == "-"
    ]
    if not missing:
        return groups
    try:
        buckets = list(quota_buckets(json.loads(run_usage("--json"))))
    except (OSError, subprocess.SubprocessError, ValueError):
        return groups

    for row, period, limit in missing:
        if sum(other.used == limit.used for _other_row, _other_period, other in missing) != 1:
            continue
        matches = []
        for bucket in buckets:
            try:
                remaining = (
                    float(bucket["remaining_percentage"])
                    if "remaining_percentage" in bucket
                    else 100 * float(bucket["remaining_fraction"])
                )
            except (TypeError, ValueError):
                continue
            if abs(100 - remaining - limit.used) < 0.6:
                matches.append(bucket)
        if len(matches) != 1:
            continue
        bucket = matches[0]
        try:
            if bucket.get("reset_time"):
                reset_dt = datetime.fromisoformat(bucket["reset_time"]).astimezone()
            else:
                reset_dt = datetime.fromtimestamp(time.time() + float(bucket["reset_in_seconds"]))
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        row[period] = Limit(limit.used, reset_dt.strftime("%b %d %H:%M"))
    return groups


def poll_panels(
    tool: str,
    binary: str | None = None,
    cwd: str | None = None,
) -> dict[str, dict[str, Limit | None]]:
    rows: dict[str, dict[str, Limit | None]] = {}
    for attempt in range(2):
        if attempt:
            time.sleep(0.5)
        try:
            panel = fetch_panel(tool, binary=binary, cwd=cwd)
        except (OSError, subprocess.SubprocessError):
            if attempt and not rows and tool != "agy":
                raise
            continue
        wrapped = panel if tool == "agy" else {tool: panel}
        for name, limits in wrapped.items():
            if limits:
                merge_limits(rows.setdefault(name, {}), limits)
        if panel_complete(tool, rows):
            break
    return rows


def fetch_agy_json(binary: str = "agy", cwd: str | None = None) -> dict[str, dict[str, Limit | None]]:
    completed = subprocess.run(
        [binary, "usage", "--json"],
        cwd=cwd,
        capture_output=True,
        timeout=20,
        check=True,
    )
    payload = json.loads(completed.stdout.decode(errors="ignore"))
    return parse_agy_json(payload)


def resolve_claude_cwd(
    cwd: str | None = None,
    claude_config_path: str | None = None,
) -> str | None:
    config_file = claude_config_path or os.path.expanduser("~/.claude.json")
    if not os.path.isfile(config_file):
        return cwd
    try:
        with open(config_file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return cwd
    projects = data.get("projects") if isinstance(data, Mapping) else None
    if not isinstance(projects, Mapping):
        return cwd
    trusted_dirs = [
        path
        for path, meta in projects.items()
        if isinstance(path, str)
        and isinstance(meta, Mapping)
        and meta.get("hasTrustDialogAccepted") is True
        and os.path.isdir(path)
    ]
    if not trusted_dirs:
        return cwd
    requested = os.path.abspath(cwd) if cwd else os.getcwd()
    if requested in trusted_dirs:
        return cwd
    return trusted_dirs[0]


def fetch_agy(binary: str = "agy", cwd: str | None = None) -> dict[str, dict[str, Limit | None]]:
    json_error: Exception | None = None
    try:
        json_groups = fetch_agy_json(binary=binary, cwd=cwd)
        if json_groups:
            return json_groups
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        json_error = error

    summary: dict[str, dict[str, Limit | None]] = {}
    summary_error: Exception | None = None
    try:
        summary = fetch_agy_summary(binary=binary, cwd=cwd)
        if panel_complete("agy", summary):
            return summary
    except (OSError, subprocess.SubprocessError) as error:
        summary_error = error

    panel = poll_panels("agy", binary=binary, cwd=cwd)
    if panel:
        if not summary:
            return panel
        for name, limits in panel.items():
            model = "gemini" if "gemini" in name.lower() else "claude"
            key = next((candidate for candidate in summary if model in candidate.lower()), name)
            merge_limits(summary.setdefault(key, {}), limits)
        return summary
    if summary:
        return summary
    if summary_error is not None:
        raise summary_error
    if json_error is not None:
        raise json_error
    return {}


def fetch_usage(
    tool: str,
    binary: str | None = None,
    cwd: str | None = None,
) -> dict[str, dict[str, Limit | None]]:
    executable = binary or tool
    if tool == "agy":
        return fetch_agy(binary=executable, cwd=cwd)
    if tool == "claude":
        claude_cwd = resolve_claude_cwd(cwd)
        return poll_panels(tool, binary=executable, cwd=claude_cwd) or {tool: {}}
    if tool != "codex":
        return {tool: fetch_panel(tool, binary=executable, cwd=cwd)}
    return poll_panels(tool, binary=executable, cwd=cwd) or {tool: {}}


def _build_service_usage(
    service_name: str,
    tool: str,
    row: Mapping[str, Limit | None],
    error: str | None = None,
) -> ServiceUsage:
    serialized_limits: dict[str, LimitInfo] = {}
    for period in PERIODS:
        limit = row.get(period)
        if limit is None:
            continue
        used_value = round(limit.used, 2)
        remaining_value = round(max(0.0, 100.0 - limit.used), 2)
        serialized_limits[period] = LimitInfo(
            used=used_value,
            remaining=remaining_value,
            reset=limit.reset,
            warning=limit.used >= WARNING_PERCENT,
        )
    return ServiceUsage(
        name=service_name,
        tool=tool,
        available=bool(serialized_limits),
        error=error,
        limits=serialized_limits,
    )


def collect_usage(
    tools: Iterable[str] | None = None,
    binaries: Mapping[str, str] | None = None,
    cwd: str | None = None,
    include_balances: bool = False,
    balance_providers: Iterable[str] | None = None,
) -> UsageReport:
    raw_tools = DEFAULT_USAGE_TOOLS if tools is None else tools
    tool_list = [tool for tool in raw_tools if supports_usage(tool)]
    binary_map = dict(binaries or {})
    raw_results: dict[str, dict[str, dict[str, Limit | None]]] = {}
    errors: dict[str, str] = {}
    balance_collectors = {
        "deepseek": collect_deepseek_balance,
        "aimlapi": collect_aimlapi_balance,
    }
    requested_balances: list[str] = []
    if include_balances:
        raw_providers = DEFAULT_BALANCE_PROVIDERS if balance_providers is None else balance_providers
        for provider in raw_providers:
            normalized = provider.strip().lower()
            if normalized in balance_collectors and normalized not in requested_balances:
                requested_balances.append(normalized)
    raw_balances: dict[str, ApiBalance] = {}

    worker_count = len(tool_list) + len(requested_balances)
    if worker_count > 0:
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            pending: dict[Any, tuple[str, str]] = {
                pool.submit(fetch_usage, tool, binary_map.get(tool), cwd): ("tool", tool)
                for tool in tool_list
            }
            for provider in requested_balances:
                pending[pool.submit(balance_collectors[provider])] = ("balance", provider)
            for future in as_completed(pending):
                kind, target = pending[future]
                if kind == "balance":
                    raw_balances[target] = future.result()
                    continue
                try:
                    rows = future.result()
                except (OSError, subprocess.SubprocessError) as error:
                    errors[target] = str(error)
                    rows = {}
                raw_results[target] = rows or {target: {}}

    balances = [raw_balances[provider] for provider in requested_balances if provider in raw_balances]

    services: list[ServiceUsage] = []
    for tool in tool_list:
        tool_error = errors.get(tool)
        for service_name, row in raw_results.get(tool, {tool: {}}).items():
            services.append(_build_service_usage(service_name, tool, row, error=tool_error))

    checked_at = datetime.now(timezone.utc).isoformat()
    return UsageReport(
        checked_at=checked_at,
        warning_percent=WARNING_PERCENT,
        services=services,
        balances=balances,
    )
