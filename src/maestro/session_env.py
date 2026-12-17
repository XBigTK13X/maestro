from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
import stat
import subprocess
from typing import Mapping, MutableMapping


REQUIRED_SESSION_VARS = (
    "DBUS_SESSION_BUS_ADDRESS",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "PATH",
)

EXTRA_SESSION_VARS = (
    "XAUTHORITY",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
)

ALL_SESSION_VARS = REQUIRED_SESSION_VARS + EXTRA_SESSION_VARS

PREFERRED_DESKTOP_COMMS = (
    "plasmashell",
    "kwin_wayland",
    "kwin_x11",
    "startplasma-wayland",
    "startplasma-x11",
    "gnome-shell",
    "sway",
    "hyprland",
    "xfce4-session",
    "cinnamon",
    "mate-session",
)

WAYLAND_SOCKET_PATTERN = re.compile(r"^wayland-\d+$")


@dataclass
class SessionEnvResult:
    hydrated: dict[str, str] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)
    present: dict[str, bool] = field(default_factory=dict)


def _parse_env_lines(raw_text: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        if key:
            parsed[key] = value
    return parsed


def _parse_proc_environ(raw_bytes: bytes) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for chunk in raw_bytes.split(b"\x00"):
        if not chunk or b"=" not in chunk:
            continue
        decoded = chunk.decode("utf-8", errors="ignore")
        key, value = decoded.split("=", 1)
        if key:
            parsed[key] = value
    return parsed


def _merge_path(existing_path: str, incoming_path: str) -> str:
    existing_parts = [part for part in existing_path.split(os.pathsep) if part]
    seen = set(existing_parts)
    merged = list(existing_parts)
    for candidate in incoming_path.split(os.pathsep):
        if candidate and candidate not in seen:
            seen.add(candidate)
            merged.append(candidate)
    return os.pathsep.join(merged)


def read_runtime_dir_fallback(uid: int | None = None, run_user_root: str = "/run/user") -> dict[str, str]:
    resolved_uid = os.getuid() if uid is None else uid
    runtime_dir = os.path.join(run_user_root, str(resolved_uid))
    if not os.path.isdir(runtime_dir):
        return {}

    discovered: dict[str, str] = {"XDG_RUNTIME_DIR": runtime_dir}
    bus_path = os.path.join(runtime_dir, "bus")
    if os.path.exists(bus_path):
        discovered["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"

    try:
        entries = sorted(os.listdir(runtime_dir))
    except OSError:
        entries = []

    for entry_name in entries:
        if not WAYLAND_SOCKET_PATTERN.match(entry_name):
            continue
        socket_path = os.path.join(runtime_dir, entry_name)
        try:
            mode = os.stat(socket_path).st_mode
        except OSError:
            continue
        if stat.S_ISSOCK(mode):
            discovered["WAYLAND_DISPLAY"] = entry_name
            break

    return discovered


def read_systemctl_environment(
    base_env: Mapping[str, str] | None = None,
    timeout: float = 5.0,
) -> dict[str, str]:
    probe_env = dict(os.environ if base_env is None else base_env)
    try:
        completed = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            env=probe_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0:
        return {}
    return _parse_env_lines(completed.stdout)


def read_proc_desktop_environment(
    uid: int | None = None,
    proc_root: str = "/proc",
) -> dict[str, str]:
    resolved_uid = os.getuid() if uid is None else uid
    if not os.path.isdir(proc_root):
        return {}

    try:
        pid_names = [name for name in os.listdir(proc_root) if name.isdigit()]
    except OSError:
        return {}

    preferred_candidates: list[tuple[int, dict[str, str]]] = []
    fallback_candidates: list[dict[str, str]] = []
    priority_map = {comm_name: idx for idx, comm_name in enumerate(PREFERRED_DESKTOP_COMMS)}

    for pid_name in pid_names:
        pid_dir = os.path.join(proc_root, pid_name)
        try:
            pid_stat = os.stat(pid_dir)
        except OSError:
            continue
        if pid_stat.st_uid != resolved_uid:
            continue

        comm_path = os.path.join(pid_dir, "comm")
        environ_path = os.path.join(pid_dir, "environ")
        try:
            with open(comm_path, "r", encoding="utf-8", errors="ignore") as comm_handle:
                comm_name = comm_handle.read().strip()
        except OSError:
            comm_name = ""

        try:
            with open(environ_path, "rb") as env_handle:
                raw_env = env_handle.read()
        except OSError:
            continue

        parsed_env = _parse_proc_environ(raw_env)
        if not parsed_env:
            continue

        has_display = bool(parsed_env.get("DISPLAY") or parsed_env.get("WAYLAND_DISPLAY"))
        has_dbus = bool(parsed_env.get("DBUS_SESSION_BUS_ADDRESS"))
        if comm_name in priority_map and (has_display or has_dbus):
            preferred_candidates.append((priority_map[comm_name], parsed_env))
        elif has_display and has_dbus:
            fallback_candidates.append(parsed_env)

    merged: dict[str, str] = {}
    if preferred_candidates:
        preferred_candidates.sort(key=lambda item: item[0])
        for _rank, candidate in preferred_candidates:
            for key in ALL_SESSION_VARS:
                if key not in merged and candidate.get(key):
                    merged[key] = candidate[key]
    for candidate in fallback_candidates:
        for key in ALL_SESSION_VARS:
            if key not in merged and candidate.get(key):
                merged[key] = candidate[key]
    return merged


def _apply_candidates(
    target_env: MutableMapping[str, str],
    candidates: Mapping[str, str],
    hydrated: dict[str, str],
) -> bool:
    changed = False
    for key in ALL_SESSION_VARS:
        incoming = candidates.get(key)
        if not incoming:
            continue
        if key == "PATH":
            existing_path = target_env.get("PATH", "")
            merged_path = _merge_path(existing_path, incoming)
            if merged_path != existing_path:
                target_env["PATH"] = merged_path
                hydrated["PATH"] = merged_path
                changed = True
        elif not target_env.get(key):
            target_env[key] = incoming
            hydrated[key] = incoming
            changed = True
    return changed


def _needs_more_hydration(target_env: Mapping[str, str]) -> bool:
    has_display = bool(target_env.get("DISPLAY") or target_env.get("WAYLAND_DISPLAY"))
    has_dbus = bool(target_env.get("DBUS_SESSION_BUS_ADDRESS"))
    has_runtime = bool(target_env.get("XDG_RUNTIME_DIR"))
    has_path = bool(target_env.get("PATH"))
    return not (has_display and has_dbus and has_runtime and has_path)


def hydrate_session_env(
    environ: MutableMapping[str, str] | None = None,
    uid: int | None = None,
    proc_root: str = "/proc",
    run_user_root: str = "/run/user",
) -> SessionEnvResult:
    target_env = os.environ if environ is None else environ
    hydrated: dict[str, str] = {}
    sources: list[str] = []

    runtime_candidates = read_runtime_dir_fallback(uid=uid, run_user_root=run_user_root)
    probe_env = dict(target_env)
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if not probe_env.get(key) and runtime_candidates.get(key):
            probe_env[key] = runtime_candidates[key]

    systemctl_candidates = read_systemctl_environment(base_env=probe_env)
    if systemctl_candidates and _apply_candidates(target_env, systemctl_candidates, hydrated):
        sources.append("systemctl")

    if _needs_more_hydration(target_env):
        proc_candidates = read_proc_desktop_environment(uid=uid, proc_root=proc_root)
        if proc_candidates and _apply_candidates(target_env, proc_candidates, hydrated):
            sources.append("proc")

    if runtime_candidates and _apply_candidates(target_env, runtime_candidates, hydrated):
        sources.append("runtime_dir")

    present = {key: bool(target_env.get(key)) for key in REQUIRED_SESSION_VARS}
    return SessionEnvResult(hydrated=hydrated, sources=sources, present=present)


def get_session_env_status(environ: Mapping[str, str] | None = None) -> dict[str, dict[str, bool | str | None]]:
    source_env = os.environ if environ is None else environ
    status: dict[str, dict[str, bool | str | None]] = {}
    for key in REQUIRED_SESSION_VARS:
        value = source_env.get(key)
        status[key] = {
            "present": bool(value),
            "value": value if value else None,
        }
    return status
