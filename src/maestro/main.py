from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import os
import shutil
import sys
import threading
from types import FrameType
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

from maestro.config import MaestroConfig, load_config, resolve_config_path
from maestro.routes_repos import build_repos_router
from maestro.routes_runs import build_runs_router
from maestro.routes_stream import build_stream_router
from maestro.runner import RunManager
from maestro.session_env import (
    SessionEnvResult,
    get_session_env_status,
    hydrate_session_env,
)
from maestro.usage import UsageReport, collect_usage, supports_usage


class RunnerHealth(BaseModel):
    binary: str
    reachable: bool
    resolved_path: str | None = None


class SessionEnvVariableHealth(BaseModel):
    present: bool
    value: str | None = None


class SessionEnvHealth(BaseModel):
    ok: bool
    hydrated_vars: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    variables: dict[str, SessionEnvVariableHealth] = Field(default_factory=dict)


class HealthResponse(BaseModel):
    status: str
    runners: dict[str, RunnerHealth]
    session_env: SessionEnvHealth


class ConfigReloadResponse(BaseModel):
    reloaded: bool
    config_path: str
    repo_count: int
    runner_count: int


def _resolve_binary(binary: str, path_value: str | None = None) -> str | None:
    expanded = os.path.expanduser(binary)
    if os.path.sep in expanded:
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return os.path.abspath(expanded)
        return None
    return shutil.which(expanded, path=path_value)


def build_health_response(
    config: MaestroConfig,
    session_result: SessionEnvResult,
) -> HealthResponse:
    current_path = os.environ.get("PATH")
    runners_health: dict[str, RunnerHealth] = {}
    for runner_name, runner_config in config.runners.items():
        resolved = _resolve_binary(runner_config.binary, path_value=current_path)
        runners_health[runner_name] = RunnerHealth(
            binary=runner_config.binary,
            reachable=resolved is not None,
            resolved_path=resolved,
        )

    raw_vars = get_session_env_status()
    variables = {
        key: SessionEnvVariableHealth(
            present=bool(entry["present"]),
            value=str(entry["value"]) if entry["value"] is not None else None,
        )
        for key, entry in raw_vars.items()
    }
    has_display = variables["DISPLAY"].present or variables["WAYLAND_DISPLAY"].present
    session_ok = (
        variables["DBUS_SESSION_BUS_ADDRESS"].present
        and variables["XDG_RUNTIME_DIR"].present
        and variables["PATH"].present
        and has_display
    )
    all_runners_ok = all(item.reachable for item in runners_health.values())
    overall_status = "ok" if (all_runners_ok and session_ok) else "degraded"

    return HealthResponse(
        status=overall_status,
        runners=runners_health,
        session_env=SessionEnvHealth(
            ok=session_ok,
            hydrated_vars=sorted(session_result.hydrated.keys()),
            sources=list(session_result.sources),
            variables=variables,
        ),
    )


def create_app(
    config: MaestroConfig | None = None,
    config_path: str | None = None,
    hydrate_env: bool = True,
    run_manager: RunManager | None = None,
) -> FastAPI:
    session_result = hydrate_session_env() if hydrate_env else SessionEnvResult()
    resolved_config_path = resolve_config_path(config_path)
    loaded_config = config if config is not None else load_config(resolved_config_path)
    active_run_manager = (
        run_manager if run_manager is not None else RunManager(loaded_config, track_usage=True)
    )

    shutdown_event = threading.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            shutdown_event.set()
            active_run_manager.shutdown()

    app = FastAPI(title="Maestro", version="0.1.0", lifespan=lifespan)
    app.state.config = loaded_config
    app.state.config_path = resolved_config_path
    app.state.session_env_result = session_result
    app.state.run_manager = active_run_manager
    app.state.shutdown_event = shutdown_event
    app.include_router(build_repos_router())
    app.include_router(build_runs_router())
    app.include_router(build_stream_router())

    static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
    if os.path.isdir(static_dir):
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.get("/", include_in_schema=False)
    def ui_index() -> FileResponse:
        return FileResponse(os.path.join(static_dir, "index.html"))

    @app.get("/usage", include_in_schema=False)
    def ui_usage() -> FileResponse:
        return FileResponse(os.path.join(static_dir, "usage.html"))

    @app.get("/api/health", response_model=HealthResponse)
    def api_health() -> HealthResponse:
        return build_health_response(app.state.config, app.state.session_env_result)

    @app.post("/api/config/reload", response_model=ConfigReloadResponse)
    def api_reload_config() -> ConfigReloadResponse:
        target_path = app.state.config_path
        try:
            reloaded = load_config(target_path)
        except Exception as error:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to reload config ({target_path}): {error}",
            ) from error
        app.state.config = reloaded
        app.state.run_manager.update_config(reloaded)
        repos = reloaded.resolve_repositories(strict=False)
        return ConfigReloadResponse(
            reloaded=True,
            config_path=target_path,
            repo_count=len(repos),
            runner_count=len(reloaded.runners),
        )

    @app.get("/api/usage", response_model=UsageReport)
    def api_usage(tools: str | None = Query(default=None)) -> UsageReport:
        configured_runners = app.state.config.runners
        if tools:
            raw_requested = [item.strip() for item in tools.split(",") if item.strip()]
            include_balances = any(
                item in raw_requested for item in ("deepseek", "aimlapi", "opencode")
            )
            requested_tools = [
                item
                for item in raw_requested
                if supports_usage(item)
                and (item not in ("deepseek", "aimlapi") or item in configured_runners)
            ]
        else:
            requested_tools = [name for name in configured_runners.keys() if supports_usage(name)]
            include_balances = True
        binaries = {
            name: runner_cfg.binary
            for name, runner_cfg in configured_runners.items()
        }
        return collect_usage(
            tools=requested_tools,
            binaries=binaries,
            include_balances=include_balances,
        )

    return app


class _MaestroUvicornServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, shutdown_event: threading.Event):
        super().__init__(config)
        self._shutdown_event = shutdown_event

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._shutdown_event.set()
        super().handle_exit(sig, frame)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="maestro", description="Run the Maestro server")
    parser.add_argument("--config", default=None, help="Path to maestro.toml")
    parser.add_argument("--host", default=None, help="Override bind host")
    parser.add_argument("--port", type=int, default=None, help="Override bind port")
    parsed_args = parser.parse_args(argv)

    session_result = hydrate_session_env()
    config_path = resolve_config_path(parsed_args.config)
    try:
        config = load_config(config_path)
    except Exception as error:
        print(f"Failed to load config ({config_path}): {error}", file=sys.stderr)
        return 1

    app = create_app(config=config, config_path=config_path, hydrate_env=False)
    app.state.session_env_result = session_result

    host = parsed_args.host if parsed_args.host is not None else config.server.host
    port = parsed_args.port if parsed_args.port is not None else config.server.port

    server_config = uvicorn.Config(
        app,
        host=host,
        port=port,
        timeout_graceful_shutdown=3,
    )
    server = _MaestroUvicornServer(server_config, app.state.shutdown_event)
    try:
        server.run()
    except KeyboardInterrupt:
        app.state.shutdown_event.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
