import os
import pytest
from pydantic import ValidationError

from maestro.config import (
    DEFAULT_STATE_DIR,
    MaestroConfig,
    ProjectConfig,
    ProjectsConfig,
    RunnerConfig,
    RunnerIOConfig,
    ServerConfig,
    load_config,
    main,
    resolve_config_path,
    save_config,
)


def test_default_config_values():
    config = MaestroConfig()
    assert config.server.host == "0.0.0.0"
    assert config.server.port == 8420
    assert config.runner_io.idle_prompt_seconds == 3.0
    assert config.state_dir == DEFAULT_STATE_DIR
    assert set(config.runners.keys()) == {"agy", "claude", "codex", "opencode", "pi"}
    assert config.runners["agy"].binary == "agy"
    assert config.runners["claude"].binary == "claude"
    assert "--effort" in config.runners["claude"].default_flags
    effort_idx = config.runners["claude"].default_flags.index("--effort")
    assert config.runners["claude"].default_flags[effort_idx + 1] == "medium"
    assert "--permission-mode" in config.runners["claude"].default_flags
    perm_idx = config.runners["claude"].default_flags.index("--permission-mode")
    assert config.runners["claude"].default_flags[perm_idx + 1] == "auto"
    assert config.runners["codex"].binary == "codex"
    assert config.runners["opencode"].binary == "opencode"
    assert config.runners["opencode"].default_flags == ["--format", "json", "--auto"]
    assert config.runners["pi"].binary == "pi"
    assert config.runners["pi"].default_flags == ["--mode", "json"]
    assert config.repo_state_dir("my-repo") == os.path.join(config.expanded_state_dir(), "my-repo")


def test_server_port_validation():
    assert ServerConfig(host="127.0.0.1", port=9000).port == 9000
    with pytest.raises(ValidationError):
        ServerConfig(port=0)
    with pytest.raises(ValidationError):
        ServerConfig(port=70000)


def test_runner_io_config_validation():
    assert RunnerIOConfig().idle_prompt_seconds == 3.0
    assert RunnerIOConfig(idle_prompt_seconds=0.5).idle_prompt_seconds == 0.5
    with pytest.raises(ValidationError):
        RunnerIOConfig(idle_prompt_seconds=0.0)
    with pytest.raises(ValidationError):
        RunnerIOConfig(idle_prompt_seconds=-1.0)


def test_runner_config_validation():
    runner = RunnerConfig(binary="agy", models=["model-a", "model-b"], default_model="model-b")
    assert runner.effective_default_model() == "model-b"

    fallback_runner = RunnerConfig(binary="codex", models=["gpt-5.4", "o3"])
    assert fallback_runner.effective_default_model() == "gpt-5.4"

    empty_runner = RunnerConfig(binary="claude")
    assert empty_runner.effective_default_model() is None

    with pytest.raises(ValidationError):
        RunnerConfig(binary="   ")

    with pytest.raises(ValidationError):
        RunnerConfig(binary="agy", models=["model-a"], default_model="unknown-model")


def test_save_and_load_roundtrip(tmp_path):
    repo_dir = os.path.join(str(tmp_path), "sample-repo")
    os.makedirs(repo_dir)
    config_file = os.path.join(str(tmp_path), "maestro.toml")

    original = MaestroConfig(
        server=ServerConfig(host="127.0.0.1", port=8500),
        state_dir=os.path.join(str(tmp_path), "state"),
        projects=ProjectsConfig(
            paths=[
                ProjectConfig(
                    path=repo_dir,
                    prompt_file="prompts.txt",
                    markdown_dir="docs",
                )
            ],
        ),
    )

    save_config(original, config_file)
    loaded = load_config(config_file)

    assert loaded.server == original.server
    assert loaded.state_dir == original.state_dir
    assert loaded.projects == original.projects
    assert loaded.runners == original.runners
    repos = loaded.resolve_repositories(strict=True)
    assert len(repos) == 1
    assert repos[0].prompt_file == "prompts.txt"
    assert repos[0].markdown_dir == "docs"


def test_load_toml_array_of_project_tables(tmp_path):
    repo_one = os.path.join(str(tmp_path), "repo-one")
    repo_two = os.path.join(str(tmp_path), "repo-two")
    os.makedirs(repo_one)
    os.makedirs(repo_two)
    config_file = os.path.join(str(tmp_path), "maestro.toml")

    with open(config_file, "w", encoding="utf-8") as handle:
        handle.write(
            "[projects]\n"
            "scan_dirs = []\n\n"
            "[[projects.paths]]\n"
            f'path = "{repo_one}"\n'
            'prompt_file = "prompts.txt"\n'
            'markdown_dir = "airef"\n\n'
            "[[projects.paths]]\n"
            f'path = "{repo_two}"\n'
        )

    loaded = load_config(config_file)
    repos = loaded.resolve_repositories(strict=True)
    assert [repo.slug for repo in repos] == ["repo-one", "repo-two"]
    assert repos[0].prompt_file == "prompts.txt"
    assert repos[0].markdown_dir == "airef"
    assert repos[1].prompt_file is None
    assert repos[1].markdown_dir is None

    with pytest.raises(ValidationError):
        ProjectConfig(path="   ")


def test_project_title_optional_and_roundtrip(tmp_path):
    repo_one = os.path.join(str(tmp_path), "character")
    repo_two = os.path.join(str(tmp_path), "terrain")
    os.makedirs(repo_one)
    os.makedirs(repo_two)
    config_file = os.path.join(str(tmp_path), "maestro.toml")

    with open(config_file, "w", encoding="utf-8") as handle:
        handle.write(
            "[projects]\n"
            "scan_dirs = []\n\n"
            "[[projects.paths]]\n"
            f'path = "{repo_one}"\n'
            'title = "  FF Character  "\n\n'
            "[[projects.paths]]\n"
            f'path = "{repo_two}"\n'
            'title = "   "\n'
        )

    loaded = load_config(config_file)
    repos = loaded.resolve_repositories(strict=True)
    assert [repo.slug for repo in repos] == ["character", "terrain"]
    assert repos[0].title == "FF Character"
    assert repos[0].name == "FF Character"
    assert repos[1].title is None
    assert repos[1].name == "terrain"

    roundtrip_file = os.path.join(str(tmp_path), "roundtrip.toml")
    save_config(loaded, roundtrip_file)
    reloaded = load_config(roundtrip_file)
    assert reloaded.projects.paths[0].title == "FF Character"
    assert reloaded.projects.paths[1].title is None


def test_resolve_repositories_explicit_and_scan_dirs_and_collisions(tmp_path):
    base_dir = str(tmp_path)
    explicit_repo = os.path.join(base_dir, "alpha")
    scan_parent = os.path.join(base_dir, "workspace")
    scanned_repo_one = os.path.join(scan_parent, "beta")
    scanned_repo_dup = os.path.join(scan_parent, "alpha")
    non_git_dir = os.path.join(scan_parent, "notes")

    os.makedirs(os.path.join(explicit_repo, ".git"))
    os.makedirs(os.path.join(scanned_repo_one, ".git"))
    os.makedirs(os.path.join(scanned_repo_dup, ".git"))
    os.makedirs(non_git_dir)

    config = MaestroConfig(
        projects=ProjectsConfig(
            paths=[explicit_repo, explicit_repo],
            scan_dirs=[scan_parent],
        )
    )

    assert config.validate_project_paths() == []
    repos = config.resolve_repositories(strict=True)
    assert len(repos) == 3
    assert [repo.slug for repo in repos] == ["alpha", "workspace-alpha", "beta"]
    assert repos[0].path == os.path.abspath(explicit_repo)
    assert repos[1].path == os.path.abspath(scanned_repo_dup)
    assert repos[2].path == os.path.abspath(scanned_repo_one)


def test_validate_project_paths_missing_and_file(tmp_path):
    base_dir = str(tmp_path)
    missing_path = os.path.join(base_dir, "does-not-exist")
    plain_file = os.path.join(base_dir, "not-a-dir.txt")
    with open(plain_file, "w", encoding="utf-8") as handle:
        handle.write("hello")

    config = MaestroConfig(
        projects=ProjectsConfig(paths=[missing_path], scan_dirs=[plain_file])
    )
    errors = config.validate_project_paths()
    assert len(errors) == 2
    assert "does not exist" in errors[0]
    assert "not a directory" in errors[1]

    with pytest.raises(FileNotFoundError):
        config.resolve_repositories(strict=True)


def test_resolve_config_path_env_override(tmp_path, monkeypatch):
    env_config = os.path.join(str(tmp_path), "custom.toml")
    monkeypatch.setenv("MAESTRO_CONFIG", env_config)
    assert resolve_config_path() == os.path.abspath(env_config)


def test_cli_main_success_and_failure(tmp_path, capsys):
    base_dir = str(tmp_path)
    repo_dir = os.path.join(base_dir, "demo-repo")
    os.makedirs(repo_dir)
    valid_config_path = os.path.join(base_dir, "valid.toml")
    save_config(MaestroConfig(projects=ProjectsConfig(paths=[repo_dir])), valid_config_path)

    exit_code = main(["--config", valid_config_path])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "demo-repo" in captured.out
    assert "agy" in captured.out
    assert "claude" in captured.out
    assert "codex" in captured.out

    invalid_config_path = os.path.join(base_dir, "invalid.toml")
    missing_repo = os.path.join(base_dir, "missing-repo")
    save_config(MaestroConfig(projects=ProjectsConfig(paths=[missing_repo])), invalid_config_path)

    fail_code = main(["--config", invalid_config_path])
    fail_captured = capsys.readouterr()
    assert fail_code == 1
    assert "Repository path validation failed" in fail_captured.err
