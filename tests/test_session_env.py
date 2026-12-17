import os
import socket
import subprocess

from maestro.session_env import (
    REQUIRED_SESSION_VARS,
    get_session_env_status,
    hydrate_session_env,
    read_proc_desktop_environment,
    read_runtime_dir_fallback,
)


def test_hydrate_from_systemctl_populates_missing_and_merges_path(monkeypatch, tmp_path):
    stdout = "\n".join(
        [
            "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus",
            "DISPLAY=:1",
            "WAYLAND_DISPLAY=wayland-0",
            "XDG_RUNTIME_DIR=/run/user/1000",
            "PATH=/home/user/.local/bin:/usr/bin:/bin",
        ]
    )

    def fake_run(cmd, env, capture_output, text, timeout, check):
        assert cmd == ["systemctl", "--user", "show-environment"]
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr("maestro.session_env.subprocess.run", fake_run)

    target_env = {"PATH": "/usr/bin:/usr/local/bin"}
    result = hydrate_session_env(
        environ=target_env,
        uid=1000,
        proc_root=os.path.join(str(tmp_path), "empty-proc"),
        run_user_root=os.path.join(str(tmp_path), "empty-run"),
    )

    assert result.sources == ["systemctl"]
    assert target_env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    assert target_env["DISPLAY"] == ":1"
    assert target_env["WAYLAND_DISPLAY"] == "wayland-0"
    assert target_env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert target_env["PATH"] == "/usr/bin:/usr/local/bin:/home/user/.local/bin:/bin"
    assert all(result.present[key] for key in REQUIRED_SESSION_VARS)


def test_hydrate_does_not_overwrite_existing_values(monkeypatch, tmp_path):
    stdout = "\n".join(
        [
            "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/new-bus",
            "DISPLAY=:9",
            "WAYLAND_DISPLAY=wayland-1",
            "XDG_RUNTIME_DIR=/run/user/1000",
            "PATH=/usr/bin",
        ]
    )

    def fake_run(cmd, env, capture_output, text, timeout, check):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr("maestro.session_env.subprocess.run", fake_run)

    target_env = {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/existing-bus",
        "DISPLAY": ":0",
        "PATH": "/usr/bin",
    }
    result = hydrate_session_env(
        environ=target_env,
        uid=1000,
        proc_root=os.path.join(str(tmp_path), "empty-proc"),
        run_user_root=os.path.join(str(tmp_path), "empty-run"),
    )

    assert target_env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/existing-bus"
    assert target_env["DISPLAY"] == ":0"
    assert target_env["WAYLAND_DISPLAY"] == "wayland-1"
    assert target_env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert "DISPLAY" not in result.hydrated
    assert "WAYLAND_DISPLAY" in result.hydrated


def test_hydrate_falls_back_to_proc_desktop_environment(monkeypatch, tmp_path):
    def failing_run(cmd, env, capture_output, text, timeout, check):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="failed")

    monkeypatch.setattr("maestro.session_env.subprocess.run", failing_run)

    proc_root = os.path.join(str(tmp_path), "proc")
    generic_pid = os.path.join(proc_root, "101")
    plasma_pid = os.path.join(proc_root, "202")
    os.makedirs(generic_pid)
    os.makedirs(plasma_pid)

    with open(os.path.join(generic_pid, "comm"), "w", encoding="utf-8") as handle:
        handle.write("bash\n")
    with open(os.path.join(generic_pid, "environ"), "wb") as handle:
        handle.write(b"DISPLAY=:99\x00DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/other\x00")

    with open(os.path.join(plasma_pid, "comm"), "w", encoding="utf-8") as handle:
        handle.write("plasmashell\n")
    with open(os.path.join(plasma_pid, "environ"), "wb") as handle:
        handle.write(
            b"DISPLAY=:0\x00WAYLAND_DISPLAY=wayland-0\x00"
            b"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus\x00"
            b"XDG_RUNTIME_DIR=/run/user/1000\x00"
            b"PATH=/home/user/.local/bin:/usr/bin\x00"
        )

    current_uid = os.getuid()
    discovered = read_proc_desktop_environment(uid=current_uid, proc_root=proc_root)
    assert discovered["DISPLAY"] == ":0"
    assert discovered["WAYLAND_DISPLAY"] == "wayland-0"

    target_env: dict[str, str] = {}
    result = hydrate_session_env(
        environ=target_env,
        uid=current_uid,
        proc_root=proc_root,
        run_user_root=os.path.join(str(tmp_path), "empty-run"),
    )

    assert result.sources == ["proc"]
    assert target_env["DISPLAY"] == ":0"
    assert target_env["WAYLAND_DISPLAY"] == "wayland-0"
    assert target_env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    assert target_env["XDG_RUNTIME_DIR"] == "/run/user/1000"
    assert target_env["PATH"] == "/home/user/.local/bin:/usr/bin"


def test_runtime_dir_fallback_discovers_bus_and_wayland_socket(monkeypatch, tmp_path):
    def failing_run(cmd, env, capture_output, text, timeout, check):
        raise FileNotFoundError("systemctl not found")

    monkeypatch.setattr("maestro.session_env.subprocess.run", failing_run)

    run_root = os.path.join(str(tmp_path), "run-user")
    uid_dir = os.path.join(run_root, "1234")
    os.makedirs(uid_dir)
    bus_path = os.path.join(uid_dir, "bus")
    with open(bus_path, "w", encoding="utf-8") as handle:
        handle.write("")

    wayland_socket_path = os.path.join(uid_dir, "wayland-0")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(wayland_socket_path)
        discovered = read_runtime_dir_fallback(uid=1234, run_user_root=run_root)
        assert discovered["XDG_RUNTIME_DIR"] == uid_dir
        assert discovered["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={bus_path}"
        assert discovered["WAYLAND_DISPLAY"] == "wayland-0"

        target_env = {"PATH": "/usr/bin"}
        result = hydrate_session_env(
            environ=target_env,
            uid=1234,
            proc_root=os.path.join(str(tmp_path), "no-proc"),
            run_user_root=run_root,
        )
        assert result.sources == ["runtime_dir"]
        assert target_env["WAYLAND_DISPLAY"] == "wayland-0"
        assert target_env["XDG_RUNTIME_DIR"] == uid_dir
        assert target_env["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={bus_path}"
    finally:
        sock.close()


def test_get_session_env_status():
    sample_env = {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "DISPLAY": "",
        "WAYLAND_DISPLAY": "wayland-0",
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "PATH": "/usr/bin",
    }
    status = get_session_env_status(sample_env)
    assert status["DBUS_SESSION_BUS_ADDRESS"]["present"] is True
    assert status["DISPLAY"]["present"] is False
    assert status["DISPLAY"]["value"] is None
    assert status["WAYLAND_DISPLAY"]["present"] is True
    assert status["WAYLAND_DISPLAY"]["value"] == "wayland-0"
