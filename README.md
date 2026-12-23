# maestro

Web server and browser UI for launching, queuing, and monitoring local AI coding agent jobs (`agy`, `claude`, `codex`, `opencode`, `pi`) across your repositories.

# usage

## 1. Create a `maestro.toml` config

Copy `maestro.toml.example` to `maestro.toml` in the repository root and edit your project paths and runners (or set `MAESTRO_CONFIG` / pass `--config <path>`):

```toml
state_dir = "~/.local/state/maestro/runs"

[server]
host = "0.0.0.0"
port = 8420

[runner_io]
idle_prompt_seconds = 3.0

[projects]
scan_dirs = []

[[projects.paths]]
title = "My Project"
path = "/path/to/repo"
prompt_file = "airef/prompt.txt"
markdown_dir = "airef/task"
default_runner = "claude"
default_model = "claude-sonnet-5-5"

[runners.claude]
binary = "claude"
default_flags = ["--effort", "medium", "--permission-mode", "auto", "--output-format", "stream-json", "--input-format", "stream-json", "--permission-prompt-tool", "stdio", "--verbose"]
models = ["claude-sonnet-5-5", "claude-opus-5-5"]
```

## 2. Start the server with `act.sh`

```bash
# Run in the foreground
./act.sh

# Start in the background (logs to ~/.local/state/maestro/maestro.log)
./act.sh start

# Stop the background server
./act.sh kill

# Inspect available runner models
./act.sh inspect
```

## 3. Connect from any client

Open `http://<host-ip>:8420` (or `http://localhost:8420` locally) in a browser from any device on your network (phone, tablet, laptop, or desktop). From the web UI you can start and queue jobs, stream live output, respond to interactive prompts and permission requests, view project markdown files, and monitor run history and usage.

# planning prompt

Copy and paste the prompt below into an agent session, then append the job you want done at the end. It generates a Maestro-ready `airef/round-X/` directory (`prompt.txt`, `prompt/`, and `task/`) so you can point `maestro.toml` at it and run the work step by step.

```text
Do not implement any code yet. Plan the job below into a structured round directory inside this repository so each task can be executed one at a time by a fresh coding agent.

First, inspect the codebase to understand its architecture, conventions, and how tests/checks are run. Then determine the next available round directory under `airef/` (e.g. `airef/round-1`, or `airef/round-2` if `round-1` already exists) and create:

1. `airef/round-X/task/NN-<slug>.md` (numbered `01-...`, `02-...`, etc.):
   - Break the job into ordered, self-contained tasks sized for a single agent run each.
   - Use standard markdown checkboxes (`- [ ]`) for every implementation and verification step.
   - Include enough context in each file (goal, relevant files, constraints, edge cases, exact test/build commands, and acceptance criteria) that a fresh agent can complete and verify the task without extra background.
   - Every task file must include explicit test/verification checkboxes that confirm the work before it is considered done.

2. `airef/round-X/prompt/NN-<slug>.md` (one per task file, matching numbers and slugs):
   - Write a direct, self-contained execution prompt instructing an agent to read `airef/round-X/task/NN-<slug>.md`, complete every unchecked item, run all listed tests and verification steps, fix any failures, and check off completed items (`- [x]`) in the task file before finishing.

3. `airef/round-X/prompt.txt`:
   - One single-line prompt per task in execution order, referencing its corresponding `airef/round-X/prompt/NN-<slug>.md` file.
   - End each line with a short parenthetical summary of what that task does in a few words, such as `(read the config)` or `(validate config)`.
   - Prefix the first line only with `-> ` to mark it as the starting line (for example: `-> Read and execute airef/round-X/prompt/01-setup.md (read the config)`).

When finished, summarize the tasks created and print the paths to `airef/round-X/prompt.txt` and `airef/round-X/task`.

Job:
<describe the job you want done here>
```
