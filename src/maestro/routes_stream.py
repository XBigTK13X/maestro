from __future__ import annotations

import asyncio
import json
import os
import time
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from maestro.config import MaestroConfig, ResolvedRepo
from maestro.history import RunMetadata, find_run_files, load_run_metadata
from maestro.runner import RunManager


POLL_INTERVAL_SECONDS = 0.15
KEEPALIVE_INTERVAL_SECONDS = 15.0
LOG_READ_CHUNK_BYTES = 65536


def _resolve_repo_or_404(config: MaestroConfig, repo_id: str) -> ResolvedRepo:
    repositories = config.resolve_repositories(strict=False)
    for repo in repositories:
        if repo.slug == repo_id:
            return repo
    raise HTTPException(status_code=404, detail=f"Repository not found: {repo_id}")


def _format_sse_event(
    event_name: str,
    payload: dict,
    event_id: str | None = None,
) -> str:
    serialized = json.dumps(payload, ensure_ascii=False)
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_name}")
    lines.append(f"data: {serialized}")
    return "\n".join(lines) + "\n\n"


def _build_state_change_payload(previous_status: str, metadata: RunMetadata) -> dict:
    payload = metadata.model_dump()
    payload["previous_status"] = previous_status
    payload["state"] = metadata.status.upper()
    return payload


def _trim_incomplete_utf8_tail(raw_bytes: bytes) -> bytes:
    if not raw_bytes:
        return b""
    max_tail = min(3, len(raw_bytes))
    for tail_len in range(1, max_tail + 1):
        candidate_byte = raw_bytes[-tail_len]
        if (candidate_byte & 0xC0) == 0x80:
            continue
        if (candidate_byte & 0xE0) == 0xC0:
            expected_len = 2
        elif (candidate_byte & 0xF0) == 0xE0:
            expected_len = 3
        elif (candidate_byte & 0xF8) == 0xF0:
            expected_len = 4
        else:
            return raw_bytes
        if tail_len < expected_len:
            return raw_bytes[:-tail_len]
        return raw_bytes
    return raw_bytes


def _read_log_chunk(
    log_path: str,
    offset: int,
    max_bytes: int = LOG_READ_CHUNK_BYTES,
    allow_partial_utf8: bool = False,
) -> tuple[str, int]:
    if not os.path.isfile(log_path):
        return "", offset
    with open(log_path, "rb") as handle:
        handle.seek(offset)
        raw_bytes = handle.read(max_bytes)
    if not raw_bytes:
        return "", offset
    valid_bytes = raw_bytes if allow_partial_utf8 else _trim_incomplete_utf8_tail(raw_bytes)
    if not valid_bytes:
        return "", offset
    new_offset = offset + len(valid_bytes)
    return valid_bytes.decode("utf-8", errors="replace"), new_offset


def _parse_start_offset(request: Request, query_offset: int | None, log_path: str) -> int:
    start_offset = 0
    last_event_id = request.headers.get("last-event-id")
    if last_event_id is not None:
        try:
            parsed_offset = int(last_event_id.strip())
            if parsed_offset >= 0:
                start_offset = parsed_offset
        except ValueError:
            start_offset = 0
    elif query_offset is not None and query_offset >= 0:
        start_offset = query_offset
    if start_offset > 0 and os.path.isfile(log_path):
        file_size = os.path.getsize(log_path)
        if start_offset > file_size:
            start_offset = 0
    return start_offset


def build_stream_router() -> APIRouter:
    router = APIRouter(prefix="/api/repos/{repo_id}", tags=["stream"])

    @router.get("/runs/{run_id}/stream")
    async def api_stream_run(
        repo_id: str,
        run_id: str,
        request: Request,
        offset: int | None = Query(default=None, ge=0),
    ) -> StreamingResponse:
        config: MaestroConfig = request.app.state.config
        run_manager: RunManager = request.app.state.run_manager
        shutdown_event = getattr(request.app.state, "shutdown_event", None)
        repo = _resolve_repo_or_404(config, repo_id)
        repo_state_dir = config.repo_state_dir(repo.slug)

        located = find_run_files(repo_state_dir, run_id)
        if located is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        log_path, json_path = located
        start_offset = _parse_start_offset(request, offset, log_path)

        async def event_generator() -> AsyncIterator[str]:
            current_offset = start_offset
            last_activity = time.monotonic()

            active_snapshot = run_manager.get_active_run(repo.slug)
            if active_snapshot is not None and active_snapshot.run_id == run_id:
                initial_metadata = active_snapshot
            else:
                initial_metadata = load_run_metadata(json_path)
            last_status = initial_metadata.status
            last_pending_prompt = initial_metadata.pending_prompt
            yield _format_sse_event("meta", initial_metadata.model_dump())

            while True:
                if (shutdown_event is not None and shutdown_event.is_set()) or await request.is_disconnected():
                    break

                while True:
                    if shutdown_event is not None and shutdown_event.is_set():
                        return
                    chunk, next_offset = _read_log_chunk(log_path, current_offset)
                    if not chunk:
                        break
                    current_offset = next_offset
                    last_activity = time.monotonic()
                    yield _format_sse_event(
                        "log",
                        {"chunk": chunk, "offset": current_offset},
                        event_id=str(current_offset),
                    )

                active_run = run_manager.get_active_run(repo.slug)
                is_still_active = active_run is not None and active_run.run_id == run_id

                if is_still_active:
                    if (
                        active_run.status != last_status
                        or active_run.pending_prompt != last_pending_prompt
                    ):
                        state_payload = _build_state_change_payload(last_status, active_run)
                        last_status = active_run.status
                        last_pending_prompt = active_run.pending_prompt
                        last_activity = time.monotonic()
                        yield _format_sse_event("state_change", state_payload)
                else:
                    while True:
                        final_chunk, next_offset = _read_log_chunk(
                            log_path,
                            current_offset,
                            allow_partial_utf8=True,
                        )
                        if not final_chunk:
                            break
                        current_offset = next_offset
                        yield _format_sse_event(
                            "log",
                            {"chunk": final_chunk, "offset": current_offset},
                            event_id=str(current_offset),
                        )
                    final_metadata = load_run_metadata(json_path)
                    if (
                        final_metadata.status != last_status
                        or final_metadata.pending_prompt != last_pending_prompt
                    ):
                        state_payload = _build_state_change_payload(last_status, final_metadata)
                        last_status = final_metadata.status
                        last_pending_prompt = final_metadata.pending_prompt
                        yield _format_sse_event("state_change", state_payload)
                    yield _format_sse_event("done", final_metadata.model_dump())
                    break

                now = time.monotonic()
                if now - last_activity >= KEEPALIVE_INTERVAL_SECONDS:
                    last_activity = now
                    yield ": keepalive\n\n"

                await asyncio.sleep(POLL_INTERVAL_SECONDS)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router
