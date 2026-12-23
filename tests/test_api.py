import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.request

import anyio
import uvicorn

from maestro.config import MaestroConfig, ProjectsConfig, RunnerConfig, ServerConfig, save_config
from maestro.main import _MaestroUvicornServer, create_app
from maestro.runner import RunManager
from maestro.session_env import SessionEnvResult
from maestro.usage import ApiBalance, BalanceEntry, LimitInfo, ServiceUsage, UsageReport


def _asgi_get(app, path: str, query_string: str = "") -> tuple[int, dict]:
    status_holder: dict[str, int] = {}
    body_chunks: list[bytes] = []

    async def run_request() -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query_string.encode("ascii"),
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
            elif message["type"] == "http.response.body":
                body_chunks.append(message.get("body", b""))

        await app(scope, receive, send)

    anyio.run(run_request)
    return status_holder["code"], json.loads(b"".join(body_chunks).decode("utf-8"))


def _make_executable(bin_dir: str, name: str) -> str:
    script_path = os.path.join(bin_dir, name)
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write("#!/bin/sh\nexit 0\n")
    os.chmod(script_path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return script_path


def test_health_endpoint_ok_when_binaries_and_session_env_present(monkeypatch, tmp_path):
    bin_dir = os.path.join(str(tmp_path), "bin")
    os.makedirs(bin_dir)
    agy_path = _make_executable(bin_dir, "agy")
    claude_path = _make_executable(bin_dir, "claude")
    codex_path = _make_executable(bin_dir, "codex")
    opencode_path = _make_executable(bin_dir, "opencode")
    pi_path = _make_executable(bin_dir, "pi")

    monkeypatch.setenv("PATH", bin_dir)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")

    config = MaestroConfig()
    app = create_app(config=config, hydrate_env=False)
    app.state.session_env_result = SessionEnvResult(
        hydrated={"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"},
        sources=["systemctl"],
    )

    status_code, payload = _asgi_get(app, "/api/health")
    assert status_code == 200
    assert payload["status"] == "ok"
    assert payload["runners"]["agy"]["reachable"] is True
    assert payload["runners"]["agy"]["resolved_path"] == agy_path
    assert payload["runners"]["claude"]["resolved_path"] == claude_path
    assert payload["runners"]["codex"]["resolved_path"] == codex_path
    assert payload["runners"]["opencode"]["resolved_path"] == opencode_path
    assert payload["runners"]["pi"]["resolved_path"] == pi_path
    assert payload["session_env"]["ok"] is True
    assert payload["session_env"]["sources"] == ["systemctl"]
    assert payload["session_env"]["hydrated_vars"] == ["DBUS_SESSION_BUS_ADDRESS"]
    assert payload["session_env"]["variables"]["WAYLAND_DISPLAY"]["present"] is True


def test_health_endpoint_degraded_when_binary_or_session_env_missing(monkeypatch, tmp_path):
    empty_bin = os.path.join(str(tmp_path), "empty-bin")
    os.makedirs(empty_bin)

    monkeypatch.setenv("PATH", empty_bin)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)

    config = MaestroConfig(
        runners={
            "agy": RunnerConfig(binary="agy"),
            "claude": RunnerConfig(binary="claude"),
            "codex": RunnerConfig(binary="codex"),
        }
    )
    app = create_app(config=config, hydrate_env=False)

    status_code, payload = _asgi_get(app, "/api/health")
    assert status_code == 200
    assert payload["status"] == "degraded"
    assert payload["runners"]["agy"]["reachable"] is False
    assert payload["session_env"]["ok"] is False
    assert payload["session_env"]["variables"]["DBUS_SESSION_BUS_ADDRESS"]["present"] is False


def test_usage_endpoint_uses_configured_runners_and_filters_tools(monkeypatch):
    captured_args: list[tuple[list[str], dict[str, str], bool]] = []

    def fake_collect_usage(tools=None, binaries=None, cwd=None, include_balances=False):
        captured_args.append((list(tools or []), dict(binaries or {}), include_balances))
        return UsageReport(
            checked_at="2026-12-14T16:00:00+00:00",
            warning_percent=80,
            services=[
                ServiceUsage(
                    name="agy (Gemini)",
                    tool="agy",
                    available=True,
                    limits={
                        "Window": LimitInfo(used=12.0, remaining=88.0, reset="Dec 14 15:00", warning=False)
                    },
                )
            ],
            balances=(
                [
                    ApiBalance(
                        name="deepseek",
                        available=True,
                        summary="$5.00",
                        infos=[
                            BalanceEntry(
                                currency="USD",
                                total="5.00",
                                granted="0.00",
                                topped_up="5.00",
                            )
                        ],
                    )
                ]
                if include_balances
                else []
            ),
        )

    monkeypatch.setattr("maestro.main.collect_usage", fake_collect_usage)

    config = MaestroConfig(
        runners={
            "agy": RunnerConfig(binary="/usr/local/bin/agy"),
            "claude": RunnerConfig(binary="claude"),
            "codex": RunnerConfig(binary="codex"),
            "opencode": RunnerConfig(binary="opencode"),
            "pi": RunnerConfig(binary="pi"),
        }
    )
    app = create_app(config=config, hydrate_env=False)

    status_code, payload = _asgi_get(app, "/api/usage")
    assert status_code == 200
    assert payload["services"][0]["name"] == "agy (Gemini)"
    assert payload["balances"][0]["name"] == "deepseek"
    assert payload["balances"][0]["summary"] == "$5.00"
    assert captured_args[0][0] == ["agy", "claude", "codex", "opencode"]
    assert captured_args[0][1]["agy"] == "/usr/local/bin/agy"
    assert captured_args[0][2] is True

    filtered_code, filtered_payload = _asgi_get(app, "/api/usage", query_string="tools=agy,codex,pi")
    assert filtered_code == 200
    assert captured_args[1][0] == ["agy", "codex"]
    assert captured_args[1][2] is False
    assert filtered_payload["balances"] == []

    deepseek_code, deepseek_payload = _asgi_get(app, "/api/usage", query_string="tools=deepseek")
    assert deepseek_code == 200
    assert captured_args[2][0] == []
    assert captured_args[2][2] is True
    assert deepseek_payload["balances"][0]["name"] == "deepseek"


def test_uvicorn_server_handle_exit_sets_shutdown_event_and_force_exit():
    app = create_app(config=MaestroConfig(), hydrate_env=False)
    server_config = uvicorn.Config(app, host="127.0.0.1", port=0, timeout_graceful_shutdown=3)
    server = _MaestroUvicornServer(server_config, app.state.shutdown_event)

    assert not app.state.shutdown_event.is_set()
    assert not server.should_exit
    assert not server.force_exit

    server.handle_exit(signal.SIGINT, None)
    assert app.state.shutdown_event.is_set()
    assert server.should_exit
    assert not server.force_exit

    server.handle_exit(signal.SIGINT, None)
    assert server.force_exit


def test_sse_stream_exits_promptly_on_shutdown_event(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "demo")
    os.makedirs(repo_dir)
    bin_dir = os.path.join(str(tmp_path), "bin")
    os.makedirs(bin_dir)
    sleeper = os.path.join(bin_dir, "slow-agy")
    with open(sleeper, "w", encoding="utf-8") as handle:
        handle.write(f"#!{sys.executable}\nimport time\nprint('started', flush=True)\ntime.sleep(30)\n")
    os.chmod(sleeper, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

    config = MaestroConfig(
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
        runners={"agy": RunnerConfig(binary=sleeper, models=["demo-model"])},
    )
    app = create_app(
        config=config,
        hydrate_env=False,
        run_manager=RunManager(config, track_usage=False),
    )
    repo = config.resolve_repositories(strict=True)[0]
    started_run = app.state.run_manager.start_run(
        repo=repo,
        runner_name="agy",
        prompt_text="work",
        mode="feedback",
    )

    chunks: list[bytes] = []

    async def consume_stream() -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": f"/api/repos/{repo.slug}/runs/{started_run.run_id}/stream",
            "raw_path": f"/api/repos/{repo.slug}/runs/{started_run.run_id}/stream".encode("ascii"),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        async def receive() -> dict:
            await anyio.sleep(30)
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not app.state.shutdown_event.is_set():
                    app.state.shutdown_event.set()

        with anyio.fail_after(3.0):
            await app(scope, receive, send)

    try:
        anyio.run(consume_stream)
    finally:
        app.state.run_manager.shutdown(timeout_seconds=1.0)

    joined = b"".join(chunks).decode("utf-8", errors="replace")
    assert "event: meta" in joined


def test_maestro_cli_exits_cleanly_on_sigint(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "demo")
    os.makedirs(repo_dir)
    config_path = os.path.join(str(tmp_path), "maestro.toml")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_sock:
        probe_sock.bind(("127.0.0.1", 0))
        port = probe_sock.getsockname()[1]

    config = MaestroConfig(
        server=ServerConfig(host="127.0.0.1", port=port),
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(paths=[repo_dir]),
    )
    save_config(config, config_path)

    proc = subprocess.Popen(
        [sys.executable, "-m", "maestro.main", "--config", config_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.5) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.1)
        assert ready, f"Maestro server did not start cleanly (returncode={proc.poll()})"

        proc.send_signal(signal.SIGINT)
        exit_code = proc.wait(timeout=5.0)
        assert exit_code == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
