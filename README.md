<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/icons/dark-color/codette-dark-color-256.png">
    <img src="assets/icons/light-color/codette-light-color-256.png" alt="Codette icon" width="160">
  </picture>
</p>

# Codette

Codette works through a project's task list unattended by driving a coding agent, either
[Codex CLI](https://github.com/openai/codex) (`codex exec`) or Claude Code (`claude -p`). For each
task it asks the agent to pick the next one, keeps it working until it reports the task done, has it
record and commit the result, and moves on. It survives interruptions, usage limits and capacity
errors without losing its place.

Every instruction Codette gives the agent is a prompt template in your TOML config, so the tracker,
coding conventions and commit policy are yours to define. The examples use `TODO.md` and `DONE.md`.

## How a run works

```
derive next task ─▶ initial prompt ─▶ "done?" ──n──▶ keep going ─┐
       ▲                                │  ▲                     │
       │                                y  └─────────────────────┘
       │                                ▼
       └──────────── commit ◀── move to DONE.md
```

1. **Pick a task.** The agent names the next task, or `no_task` to end the run.
2. **Work.** Codette sends the initial prompt, then asks "done?" after each turn and sends "keep
   going" until the agent answers yes. It can also ask for periodic WIP commits.
3. **Finish.** The agent moves the task to `DONE.md` and commits. Codette first checks that every
   staged file is inside the work directory.
4. **Repeat** until no tasks remain, `--max-tasks` is reached, or you press Ctrl-C (once to stop after
   the current task is committed, twice to stop after the current turn, three times to stop at once).

Along the way, Codette:

- saves a checkpoint after every step, so rerunning the same command resumes where the run stopped;
- keeps one agent session across turns when `sticky_session = true`;
- rotates accounts on usage limits, waits out resets, and retries capacity errors indefinitely;
- with `--best-provider`, switches between Codex and Claude by remaining plan capacity;
- writes a transcript (`.codette_ui.log`) and a JSONL event log (`.codette_events.jsonl`) in the work
  directory;

## Quick start

Requirements: Python 3.11+, Git, and the `codex` or `claude` CLI, logged in.

```bash
cp codette.toml.example codette.toml          # then review the prompts and [codex]/[claude] tables
./run.bash --config codette.toml --work-dir path/to/project --dry-run       # preflight checks only
./run.bash --config codette.toml --work-dir path/to/project --max-tasks 1
```

`run.bash` creates `.venv`, installs Codette into it, and runs `codette` with your arguments. Unattended
runs need the agent to be allowed to edit and run commands; see `extra_args` and
`dangerously_*` in the example config. [docs/getting-started.md](docs/getting-started.md) walks
through a first run.

Common options:

| Option | Effect |
| --- | --- |
| `--backend codex\|claude` | Agent to drive (default from config, else `codex`) |
| `--max-tasks N` | Stop after N tasks |
| `--dry-run` | Run preflight audits without calling the agent or changing files |
| `--session-id ID` | Resume a specific agent session |
| `--reasoning-effort LEVEL` | Override the model's reasoning effort |
| `--account-name NAME` / `--best-account` | Use a named managed account, or the one with the most capacity |
| `--best-provider` | Choose between Codex and Claude by remaining capacity |
| `--exclude-account [PROVIDER:]NAME` | Never select this account when rotating (repeatable) |
| `--codex-transport server` | Run Codex turns through the account's app-server daemon, shared with the Codex TUI |
| `--mock-responses-file FILE` | Replay canned agent replies instead of calling an agent |

## Documentation

| Document | Read it for |
| --- | --- |
| [docs/getting-started.md](docs/getting-started.md) | A first run, step by step, and troubleshooting |
| [docs/running.md](docs/running.md) | The task loop, every CLI option, checkpoints, logs and other run behavior |
| [docs/agents-and-accounts.md](docs/agents-and-accounts.md) | The Claude backend, account and provider selection, retries, refusal fallback, queuetie |
| [`codette.toml.example`](codette.toml.example) | Every config setting, with comments |
| [assets/icons/](assets/icons/README.md) | App icons for macOS, Windows and Linux |

## Repository map

| Path | Contents |
| --- | --- |
| `src/codette/burn_down.py` | `main()`, the `codette` entry point: loads config, picks a runner, restores the checkpoint, runs the loop |
| `src/codette/cli.py` | Argument parsing and CLI overrides |
| `src/codette/config.py` | TOML config models, loading and validation |
| `src/codette/task_engine.py` | The task loop |
| `src/codette/codex_runner.py` | Codex runner, the runner protocol, mock runner, shared retry policy |
| `src/codette/claude_runner.py` | Claude Code runner |
| `src/codette/account_selection.py`, `provider_selection.py` | Account helpers and `--best-provider` |
| `src/codette/refusal_fallback.py` | Handling of safeguard refusals |
| `src/codette/queuetie.py` | Queuetie queries: per-task model overrides, blockers, filtered plans |
| `src/codette/model_families.py` | Model families across Codex and Claude, and resolving a family to its latest model |
| `src/codette/model_availability.py` | Which model requests no account can run, and the note added to task selection |
| `src/codette/checkpoint.py`, `event_log.py` | Checkpoint file and event log |
| `src/codette/parsing.py`, `tracker.py`, `guardrails.py` | Reply parsing, TODO/DONE parsing, commit-scope checks |
| `src/codette/ui.py` | Terminal output |
| `src/codette/quality_gates.py` | Lint, type-check and test runner used by CI |
| `tests/` | Unit and integration tests, including runs against temporary Git repositories |
| `run.bash` | Launcher that bootstraps `.venv` and runs `codette` |
| `burn_down.py` | Legacy wrapper that runs Codette from a checkout without installing |
| `assets/icons/` | Icons |

## Development

```bash
python -m pip install -e ".[dev]"
python -m codette.quality_gates                   # ruff, mypy and the test suite
python -m codette.quality_gates --coverage-min 85 # with a coverage floor (CI reads COVERAGE_MIN)
python -m unittest discover -s tests              # tests only
```

CI (`.github/workflows/ci.yml`) runs the quality gates. Tests use mocked agents and never call a real
one. When you change behavior, update the matching document above and the comments in
`codette.toml.example`.
