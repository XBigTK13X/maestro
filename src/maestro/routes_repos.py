from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from maestro.config import MaestroConfig, ResolvedRepo
from maestro.history import RunMetadata, list_runs
from maestro.job_queue import RepoQueueState
from maestro.repo_files import (
    AdvanceArrowResult,
    MarkdownFileState,
    PromptFileState,
    RepoFileState,
    scan_repo_state,
)
from maestro.repo_mutations import advance_arrow, set_arrow, toggle_markdown_checkbox
from maestro.runner import RunManager


RepoBadgeStatus = Literal["IDLE", "RUNNING", "WAITING_INPUT", "NEEDS_INPUT", "FAILED"]


class RunnerInfo(BaseModel):
    name: str
    binary: str
    models: list[str] = Field(default_factory=list)
    default_model: str | None = None


class RepoSummary(BaseModel):
    slug: str
    name: str
    title: str | None = None
    path: str
    status: RepoBadgeStatus
    active_run: RunMetadata | None = None
    last_run: RunMetadata | None = None
    active_prompt_file: str | None = None
    current_line: int | None = None
    current_prompt: str | None = None
    next_prompt: str | None = None
    remaining_prompts: int = 0
    prompt_file_count: int = 0
    markdown_file_count: int = 0
    queued_count: int = 0
    default_runner: str | None = None
    default_model: str | None = None


class RepoDetailResponse(BaseModel):
    repo: ResolvedRepo
    status: RepoBadgeStatus
    active_run: RunMetadata | None = None
    last_run: RunMetadata | None = None
    files: RepoFileState
    queue: RepoQueueState = Field(default_factory=lambda: RepoQueueState(repo_id=""))


class RepoStatusResponse(BaseModel):
    repo_id: str
    repo_name: str
    status: RepoBadgeStatus
    active_run_id: str | None = None
    last_run_id: str | None = None
    runner: str | None = None
    pending_prompt: str | None = None
    suggested_actions: list[str] = Field(default_factory=list)


class AdvanceArrowRequest(BaseModel):
    target_file: str | None = None
    advance_to_next_file: bool = False


class SetArrowRequest(BaseModel):
    rel_path: str
    line_number: int


class ToggleMarkdownCheckboxRequest(BaseModel):
    rel_path: str
    line_number: int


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


def _compute_repo_status(
    config: MaestroConfig,
    run_manager: RunManager,
    repo: ResolvedRepo,
) -> tuple[RepoBadgeStatus, RunMetadata | None, RunMetadata | None]:
    active_run = run_manager.get_active_run(repo.slug)
    repo_state_dir = config.repo_state_dir(repo.slug)
    runs = list_runs(repo_state_dir)
    last_run = runs[0] if runs else None

    if active_run is not None:
        if active_run.status == "waiting_input":
            return "WAITING_INPUT", active_run, last_run
        return "RUNNING", active_run, last_run
    if last_run is not None and last_run.status == "needs_input":
        return "NEEDS_INPUT", None, last_run
    if last_run is not None and last_run.status == "failed":
        return "FAILED", None, last_run
    return "IDLE", None, last_run


def _scan_repo(config: MaestroConfig, repo: ResolvedRepo) -> RepoFileState:
    return scan_repo_state(
        repo.path,
        state_dir=config.repo_state_dir(repo.slug),
        prompt_file=repo.prompt_file,
        markdown_dir=repo.markdown_dir,
    )


def build_repos_router() -> APIRouter:
    router = APIRouter(prefix="/api", tags=["repos"])

    @router.get("/runners", response_model=list[RunnerInfo])
    def api_list_runners(request: Request) -> list[RunnerInfo]:
        config = _get_config(request)
        items: list[RunnerInfo] = []
        for runner_name, runner_cfg in config.runners.items():
            items.append(
                RunnerInfo(
                    name=runner_name,
                    binary=runner_cfg.binary,
                    models=list(runner_cfg.models),
                    default_model=runner_cfg.effective_default_model(),
                )
            )
        return items

    @router.get("/repos", response_model=list[RepoSummary])
    def api_list_repos(request: Request, response: Response) -> list[RepoSummary]:
        response.headers["Cache-Control"] = "no-store"
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repositories = config.resolve_repositories(strict=False)
        summaries: list[RepoSummary] = []

        for repo in repositories:
            status, active_run, last_run = _compute_repo_status(config, run_manager, repo)
            try:
                repo_files = _scan_repo(config, repo)
            except FileNotFoundError:
                repo_files = RepoFileState(repo_path=repo.path)
            summaries.append(
                RepoSummary(
                    slug=repo.slug,
                    name=repo.name,
                    title=repo.title,
                    path=repo.path,
                    status=status,
                    active_run=active_run,
                    last_run=last_run,
                    active_prompt_file=repo_files.active_prompt_file,
                    current_line=repo_files.current_line,
                    current_prompt=repo_files.current_prompt,
                    next_prompt=repo_files.next_prompt,
                    remaining_prompts=repo_files.remaining_prompts,
                    prompt_file_count=len(repo_files.prompt_files),
                    markdown_file_count=len(repo_files.markdown_files),
                    queued_count=len(run_manager.get_queue_state(repo.slug).items),
                    default_runner=repo.default_runner,
                    default_model=repo.default_model,
                )
            )

        return summaries

    @router.get("/repos/{repo_id}/status", response_model=RepoStatusResponse)
    def api_get_repo_status(repo_id: str, request: Request) -> RepoStatusResponse:
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        status, active_run, last_run = _compute_repo_status(config, run_manager, repo)

        active_run_id = active_run.run_id if active_run is not None else None
        last_run_id = last_run.run_id if last_run is not None else None
        pending_prompt: str | None = None
        suggested_actions: list[str] = []
        runner_name: str | None = None

        if active_run is not None:
            runner_name = active_run.runner
            if status == "WAITING_INPUT":
                pending_prompt = active_run.pending_prompt
                suggested_actions = list(active_run.suggested_actions)
        elif last_run is not None:
            runner_name = last_run.runner
            if status == "NEEDS_INPUT":
                pending_prompt = last_run.pending_prompt
                suggested_actions = list(last_run.suggested_actions)

        return RepoStatusResponse(
            repo_id=repo.slug,
            repo_name=repo.name,
            status=status,
            active_run_id=active_run_id,
            last_run_id=last_run_id,
            runner=runner_name,
            pending_prompt=pending_prompt,
            suggested_actions=suggested_actions,
        )

    @router.get("/repos/{repo_id}/state", response_model=RepoDetailResponse)
    def api_get_repo_state(repo_id: str, request: Request, response: Response) -> RepoDetailResponse:
        response.headers["Cache-Control"] = "no-store"
        config = _get_config(request)
        run_manager = _get_run_manager(request)
        repo = _resolve_repo_or_404(config, repo_id)
        status, active_run, last_run = _compute_repo_status(config, run_manager, repo)
        try:
            repo_files = _scan_repo(config, repo)
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return RepoDetailResponse(
            repo=repo,
            status=status,
            active_run=active_run,
            last_run=last_run,
            files=repo_files,
            queue=run_manager.get_queue_state(repo.slug),
        )

    @router.post("/repos/{repo_id}/arrow/advance", response_model=AdvanceArrowResult)
    def api_advance_arrow(
        repo_id: str,
        body: AdvanceArrowRequest,
        request: Request,
    ) -> AdvanceArrowResult:
        config = _get_config(request)
        repo = _resolve_repo_or_404(config, repo_id)
        try:
            return advance_arrow(
                repo.path,
                target_file=body.target_file,
                state_dir=config.repo_state_dir(repo.slug),
                advance_to_next_file=body.advance_to_next_file,
                prompt_file=repo.prompt_file,
            )
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @router.post("/repos/{repo_id}/arrow/set", response_model=PromptFileState)
    def api_set_arrow(
        repo_id: str,
        body: SetArrowRequest,
        request: Request,
    ) -> PromptFileState:
        config = _get_config(request)
        repo = _resolve_repo_or_404(config, repo_id)
        try:
            return set_arrow(
                repo.path,
                body.rel_path,
                body.line_number,
                state_dir=config.repo_state_dir(repo.slug),
            )
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @router.post("/repos/{repo_id}/markdown/toggle", response_model=MarkdownFileState)
    def api_toggle_markdown(
        repo_id: str,
        body: ToggleMarkdownCheckboxRequest,
        request: Request,
    ) -> MarkdownFileState:
        config = _get_config(request)
        repo = _resolve_repo_or_404(config, repo_id)
        try:
            return toggle_markdown_checkbox(
                repo.path,
                body.rel_path,
                body.line_number,
                state_dir=config.repo_state_dir(repo.slug),
            )
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    return router
