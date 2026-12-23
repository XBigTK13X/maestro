from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
import tomllib
from typing import Any

import tomli_w
from pydantic import BaseModel, Field, field_validator, model_validator


DEFAULT_CONFIG_FILENAME = "maestro.toml"
DEFAULT_STATE_DIR = "~/.local/state/maestro/runs"
SLUG_SANITIZE_PATTERN = re.compile(r"[^a-z0-9]+")


def _slugify(raw_name: str) -> str:
    slug = SLUG_SANITIZE_PATTERN.sub("-", raw_name.strip().lower()).strip("-")
    return slug or "repo"


def _expand_path(raw_path: str) -> str:
    return os.path.abspath(os.path.expanduser(raw_path))


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8420, ge=1, le=65535)


class RunnerIOConfig(BaseModel):
    idle_prompt_seconds: float = Field(default=3.0, gt=0.0)


class ProjectConfig(BaseModel):
    path: str
    title: str | None = None
    prompt_file: str | None = None
    markdown_dir: str | None = None
    default_runner: str | None = None
    default_model: str | None = None

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("project path must not be empty")
        return stripped

    @field_validator("title", "prompt_file", "markdown_dir", "default_runner", "default_model", mode="before")
    @classmethod
    def normalize_optional_string(cls, value: Any) -> str | None:
        if value is None:
            return None
        stripped = str(value).strip()
        return stripped or None


class ProjectsConfig(BaseModel):
    paths: list[ProjectConfig] = Field(default_factory=list)
    scan_dirs: list[str] = Field(default_factory=list)

    @field_validator("paths", mode="before")
    @classmethod
    def normalize_paths(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        normalized: list[Any] = []
        for entry in value:
            if isinstance(entry, str):
                normalized.append({"path": entry, "prompt_file": None, "markdown_dir": None})
            else:
                normalized.append(entry)
        return normalized


class RunnerConfig(BaseModel):
    binary: str
    default_flags: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    default_model: str | None = None

    @field_validator("binary")
    @classmethod
    def validate_binary(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("runner binary must not be empty")
        return stripped

    @model_validator(mode="after")
    def validate_default_model(self) -> RunnerConfig:
        if self.default_model and self.models and self.default_model not in self.models:
            raise ValueError(f"default_model '{self.default_model}' must be listed in models")
        return self

    def effective_default_model(self) -> str | None:
        if self.default_model:
            return self.default_model
        if self.models:
            return self.models[0]
        return None


class ResolvedRepo(BaseModel):
    slug: str
    name: str
    title: str | None = None
    path: str
    prompt_file: str | None = None
    markdown_dir: str | None = None
    default_runner: str | None = None
    default_model: str | None = None


def default_runners() -> dict[str, RunnerConfig]:
    return {
        "agy": RunnerConfig(
            binary="agy",
            default_flags=["--output-format", "stream-json"],
            models=["gemini-2.5-pro", "claude-sonnet-4-6", "gpt-5.4"],
        ),
        "claude": RunnerConfig(
            binary="claude",
            default_flags=[
                "--effort",
                "medium",
                "--permission-mode",
                "auto",
                "--output-format",
                "stream-json",
                "--input-format",
                "stream-json",
                "--permission-prompt-tool",
                "stdio",
                "--verbose",
            ],
            models=["claude-sonnet-4-6", "claude-opus-4-6"],
        ),
        "codex": RunnerConfig(
            binary="codex",
            default_flags=["--sandbox", "workspace-write"],
            models=["gpt-5.4", "o3"],
        ),
        "opencode": RunnerConfig(
            binary="opencode",
            default_flags=["--format", "json", "--auto"],
            models=[],
        ),
        "pi": RunnerConfig(
            binary="pi",
            default_flags=["--mode", "json"],
            models=[],
        ),
    }


class MaestroConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    state_dir: str = DEFAULT_STATE_DIR
    projects: ProjectsConfig = Field(default_factory=ProjectsConfig)
    runner_io: RunnerIOConfig = Field(default_factory=RunnerIOConfig)
    runners: dict[str, RunnerConfig] = Field(default_factory=default_runners)

    def expanded_state_dir(self) -> str:
        return _expand_path(self.state_dir)

    def repo_state_dir(self, repo_slug: str) -> str:
        return os.path.join(self.expanded_state_dir(), repo_slug)

    def validate_project_paths(self) -> list[str]:
        errors: list[str] = []
        for project in self.projects.paths:
            raw_path = project.path
            expanded = _expand_path(raw_path)
            if not os.path.exists(expanded):
                errors.append(f"Project path does not exist: {raw_path} ({expanded})")
            elif not os.path.isdir(expanded):
                errors.append(f"Project path is not a directory: {raw_path} ({expanded})")
        for raw_dir in self.projects.scan_dirs:
            expanded = _expand_path(raw_dir)
            if not os.path.exists(expanded):
                errors.append(f"Scan directory does not exist: {raw_dir} ({expanded})")
            elif not os.path.isdir(expanded):
                errors.append(f"Scan directory is not a directory: {raw_dir} ({expanded})")
        return errors

    def resolve_repositories(self, strict: bool = True) -> list[ResolvedRepo]:
        if strict:
            errors = self.validate_project_paths()
            if errors:
                raise FileNotFoundError("\n".join(errors))

        discovered_entries: list[tuple[str, str | None, str | None, str | None, str | None, str | None]] = []
        seen_realpaths: set[str] = set()

        def register_path(
            candidate: str,
            title: str | None,
            prompt_file: str | None,
            markdown_dir: str | None,
            default_runner: str | None,
            default_model: str | None,
        ) -> None:
            resolved = os.path.realpath(candidate)
            if resolved in seen_realpaths:
                return
            seen_realpaths.add(resolved)
            discovered_entries.append(
                (candidate, title, prompt_file, markdown_dir, default_runner, default_model)
            )

        for project in self.projects.paths:
            expanded = _expand_path(project.path)
            if os.path.isdir(expanded):
                register_path(
                    expanded,
                    project.title,
                    project.prompt_file,
                    project.markdown_dir,
                    project.default_runner,
                    project.default_model,
                )

        for raw_dir in self.projects.scan_dirs:
            expanded_dir = _expand_path(raw_dir)
            if not os.path.isdir(expanded_dir):
                continue
            entries = sorted(os.scandir(expanded_dir), key=lambda entry: entry.name.lower())
            for entry in entries:
                if not entry.is_dir():
                    continue
                if os.path.exists(os.path.join(entry.path, ".git")):
                    register_path(os.path.abspath(entry.path), None, None, None, None, None)

        used_slugs: set[str] = set()
        repositories: list[ResolvedRepo] = []
        for repo_path, title, prompt_file, markdown_dir, default_runner, default_model in discovered_entries:
            repo_name = os.path.basename(repo_path)
            base_slug = _slugify(repo_name)
            slug = base_slug
            if slug in used_slugs:
                parent_name = os.path.basename(os.path.dirname(repo_path))
                slug = _slugify(f"{parent_name}-{repo_name}")
            suffix = 2
            candidate_slug = slug
            while candidate_slug in used_slugs:
                candidate_slug = f"{slug}-{suffix}"
                suffix += 1
            used_slugs.add(candidate_slug)
            repositories.append(
                ResolvedRepo(
                    slug=candidate_slug,
                    name=title or repo_name,
                    title=title,
                    path=repo_path,
                    prompt_file=prompt_file,
                    markdown_dir=markdown_dir,
                    default_runner=default_runner,
                    default_model=default_model,
                )
            )

        return repositories


def resolve_config_path(config_path: str | None = None) -> str:
    if config_path:
        return _expand_path(config_path)
    env_path = os.environ.get("MAESTRO_CONFIG")
    if env_path:
        return _expand_path(env_path)
    return _expand_path(DEFAULT_CONFIG_FILENAME)


def load_config(config_path: str | None = None) -> MaestroConfig:
    resolved = resolve_config_path(config_path)
    if not os.path.isfile(resolved):
        raise FileNotFoundError(f"Configuration file not found: {resolved}")
    with open(resolved, "rb") as handle:
        raw_data: dict[str, Any] = tomllib.load(handle)
    return MaestroConfig.model_validate(raw_data)


def save_config(config: MaestroConfig, config_path: str) -> None:
    resolved = _expand_path(config_path)
    parent_dir = os.path.dirname(resolved)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    payload = config.model_dump(exclude_none=True)
    rendered = tomli_w.dumps(payload)
    temp_fd, temp_path = tempfile.mkstemp(prefix=".maestro-config-", suffix=".tmp", dir=parent_dir)
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
        os.replace(temp_path, resolved)
    except Exception:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="maestro.config", description="Validate and inspect maestro.toml")
    parser.add_argument("--config", default=None, help="Path to maestro.toml")
    parsed_args = parser.parse_args(argv)

    config_path = resolve_config_path(parsed_args.config)
    try:
        config = load_config(config_path)
    except Exception as error:
        print(f"Failed to load config ({config_path}): {error}", file=sys.stderr)
        return 1

    path_errors = config.validate_project_paths()
    if path_errors:
        print("Repository path validation failed:", file=sys.stderr)
        for error_line in path_errors:
            print(f"  - {error_line}", file=sys.stderr)
        return 1

    repositories = config.resolve_repositories(strict=True)

    print(f"Config: {config_path}")
    print(f"Server: {config.server.host}:{config.server.port}")
    print(f"State dir: {config.expanded_state_dir()}")

    print(f"Repositories ({len(repositories)}):")
    for repo in repositories:
        title_display = f" title={repo.title}" if repo.title else ""
        prompt_display = repo.prompt_file if repo.prompt_file else "(none)"
        markdown_display = repo.markdown_dir if repo.markdown_dir else "(none)"
        print(
            f"  - {repo.slug}: {repo.path}{title_display} "
            f"prompt_file={prompt_display} markdown_dir={markdown_display}"
        )

    print(f"Runners ({len(config.runners)}):")
    for runner_name, runner in config.runners.items():
        flags_display = " ".join(runner.default_flags) if runner.default_flags else "(none)"
        models_display = ", ".join(runner.models) if runner.models else "(none)"
        print(f"  - {runner_name}: binary={runner.binary} flags=[{flags_display}] models=[{models_display}]")

    return 0


if __name__ == "__main__":
    sys.exit(main())
