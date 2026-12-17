from __future__ import annotations

import threading
from typing import Literal
import uuid

from pydantic import BaseModel, Field

from maestro.history import format_iso_utc, utc_now


QueuedJobMode = Literal["run_current", "advance_and_run", "feedback"]


class QueuedJob(BaseModel):
    job_id: str
    repo_id: str
    created_at: str
    mode: QueuedJobMode
    runner: str
    model: str | None = None
    prompt: str | None = None
    target_file: str | None = None
    advance_to_next_file: bool = False
    initialize_if_unset: bool = True
    continue_session: bool = False
    label: str = ""


class RepoQueueState(BaseModel):
    repo_id: str
    paused: bool = False
    pause_reason: str | None = None
    items: list[QueuedJob] = Field(default_factory=list)


def build_job_label(
    mode: QueuedJobMode,
    target_file: str | None = None,
    prompt: str | None = None,
) -> str:
    if mode == "feedback":
        snippet = " ".join((prompt or "").split())
        if len(snippet) > 80:
            snippet = f"{snippet[:77]}..."
        return f"Feedback: {snippet}" if snippet else "Feedback"
    file_suffix = f" ({target_file})" if target_file else ""
    if mode == "advance_and_run":
        return f"Advance & Run{file_suffix}"
    return f"Run Current{file_suffix}"


class JobQueueStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queues: dict[str, list[QueuedJob]] = {}
        self._paused: dict[str, str | None] = {}

    def enqueue(
        self,
        *,
        repo_id: str,
        mode: QueuedJobMode,
        runner: str,
        model: str | None = None,
        prompt: str | None = None,
        target_file: str | None = None,
        advance_to_next_file: bool = False,
        initialize_if_unset: bool = True,
        continue_session: bool = False,
    ) -> QueuedJob:
        job = QueuedJob(
            job_id=uuid.uuid4().hex[:10],
            repo_id=repo_id,
            created_at=format_iso_utc(utc_now()),
            mode=mode,
            runner=runner,
            model=model,
            prompt=prompt,
            target_file=target_file,
            advance_to_next_file=advance_to_next_file,
            initialize_if_unset=initialize_if_unset,
            continue_session=continue_session,
            label=build_job_label(mode, target_file=target_file, prompt=prompt),
        )
        with self._lock:
            self._queues.setdefault(repo_id, []).append(job)
        return job.model_copy(deep=True)

    def get_state(self, repo_id: str) -> RepoQueueState:
        with self._lock:
            items = [item.model_copy(deep=True) for item in self._queues.get(repo_id, [])]
            is_paused = repo_id in self._paused
            reason = self._paused.get(repo_id)
        return RepoQueueState(
            repo_id=repo_id,
            paused=is_paused,
            pause_reason=reason,
            items=items,
        )

    def pop_next(self, repo_id: str) -> QueuedJob | None:
        with self._lock:
            if repo_id in self._paused:
                return None
            queue = self._queues.get(repo_id)
            if not queue:
                return None
            return queue.pop(0).model_copy(deep=True)

    def remove(self, repo_id: str, job_id: str) -> bool:
        with self._lock:
            queue = self._queues.get(repo_id)
            if not queue:
                return False
            for idx, item in enumerate(queue):
                if item.job_id == job_id:
                    queue.pop(idx)
                    if not queue and repo_id in self._paused:
                        del self._paused[repo_id]
                    return True
            return False

    def clear(self, repo_id: str) -> int:
        with self._lock:
            queue = self._queues.pop(repo_id, [])
            self._paused.pop(repo_id, None)
            return len(queue)

    def pause(self, repo_id: str, reason: str) -> None:
        with self._lock:
            if self._queues.get(repo_id):
                self._paused[repo_id] = reason

    def resume(self, repo_id: str) -> None:
        with self._lock:
            self._paused.pop(repo_id, None)

    def count(self, repo_id: str) -> int:
        with self._lock:
            return len(self._queues.get(repo_id, []))
