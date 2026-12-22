from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel

from maestro.config import MaestroConfig, ResolvedRepo
from maestro.history import (
    RunDetail,
    RunMetadata,
    find_run_files,
    get_run_detail,
    list_runs,
    load_run_metadata,
)
from maestro.job_queue import QueuedJob, QueuedJobMode, RepoQueueState
from maestro.repo_files import (
    AdvanceArrowResult,
    load_persisted_state,
    parse_prompt_file,
    scan_repo_state,
)
from maestro.repo_mutations import advance_arrow
from maestro.runner import (
    NoActiveRunError,
    RepoBusyError,
    RunManager,
    UnknownRunnerError,
)


TriggerStatus = Literal["STARTED", "FILE_COMPLETE", "NO_PROMPT_FILES", "NO_ARROW_SET"]
InputAction = Literal["accept", "reject", "enter", "ctrl_c"]
CONTINUATION_ACTION_TEXT: dict[str, str] = {
    "accept": "yes",
    "reject": "no",
}


class RunCurrentRequest(BaseModel):
    runner: str
    model: str | None = None
    target_file: str | None = None
    initialize_if_unset: bool = True


class AdvanceAndRunRequest(BaseModel):
    runner: str
    model: str | None = None
    target_file: str | None = None
    advance_to_next_file: bool = False


class FeedbackRequest(BaseModel):
    runner: str
    model: str | None = None
    prompt: str
    continue_session: bool = False


class RunTriggerResponse(BaseModel):
    status: TriggerStatus
    run: RunMetadata | None = None
    advance_result: AdvanceArrowResult | None = None
    message: str | None = None


class StopRunRequest(BaseModel):
    force: bool = False


class StopRunResponse(BaseModel):
    stopped: bool
    run: RunMetadata | None = None


class RunInputRequest(BaseModel):
    text: str | None = None
    append_newline: bool = True
    action: InputAction | None = None


class RunInputResponse(BaseModel):
    mode: Literal["pty_input", "continuation"]
    run: RunMetadata
    continued_from_run_id: str | None = None


class InterruptRunRequest(BaseModel):
    prompt: str


class InterruptRunResponse(BaseModel):
    interrupted_run: RunMetadata
    run: RunMetadata


class QueueJobRequest(BaseModel):
    mode: QueuedJobMode
    runner: str
    model: str | None = None
    prompt: str | None = None
    target_file: str | None = None
    advance_to_next_file: bool = False
    initialize_if_unset: bool = True
    continue_session: bool = False


class QueueJobResponse(BaseModel):
    status: Literal["STARTED", "QUEUED", "SKIPPED"]
    run: RunMetadata | None = None
    job: QueuedJob | None = None
    queue: RepoQueueState
    message: str | None = None


class QueueMutationResponse(BaseModel):
    removed: int
    queue: RepoQueueState


def _get_config(request: Request) -> MaestroConfig:
    return request.app.state.config


def _get_run_manager(request: Request) -> RunManager:
    return request.app.state.run_manager


def _resolve_repo_or_404(config: MaestroConfig, repo_id: str) -> ResolvedRepo:
    repositories = config.resolve_repositories(strict=False)
    for repo in repositories:
        if repo.slug == repo_id:
            return repo
    raise HTTPException(status_code=404, detail=f"Repository not found: {repo_id}")


def _validate_runner_or_400(config: MaestroConfig, runner_name: str) -> None:
    if runner_name not in config.runners:
        raise HTTPException(status_code=400, detail=f"Unknown runner: {runner_name}")


def build_runs_router() -> APIRouter:
    router = APIRouter(prefix="/api/repos/{repo_id}", tags=["runs"])

    @router.get("/runs", response_model=list[RunMetadata])
    def api_list_runs(repo_id: str, request: Request) -> list[RunMetadata]:
        config = _get_config(request)
        repo = _resolve_repo_or_404(config, repo_id)
        repo_state_dir = config.repo_state_dir(repo.slug)
        return list_runs(repo_state_dir)

    @router.get("/runs/{run_id}", response_model=RunDetail)
    def api_get_run_detail(repo_id: str, run_id: str, request: Request) -> RunDetail:
        config = _get_config(request)
        repo = _resolve_repo_or_404(config, repo_id)
        repo_state_dir = config.repo_state_dir(repo.slug)
        detail = get_run_detail(repo_state_dir, run_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        return detail

    @router.post("/run-current", response_model=RunTriggerResponse)
    def api_run_current(
        repo_id: str,
        body: RunCurrentRequest,
        request: Request,
    ) -> RunTriggerResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        _validate_runner_or_400(config, body.runner)

        try:
            run_manager.ensure_repo_idle(repo.slug)
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

        repo_state_dir = config.repo_state_dir(repo.slug)
        prompt_rel_path: str | None = None
        prompt_line: int | None = None
        prompt_text: str | None = None
        advance_result: AdvanceArrowResult | None = None

        if body.target_file is not None:
            persisted = load_persisted_state(repo_state_dir)
            try:
                parsed_file = parse_prompt_file(
                    repo.path,
                    body.target_file,
                    completed_files=set(persisted.completed_files),
                    remembered_arrow_style=persisted.arrow_styles.get(body.target_file),
                )
            except (FileNotFoundError, ValueError) as error:
                raise HTTPException(status_code=404, detail=str(error)) from error

            if parsed_file.current_line is not None and parsed_file.current_prompt:
                prompt_rel_path = parsed_file.rel_path
                prompt_line = parsed_file.current_line
                prompt_text = parsed_file.current_prompt
            elif not body.initialize_if_unset:
                return RunTriggerResponse(
                    status="NO_ARROW_SET",
                    message=f"No arrow is set in {parsed_file.rel_path}. Advance to initialize line 1.",
                )
            else:
                advance_result = advance_arrow(
                    repo.path,
                    target_file=parsed_file.rel_path,
                    state_dir=repo_state_dir,
                    prompt_file=repo.prompt_file,
                )
                if advance_result.action == "file_completed":
                    return RunTriggerResponse(
                        status="FILE_COMPLETE",
                        advance_result=advance_result,
                        message=f"File completed: {advance_result.completed_file}",
                    )
                prompt_rel_path = advance_result.active_file
                prompt_line = advance_result.current_line
                prompt_text = advance_result.current_prompt
        else:
            repo_state = scan_repo_state(
                repo.path,
                state_dir=repo_state_dir,
                prompt_file=repo.prompt_file,
                markdown_dir=repo.markdown_dir,
            )
            if not repo_state.prompt_files:
                return RunTriggerResponse(
                    status="NO_PROMPT_FILES",
                    message="No prompt files found in repository.",
                )
            if repo_state.active_prompt_file and repo_state.current_prompt:
                prompt_rel_path = repo_state.active_prompt_file
                prompt_line = repo_state.current_line
                prompt_text = repo_state.current_prompt
            elif not body.initialize_if_unset:
                return RunTriggerResponse(
                    status="NO_ARROW_SET",
                    message="No arrow is currently set. Advance to initialize line 1.",
                )
            else:
                advance_result = advance_arrow(
                    repo.path,
                    target_file=None,
                    state_dir=repo_state_dir,
                    prompt_file=repo.prompt_file,
                )
                if advance_result.action == "no_prompt_files":
                    return RunTriggerResponse(
                        status="NO_PROMPT_FILES",
                        advance_result=advance_result,
                        message="No prompt files found in repository.",
                    )
                if advance_result.action == "file_completed":
                    return RunTriggerResponse(
                        status="FILE_COMPLETE",
                        advance_result=advance_result,
                        message=f"File completed: {advance_result.completed_file}",
                    )
                prompt_rel_path = advance_result.active_file
                prompt_line = advance_result.current_line
                prompt_text = advance_result.current_prompt

        if not prompt_text:
            return RunTriggerResponse(
                status="FILE_COMPLETE",
                advance_result=advance_result,
                message="No executable prompt text found.",
            )

        try:
            run_metadata = run_manager.start_run(
                repo=repo,
                runner_name=body.runner,
                prompt_text=prompt_text,
                mode="run_current",
                model=body.model,
                prompt_rel_path=prompt_rel_path,
                prompt_line=prompt_line,
            )
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except UnknownRunnerError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except OSError as error:
            raise HTTPException(status_code=500, detail=f"Failed to launch runner: {error}") from error

        return RunTriggerResponse(
            status="STARTED",
            run=run_metadata,
            advance_result=advance_result,
        )

    @router.post("/advance-and-run", response_model=RunTriggerResponse)
    def api_advance_and_run(
        repo_id: str,
        body: AdvanceAndRunRequest,
        request: Request,
    ) -> RunTriggerResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        _validate_runner_or_400(config, body.runner)

        try:
            run_manager.ensure_repo_idle(repo.slug)
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

        repo_state_dir = config.repo_state_dir(repo.slug)
        try:
            advance_result = advance_arrow(
                repo.path,
                target_file=body.target_file,
                state_dir=repo_state_dir,
                advance_to_next_file=body.advance_to_next_file,
                prompt_file=repo.prompt_file,
            )
        except (FileNotFoundError, ValueError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

        if advance_result.action == "no_prompt_files":
            return RunTriggerResponse(
                status="NO_PROMPT_FILES",
                advance_result=advance_result,
                message="No prompt files found in repository.",
            )

        if advance_result.action == "file_completed" or not advance_result.current_prompt:
            return RunTriggerResponse(
                status="FILE_COMPLETE",
                advance_result=advance_result,
                message=f"File completed: {advance_result.completed_file}",
            )

        try:
            run_metadata = run_manager.start_run(
                repo=repo,
                runner_name=body.runner,
                prompt_text=advance_result.current_prompt,
                mode="advance_and_run",
                model=body.model,
                prompt_rel_path=advance_result.active_file,
                prompt_line=advance_result.current_line,
            )
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except UnknownRunnerError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except OSError as error:
            raise HTTPException(status_code=500, detail=f"Failed to launch runner: {error}") from error

        return RunTriggerResponse(
            status="STARTED",
            run=run_metadata,
            advance_result=advance_result,
        )

    @router.post("/feedback", response_model=RunTriggerResponse)
    def api_feedback(
        repo_id: str,
        body: FeedbackRequest,
        request: Request,
    ) -> RunTriggerResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        _validate_runner_or_400(config, body.runner)

        cleaned_prompt = body.prompt.strip()
        if not cleaned_prompt:
            raise HTTPException(status_code=400, detail="Feedback prompt must not be empty")

        try:
            run_metadata = run_manager.start_run(
                repo=repo,
                runner_name=body.runner,
                prompt_text=cleaned_prompt,
                mode="feedback",
                model=body.model,
                continue_session=body.continue_session,
            )
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except UnknownRunnerError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except OSError as error:
            raise HTTPException(status_code=500, detail=f"Failed to launch runner: {error}") from error

        return RunTriggerResponse(
            status="STARTED",
            run=run_metadata,
        )

    @router.post("/runs/{run_id}/input", response_model=RunInputResponse)
    def api_send_run_input(
        repo_id: str,
        run_id: str,
        body: RunInputRequest,
        request: Request,
    ) -> RunInputResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)

        if body.text is not None and body.action is not None:
            raise HTTPException(status_code=400, detail="Provide either 'text' or 'action', not both")
        if body.text is None and body.action is None:
            raise HTTPException(status_code=400, detail="Provide either 'text' or 'action'")

        active_run = run_manager.get_active_run_handle(repo.slug)
        if active_run is not None and active_run.metadata.run_id == run_id:
            try:
                if body.action is not None:
                    active_run.send_action(body.action)
                else:
                    if body.text == "" and not body.append_newline:
                        raise HTTPException(
                            status_code=400,
                            detail="Input text must not be empty when append_newline is false",
                        )
                    active_run.send_input(body.text, append_newline=body.append_newline)
            except NoActiveRunError as error:
                raise HTTPException(status_code=409, detail=str(error)) from error
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error

            updated_run = run_manager.get_active_run(repo.slug)
            if updated_run is None:
                updated_run = active_run.metadata.model_copy(deep=True)
            return RunInputResponse(mode="pty_input", run=updated_run)

        repo_state_dir = config.repo_state_dir(repo.slug)
        located = find_run_files(repo_state_dir, run_id)
        if located is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")

        previous_run = load_run_metadata(located[1])
        if previous_run.status not in ("needs_input", "failed"):
            raise HTTPException(
                status_code=409,
                detail=f"Run '{run_id}' is in '{previous_run.status}' state and is not accepting input",
            )

        try:
            run_manager.ensure_repo_idle(repo.slug)
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

        if body.action is not None:
            mapped_reply = CONTINUATION_ACTION_TEXT.get(body.action)
            if mapped_reply is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"Action '{body.action}' is only valid for an active interactive run",
                )
            reply_text = mapped_reply
        else:
            reply_text = body.text.strip()
            if not reply_text:
                raise HTTPException(status_code=400, detail="Reply text must not be empty")

        try:
            continued_run = run_manager.continue_run(
                repo=repo,
                previous_run=previous_run,
                reply_text=reply_text,
            )
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except UnknownRunnerError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except OSError as error:
            raise HTTPException(status_code=500, detail=f"Failed to launch runner: {error}") from error

        return RunInputResponse(
            mode="continuation",
            run=continued_run,
            continued_from_run_id=run_id,
        )

    @router.post("/runs/{run_id}/interrupt", response_model=InterruptRunResponse)
    def api_interrupt_run(
        repo_id: str,
        run_id: str,
        body: InterruptRunRequest,
        request: Request,
    ) -> InterruptRunResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)

        cleaned_prompt = body.prompt.strip()
        if not cleaned_prompt:
            raise HTTPException(status_code=400, detail="Prompt must not be empty")

        active_run = run_manager.get_active_run(repo.slug)
        if active_run is None or active_run.run_id != run_id:
            repo_state_dir = config.repo_state_dir(repo.slug)
            located = find_run_files(repo_state_dir, run_id)
            if located is None:
                raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
            existing = load_run_metadata(located[1])
            raise HTTPException(
                status_code=409,
                detail=f"Run '{run_id}' is not currently running (status: '{existing.status}')",
            )

        try:
            interrupted_run, continued_run = run_manager.interrupt_and_continue(
                repo=repo,
                run_id=run_id,
                prompt_text=cleaned_prompt,
            )
        except NoActiveRunError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except RepoBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except UnknownRunnerError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except OSError as error:
            raise HTTPException(status_code=500, detail=f"Failed to launch runner: {error}") from error

        return InterruptRunResponse(
            interrupted_run=interrupted_run,
            run=continued_run,
        )

    @router.get("/queue", response_model=RepoQueueState)
    def api_get_queue(repo_id: str, request: Request) -> RepoQueueState:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        return run_manager.get_queue_state(repo.slug)

    @router.post("/queue", response_model=QueueJobResponse)
    def api_enqueue_job(
        repo_id: str,
        body: QueueJobRequest,
        request: Request,
    ) -> QueueJobResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        _validate_runner_or_400(config, body.runner)

        if body.mode == "feedback" and not (body.prompt and body.prompt.strip()):
            raise HTTPException(status_code=400, detail="Feedback prompt must not be empty")

        try:
            outcome, started_run, queued_job, message = run_manager.enqueue_or_start_job(
                repo,
                mode=body.mode,
                runner_name=body.runner,
                model=body.model,
                prompt=body.prompt.strip() if body.prompt else None,
                target_file=body.target_file,
                advance_to_next_file=body.advance_to_next_file,
                initialize_if_unset=body.initialize_if_unset,
                continue_session=body.continue_session,
            )
        except UnknownRunnerError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except OSError as error:
            raise HTTPException(status_code=500, detail=f"Failed to launch runner: {error}") from error

        return QueueJobResponse(
            status=outcome,
            run=started_run,
            job=queued_job,
            queue=run_manager.get_queue_state(repo.slug),
            message=message,
        )

    @router.delete("/queue/{job_id}", response_model=QueueMutationResponse)
    def api_remove_queued_job(
        repo_id: str,
        job_id: str,
        request: Request,
    ) -> QueueMutationResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        removed = 1 if run_manager.remove_queued_job(repo.slug, job_id) else 0
        if removed == 0:
            raise HTTPException(status_code=404, detail=f"Queued job not found: {job_id}")
        return QueueMutationResponse(
            removed=removed,
            queue=run_manager.get_queue_state(repo.slug),
        )

    @router.delete("/queue", response_model=QueueMutationResponse)
    def api_clear_queue(repo_id: str, request: Request) -> QueueMutationResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        removed = run_manager.clear_queue(repo.slug)
        return QueueMutationResponse(
            removed=removed,
            queue=run_manager.get_queue_state(repo.slug),
        )

    @router.post("/queue/resume", response_model=QueueJobResponse)
    def api_resume_queue(repo_id: str, request: Request) -> QueueJobResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        started_run = run_manager.resume_queue(repo)
        queue_state = run_manager.get_queue_state(repo.slug)
        if started_run is not None:
            return QueueJobResponse(status="STARTED", run=started_run, queue=queue_state)
        return QueueJobResponse(
            status="SKIPPED",
            queue=queue_state,
            message=queue_state.pause_reason or "No queued jobs to start.",
        )

    @router.post("/stop", response_model=StopRunResponse)
    def api_stop_run(
        repo_id: str,
        request: Request,
        body: StopRunRequest | None = Body(default=None),
    ) -> StopRunResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        force_kill = bool(body.force) if body is not None else False
        stopped_run = run_manager.stop_run(repo.slug, force=force_kill)
        return StopRunResponse(stopped=stopped_run is not None, run=stopped_run)

    @router.post("/dismiss", response_model=StopRunResponse)
    def api_dismiss_run(repo_id: str, request: Request) -> StopRunResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        dismissed = run_manager.dismiss_last_run(repo.slug)
        return StopRunResponse(stopped=dismissed is not None, run=dismissed)

    return router
