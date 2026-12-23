from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Iterable, Mapping

from pydantic import BaseModel, Field

from maestro.config import load_config, resolve_config_path


DEFAULT_INSPECT_TOOLS = ("agy", "claude", "codex", "opencode", "pi")
ANSI_ESCAPE_PATTERN = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~])")


class ModelEntry(BaseModel):
    id: str
    display_name: str | None = None
    alias: str | None = None
    is_default: bool = False


class RunnerModels(BaseModel):
    tool: str
    binary: str
    models: list[ModelEntry] = Field(default_factory=list)
    error: str | None = None


def _strip_ansi(raw_text: str) -> str:
    return ANSI_ESCAPE_PATTERN.sub("", raw_text)


def _terminate_process_group(process: subprocess.Popen[Any]) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=1.0)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.terminate()
            process.wait(timeout=1.0)
        except Exception:
            try:
                process.kill()
                process.wait(timeout=1.0)
            except Exception:
                pass


def _readline_with_deadline(stream: Any, deadline: float) -> str | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    ready, _, _ = select.select([stream], [], [], min(remaining, 0.5))
    if not ready:
        return ""
    line = stream.readline()
    if line == "":
        return None
    return line


def parse_agy_models(output: str) -> list[ModelEntry]:
    cleaned = _strip_ansi(output)
    models: list[ModelEntry] = []
    seen_ids: set[str] = set()

    for raw_line in cleaned.splitlines():
        if "\r" in raw_line:
            raw_line = raw_line.rsplit("\r", 1)[-1]
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("fetching available models"):
            continue
        if "\t" in stripped:
            parts = stripped.split("\t", 1)
        else:
            parts = re.split(r"\s{2,}", stripped, maxsplit=1)
        model_id = parts[0].strip()
        if not model_id or " " in model_id:
            continue
        if model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        display_name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
        models.append(ModelEntry(id=model_id, display_name=display_name))

    return models


def fetch_agy_models(binary: str = "agy", timeout: float = 20.0) -> list[ModelEntry]:
    completed = subprocess.run(
        [binary, "models"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    models = parse_agy_models(completed.stdout)
    if not models:
        raise RuntimeError("agy models returned no models")
    return models


def parse_claude_models(raw_models: list[dict[str, Any]]) -> list[ModelEntry]:
    default_resolved_id: str | None = None
    entries_by_id: dict[str, ModelEntry] = {}
    ordered_ids: list[str] = []

    for item in raw_models:
        if not isinstance(item, dict):
            continue
        raw_value = str(item.get("value") or "").strip()
        resolved_model = str(item.get("resolvedModel") or "").strip()
        if raw_value == "default":
            if resolved_model:
                default_resolved_id = resolved_model
            continue

        model_id = resolved_model or raw_value
        if not model_id:
            continue

        alias = raw_value if (raw_value and resolved_model and raw_value != resolved_model) else None
        display_name = str(item.get("displayName") or "").strip() or None

        existing = entries_by_id.get(model_id)
        if existing is None:
            entries_by_id[model_id] = ModelEntry(
                id=model_id,
                display_name=display_name,
                alias=alias,
                is_default=False,
            )
            ordered_ids.append(model_id)
        else:
            if existing.alias is None and alias is not None:
                existing.alias = alias
            if existing.display_name is None and display_name is not None:
                existing.display_name = display_name

    if default_resolved_id and default_resolved_id in entries_by_id:
        entries_by_id[default_resolved_id].is_default = True

    return [entries_by_id[model_id] for model_id in ordered_ids]


def fetch_claude_models(binary: str = "claude", timeout: float = 20.0) -> list[ModelEntry]:
    process = subprocess.Popen(
        [
            binary,
            "--print",
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--verbose",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        request_payload = {
            "type": "control_request",
            "request_id": "maestro_inspect_init",
            "request": {"subtype": "initialize"},
        }
        process.stdin.write(json.dumps(request_payload) + "\n")
        process.stdin.flush()

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = _readline_with_deadline(process.stdout, deadline)
            if line is None:
                break
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("type") != "control_response":
                continue
            response_wrapper = message.get("response")
            if not isinstance(response_wrapper, dict):
                continue
            if response_wrapper.get("request_id") != "maestro_inspect_init":
                continue
            if response_wrapper.get("subtype") == "error":
                raise RuntimeError(str(response_wrapper.get("error") or "claude initialize failed"))
            inner_response = response_wrapper.get("response")
            if not isinstance(inner_response, dict):
                raise RuntimeError("claude initialize returned unexpected payload")
            raw_models = inner_response.get("models")
            if not isinstance(raw_models, list):
                raise RuntimeError("claude initialize returned no models list")
            models = parse_claude_models(raw_models)
            if not models:
                raise RuntimeError("claude initialize returned empty models list")
            return models

        stderr_output = ""
        if process.stderr is not None and process.poll() is not None:
            stderr_output = process.stderr.read().strip()
        detail = f": {stderr_output}" if stderr_output else ""
        raise RuntimeError(f"timed out waiting for claude models{detail}")
    finally:
        _terminate_process_group(process)


def parse_codex_app_server_models(items: list[dict[str, Any]]) -> list[ModelEntry]:
    models: list[ModelEntry] = []
    seen_ids: set[str] = set()

    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("hidden") is True:
            continue
        model_id = str(item.get("id") or item.get("model") or item.get("slug") or "").strip()
        if not model_id or model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        display_name = str(item.get("displayName") or item.get("display_name") or "").strip() or None
        is_default = bool(item.get("isDefault"))
        models.append(
            ModelEntry(
                id=model_id,
                display_name=display_name,
                is_default=is_default,
            )
        )

    return models


def parse_codex_cache_models(payload: dict[str, Any]) -> list[ModelEntry]:
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return []
    models: list[ModelEntry] = []
    seen_ids: set[str] = set()
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        if item.get("visibility") == "hide":
            continue
        if item.get("supported_in_api") is False:
            continue
        model_id = str(item.get("slug") or item.get("id") or "").strip()
        if not model_id or model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        display_name = str(item.get("display_name") or item.get("displayName") or "").strip() or None
        models.append(ModelEntry(id=model_id, display_name=display_name))
    return models


def _load_codex_models_cache(codex_home: str | None = None) -> list[ModelEntry]:
    base_dir = codex_home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    cache_path = os.path.join(os.path.abspath(os.path.expanduser(base_dir)), "models_cache.json")
    if not os.path.isfile(cache_path):
        return []
    with open(cache_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        return []
    return parse_codex_cache_models(payload)


def _fetch_codex_models_app_server(binary: str, timeout: float) -> list[ModelEntry]:
    process = subprocess.Popen(
        [binary, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        init_request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "maestro", "version": "0.1.0"}},
        }
        process.stdin.write(json.dumps(init_request) + "\n")
        process.stdin.flush()

        deadline = time.monotonic() + timeout
        request_id = 2
        next_cursor: str | None = None
        collected_items: list[dict[str, Any]] = []

        while True:
            list_params: dict[str, Any] = {}
            if next_cursor:
                list_params["cursor"] = next_cursor
            list_request = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "model/list",
                "params": list_params,
            }
            process.stdin.write(json.dumps(list_request) + "\n")
            process.stdin.flush()

            page_result: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                line = _readline_with_deadline(process.stdout, deadline)
                if line is None:
                    break
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if message.get("id") != request_id:
                    continue
                if "error" in message:
                    raise RuntimeError(str(message["error"]))
                raw_result = message.get("result")
                if isinstance(raw_result, dict):
                    page_result = raw_result
                break

            if page_result is None:
                raise RuntimeError("timed out waiting for codex model/list response")

            page_items = page_result.get("data")
            if isinstance(page_items, list):
                collected_items.extend(page_items)

            raw_cursor = page_result.get("nextCursor")
            if isinstance(raw_cursor, str) and raw_cursor:
                next_cursor = raw_cursor
                request_id += 1
                continue
            break

        models = parse_codex_app_server_models(collected_items)
        if not models:
            raise RuntimeError("codex model/list returned no models")
        return models
    finally:
        _terminate_process_group(process)


def fetch_codex_models(
    binary: str = "codex",
    timeout: float = 20.0,
    codex_home: str | None = None,
) -> list[ModelEntry]:
    try:
        return _fetch_codex_models_app_server(binary=binary, timeout=timeout)
    except Exception as primary_error:
        cached = _load_codex_models_cache(codex_home=codex_home)
        if cached:
            return cached
        raise primary_error


def parse_opencode_models(output: str) -> list[ModelEntry]:
    cleaned = _strip_ansi(output)
    models: list[ModelEntry] = []
    seen_ids: set[str] = set()

    for raw_line in cleaned.splitlines():
        if "\r" in raw_line:
            raw_line = raw_line.rsplit("\r", 1)[-1]
        stripped = raw_line.strip()
        if not stripped or " " in stripped or "/" not in stripped:
            continue
        if stripped in seen_ids:
            continue
        seen_ids.add(stripped)
        models.append(ModelEntry(id=stripped))

    return models


def fetch_opencode_models(binary: str = "opencode", timeout: float = 20.0) -> list[ModelEntry]:
    completed = subprocess.run(
        [binary, "models"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    models = parse_opencode_models(completed.stdout)
    if not models:
        raise RuntimeError("opencode models returned no models")
    return models


def parse_pi_models(output: str) -> list[ModelEntry]:
    cleaned = _strip_ansi(output)
    models: list[ModelEntry] = []
    seen_ids: set[str] = set()

    for raw_line in cleaned.splitlines():
        if "\r" in raw_line:
            raw_line = raw_line.rsplit("\r", 1)[-1]
        stripped = raw_line.strip()
        if not stripped:
            continue
        if set(stripped).issubset({"-", "=", "─", "━", " "}):
            continue
        parts = stripped.split()
        if len(parts) == 1:
            candidate = parts[0]
            if "/" not in candidate:
                continue
            model_id = candidate
        else:
            provider = parts[0]
            model_name = parts[1]
            if provider.lower() == "provider" and model_name.lower() in ("model", "id", "model-id"):
                continue
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", provider):
                continue
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$", model_name):
                continue
            if len(parts) >= 3 and parts[2].lower() in ("models", "available", "found"):
                continue
            if model_name.startswith(f"{provider}/"):
                model_id = model_name
            else:
                model_id = f"{provider}/{model_name}"
        if model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        models.append(ModelEntry(id=model_id))

    return models


def fetch_pi_models(binary: str = "pi", timeout: float = 20.0) -> list[ModelEntry]:
    completed = subprocess.run(
        [binary, "--list-models"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    models = parse_pi_models(completed.stdout)
    if not models:
        raise RuntimeError("pi --list-models returned no models")
    return models


def fetch_runner_models(
    tool: str,
    binary: str | None = None,
    timeout: float = 20.0,
) -> RunnerModels:
    normalized = tool.strip().lower()
    executable = binary or normalized
    resolved_binary = _resolve_executable(executable)
    if resolved_binary is None:
        return RunnerModels(
            tool=normalized,
            binary=executable,
            error=f"binary not found: {executable}",
        )

    try:
        if normalized == "agy":
            models = fetch_agy_models(binary=resolved_binary, timeout=timeout)
        elif normalized == "claude":
            models = fetch_claude_models(binary=resolved_binary, timeout=timeout)
        elif normalized == "codex":
            models = fetch_codex_models(binary=resolved_binary, timeout=timeout)
        elif normalized == "opencode":
            models = fetch_opencode_models(binary=resolved_binary, timeout=timeout)
        elif normalized == "pi":
            models = fetch_pi_models(binary=resolved_binary, timeout=timeout)
        else:
            return RunnerModels(
                tool=normalized,
                binary=executable,
                error=f"unsupported tool: {tool}",
            )
        return RunnerModels(tool=normalized, binary=executable, models=models)
    except Exception as error:
        return RunnerModels(tool=normalized, binary=executable, error=str(error))


def _resolve_executable(binary: str) -> str | None:
    expanded = os.path.expanduser(binary)
    if os.path.sep in expanded:
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return os.path.abspath(expanded)
        return None
    return shutil.which(expanded)


def collect_models(
    tools: Iterable[str] | None = None,
    binaries: Mapping[str, str] | None = None,
    timeout: float = 20.0,
    progress: bool = False,
) -> list[RunnerModels]:
    tool_list = [item.strip().lower() for item in (DEFAULT_INSPECT_TOOLS if tools is None else tools) if item.strip()]
    binary_map = dict(binaries or {})
    results_by_tool: dict[str, RunnerModels] = {}

    total = len(tool_list)
    completed_count = 0
    if tool_list:
        with ThreadPoolExecutor(max_workers=len(tool_list)) as pool:
            pending = {
                pool.submit(fetch_runner_models, tool, binary_map.get(tool), timeout): tool
                for tool in tool_list
            }
            for future in as_completed(pending):
                tool = pending[future]
                result = future.result()
                results_by_tool[tool] = result
                completed_count += 1
                if progress:
                    if result.error:
                        print(f"[{completed_count}/{total}] {tool}: error ({result.error})", file=sys.stderr)
                    else:
                        print(f"[{completed_count}/{total}] {tool}: {len(result.models)} models", file=sys.stderr)

    return [results_by_tool[tool] for tool in tool_list]


def _format_toml_string_array(values: list[str]) -> str:
    encoded = ", ".join(json.dumps(value) for value in values)
    return f"models = [{encoded}]"


def format_models_text(results: list[RunnerModels]) -> str:
    sections: list[str] = []
    for result in results:
        lines: list[str] = []
        if result.error:
            lines.append(f"[runners.{result.tool}] (error)")
            lines.append(f"  {result.error}")
            sections.append("\n".join(lines))
            continue

        lines.append(f"[runners.{result.tool}] ({len(result.models)} models)")
        id_width = max((len(entry.id) for entry in result.models), default=0)
        for entry in result.models:
            annotations: list[str] = []
            if entry.alias:
                annotations.append(f"alias: {entry.alias}")
            if entry.is_default:
                annotations.append("default")
            meta = f" ({', '.join(annotations)})" if annotations else ""
            label = f"{entry.display_name or ''}{meta}".strip()
            if label:
                lines.append(f"  {entry.id.ljust(id_width)}  {label}")
            else:
                lines.append(f"  {entry.id}")
        lines.append(_format_toml_string_array([entry.id for entry in result.models]))
        sections.append("\n".join(lines))

    return "\n\n".join(sections)


def format_models_toml(results: list[RunnerModels]) -> str:
    sections: list[str] = []
    for result in results:
        if result.error:
            continue
        lines = [
            f"[runners.{result.tool}]",
            _format_toml_string_array([entry.id for entry in result.models]),
        ]
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def _resolve_binaries_from_config(config_path: str | None) -> dict[str, str]:
    resolved_path = resolve_config_path(config_path)
    if not os.path.isfile(resolved_path):
        if config_path is not None:
            raise FileNotFoundError(f"Configuration file not found: {resolved_path}")
        return {}
    config = load_config(resolved_path)
    return {name: runner_cfg.binary for name, runner_cfg in config.runners.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="maestro.inspect_models",
        description="Dump available models from agy, claude, codex, opencode, and pi for building maestro.toml",
    )
    parser.add_argument("--config", default=None, help="Optional path to maestro.toml")
    parser.add_argument(
        "--tools",
        default=",".join(DEFAULT_INSPECT_TOOLS),
        help="Comma-separated tools to inspect (default: agy,claude,codex,opencode,pi)",
    )
    parser.add_argument(
        "--toml",
        action="store_true",
        help="Print TOML [runners.<tool>] models arrays only",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Per-tool timeout in seconds (default: 20)",
    )
    parsed_args = parser.parse_args(argv)

    try:
        binaries = _resolve_binaries_from_config(parsed_args.config)
    except Exception as error:
        print(f"Failed to load config: {error}", file=sys.stderr)
        return 1

    requested_tools = [item.strip() for item in parsed_args.tools.split(",") if item.strip()]
    results = collect_models(
        tools=requested_tools,
        binaries=binaries,
        timeout=parsed_args.timeout,
        progress=True,
    )

    rendered = format_models_toml(results) if parsed_args.toml else format_models_text(results)
    if rendered:
        print(rendered)

    return 1 if any(result.error is not None for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
