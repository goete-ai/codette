# Codex TODO Burn-Down Script

`codette` automates TODO task execution in a monorepo subdirectory by driving `codex exec` (or Claude Code's `claude -p`) in a loop.

## Layout

- `src/codette/burn_down.py`: compatibility facade that preserves the historical import surface.
- `src/codette/cli.py`: argument parsing and CLI override application.
- `src/codette/account_selection.py`: named/best account resolution through the external account helper.
- `src/codette/config.py`: TOML config models and loading/validation.
- `src/codette/checkpoint.py`: persisted checkpoint schema and JSON file storage.
- `src/codette/event_log.py`: structured per-turn event log schema and JSONL writer.
- `src/codette/codex_runner.py`: `CodexRunner` protocol, runner factory, codex command construction, and real/mock implementations.
- `src/codette/claude_runner.py`: Claude Code (`claude -p`) runner, command construction, and the backend-aware runner factory.
- `src/codette/task_engine.py`: task loop orchestration and work-step flow over an injected `CodexRunner` contract.
- `src/codette/tracker.py`: markdown TODO/DONE task-id parsing, duplicate detection, and optional reconciliation helpers.
- `src/codette/parsing.py`: response and prompt formatting helpers.
- `src/codette/common.py`: shared errors and stop-controller behavior.
- `src/codette/__main__.py`: module entrypoint (`python -m codette`).
- `burn_down.py`: backward-compatible root wrapper.
- `pyproject.toml`: package metadata + `codette` console entrypoint.
- `docs/getting-started.md`: first-run quickstart guide for prerequisites, config bootstrap, first task execution, and common troubleshooting.
- `tests/`: unit and integration-style tests.

## What it does

1. Asks Codex to derive the next `task_id` from `TODO.md`.
2. If the TODO text includes a no-test hint, asks Codex whether tests are required (`y`/`n`).
3. Runs an initial prompt for that task (`initial` or `initial_no_tests` based on the decision).
4. Repeatedly asks Codex `is_done` (`y`/`n`).
5. If `n`, sends `keep_going` and asks again.
6. Optionally asks Codex to create periodic WIP commits every N work turns.
7. When done, asks Codex to move the item from `TODO.md` to `DONE.md`.
8. Asks Codex to create a commit scoped to files under that working directory.
9. Optionally asks Codex whether the completed item ended a TODO series.
10. If a series ended, runs a series-end prompt and loops with series `is_done`/`keep_going` prompts until Codex reports the series follow-up is done.

All prompts are configurable in TOML. Most prompt templates support `{task_id}`; `prompts.requires_tests` also supports `{task_text}`. `prompts.series_boundary` and `prompts.series_complete` also support `{completed_tasks}`; `prompts.series_keep_going` also supports `{turn_count}`.

## Setup

```bash
cp codette.toml.example codette.toml
# edit codette.toml prompts/flags for your workflow
chmod +x run.bash
```

## Run

```bash
./run.bash --config codette.toml --work-dir path/to/monorepo/subdir
```

Optional:

```bash
./run.bash --max-tasks 3 --verbose
```

For first-run setup and a concise end-to-end onboarding path, see `docs/getting-started.md`.

UI-focused options:

```bash
./run.bash --ui-color always
./run.bash --ui-transcript-file /tmp/codette-ui.log
./run.bash --ui-expand-tool-output
```

Checkpoint override examples:

```bash
./run.bash --work-dir path/to/subdir --checkpoint-file /tmp/codette-state.json
./run.bash --work-dir path/to/subdir --no-checkpoint
```

Event log override examples:

```bash
./run.bash --work-dir path/to/subdir --event-log-file /tmp/codette-events.jsonl
./run.bash --work-dir path/to/subdir --no-event-log
```

Preflight audit only (no codex calls, no edits):

```bash
./run.bash --work-dir path/to/subdir --dry-run
```

Session override example:

```bash
./run.bash --work-dir path/to/subdir --session-id 019c8152-f034-75f0-adf8-68efef4177bd
```

Reasoning override example:

```bash
./run.bash --work-dir path/to/subdir --reasoning-effort low
```

Speed tier overrides:

```bash
./run.bash --work-dir path/to/subdir --fast
./run.bash --work-dir path/to/subdir --very-fast
```

`--fast` selects Codex's Fast service tier. `--very-fast` selects the access-controlled Ultrafast
service tier, which requires an eligible account and model. The flags are mutually exclusive.

Claude backend:

```bash
./run.bash --work-dir path/to/subdir --backend claude
```

Set `backend = "claude"` at the top of the TOML (or pass `--backend claude`) to drive Claude Code
instead of Codex. Each turn runs `claude -p --output-format stream-json --verbose` in the work
directory with the prompt on stdin, configured by the `[claude]` table: `binary`, `model`, `effort`
(`--effort`), `dangerously_skip_permissions`, `permission_mode`, `output_mode`, `extra_args`,
`capacity_retry_seconds`, `usage_limit_retry`, and the session controls `sticky_session`, `initial_session_id`
(`--resume`), `resume_last_session` (`--continue`), and `no_session_persistence`. Unattended runs need
`dangerously_skip_permissions = true` or a permission mode that allows edits and commands.

`--session-id`, `--reasoning-effort`, `--account-name`, and `--best-account` apply to whichever
backend is active. `--fast` and `--very-fast` are Codex-only and are rejected with the Claude backend.
Overloaded and server errors retry with the same jittered backoff and window as Codex capacity errors.
When Claude reports a usage limit (for example `You've hit your session limit · resets 8:40pm
(America/Los_Angeles)`), Codette waits until the reset and retries the same turn, resuming the session
when sticky sessions are enabled. The reset comes from the CLI's rejected `rate_limit_event` or, failing
that, the "resets ..." text; Codette waits 30-90 seconds past it. Without a reset time it backs off
from 1 minute, doubling to at most an hour between attempts. Waits are interruptible and continue until
the limit clears; a usage wait restarts the capacity retry window. Billing errors with no reset time
still stop the run. Set `claude.usage_limit_retry = false` to stop on any usage limit. Checkpoints record the backend, so a saved session from
the other backend is not resumed. Mock mode (`codex.mock_responses_file`) works with either backend.
With queuetie enabled, the Claude backend accepts `provider = "claude"` with a spec containing `model`
and/or `effort`, or a `provider = "codex"` spec translated as described below.

Claude account selection uses the `claude-account` helper at `claude-account` (override
with `CODETTE_CLAUDE_ACCOUNT_COMMAND`). With `--account-name NAME` or `--best-account`, each turn runs
`claude-account run NAME -- <claude args>`, which sets that account's `CLAUDE_CONFIG_DIR` and runs
`claude.binary` (passed as `CLAUDE_BIN`). `--best-account` asks `claude-account best` once and keeps
that account until it reports a usage limit. Codette then asks `best` again and retries the same turn on
the new account right away. Managed accounts share session data, so a sticky session resumes on the new
account. With `claude.model` set (for example by a queuetie override), Codette asks `best --model` for
an account with capacity for that model. When the model changes, Codette keeps the current account if it
still has any capacity for the new model, even if another account has more, and otherwise asks `best
--model` again. If no account is usable, Codette checks again after 1 minute, doubling to at most an
hour, and sooner if an account that hit its limit during the turn resets first. If `best` returns an
account that already hit its limit during this turn, Codette treats that as no usable account, since its
usage may be stale. Usage-limit errors that cannot clear on their own, such as billing errors with no
reset time, still rotate but stop the run if `best` returns that account again. A named account is never
rotated. With `claude.usage_limit_retry = false`, Codette still rotates accounts but stops instead of
waiting. Each account's own `settings.json` supplies the default model and effort, so set `claude.model`
and `claude.effort` to keep them the same across accounts.

Safeguard refusals:

```toml
[claude]
refusal_fallback = ["claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-4-8"]
refusal_fallback_codex = true
```

When a model's safeguards refuse a turn, Claude Code by default retries it on a fallback model chosen
per refusal category (Opus 4.8 for cyber) and keeps the session on that model for later turns that do
not pass `--model`. Setting `claude.refusal_fallback` replaces that: Codette launches Claude with
`CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1` and handles a refused turn itself. It first runs the turn on
Codex with the task's model (a queuetie Astra request runs `gpt-6-astra`) when
`claude.refusal_fallback_codex` is true and the Codex account helper finds an account with
subscription capacity, rotating through such accounts and never spending credits. Otherwise it retries
the turn in the same Claude session on each listed model after the refused one, in order, once each; a
model that is not listed starts at the top. A refusal from every model fails the turn. The next turn
returns to the task's model, and after a Codex turn the next Claude prompt says that another agent
worked in the meantime. If Claude Code switches models anyway, Codette stops the turn and treats it as
refused. Codex turns use the Codex account helper and Codex's own sticky session for this run.

Queuetie task model overrides (opt-in):

```toml
[queuetie]
enabled = false
binary = "queuetie" # executable on PATH, or an absolute launcher path
```

Set `enabled = true` to query `queuetie status --root WORK_DIR --json -- TASK_ID`
after task selection, before its first Codex turn. The selected task's settings apply to its
work, completion, and associated series turns. Task selection uses the normal Codette config.
The query runs once per selected task and again when resuming a checkpoint.

The current queuetie development checkout exposes raw `model_override` metadata but has not yet
implemented its Codex provider parser. Codette's initial adapter accepts `provider = "codex"`
with a JSON-encoded spec containing `model` and/or `model_reasoning_effort`, for example:

```json
{"provider": "codex", "spec": "{\"model\":\"gpt-6-astra\",\"model_reasoning_effort\":\"max\"}"}
```

An override for the other provider is translated to the active backend. With the Claude backend,
`gpt-6.1-sol` runs as `claude-opus-5-5` and `gpt-6-astra` as `claude-fable-5-1` (and the reverse
with the Codex backend). Effort levels carry over unchanged, except Codex `none`/`minimal` become
Claude `low`. A model with no listed equivalent is an error; the tables live in
`src/codette/queuetie.py`.

A null override uses the configured `codex.model` and `codex.model_reasoning_effort`.
Omitted fields retain their configured defaults. Overrides never modify the defaults for later
tasks. Unknown providers, unsupported specs, missing tasks, query failures, and older queuetie
versions without `model_override` produce errors rather than silently ignoring the request.
The example TOML files opt out; disabled integration never invokes queuetie.

Account selection:

```bash
./run.bash --work-dir path/to/subdir --account-name work
./run.bash --work-dir path/to/subdir --best-account
```

Named selection resolves `account home NAME` once per Codette run and caches the result. Best selection
queries live usage with `account best` initially and keeps the selected account across turns until
usage exhaustion. Each selected account's home is resolved once and cached for the rest of the run.
With `--best-account`, a Codex usage-limit failure re-queries `best` and retries the same logical turn,
preserving the session when sticky sessions are enabled. If no accounts are currently usable,
Codette rechecks after 1 minute, then 2, 4, and so on, capped at 8 hours between checks. Checks continue
until an account becomes available or you interrupt the wait. Setup and other helper errors still
stop the run. Availability waits reset prior usage-failure counts and the model-capacity retry window.
Retries stop if the same account hits its usage limit twice during that logical turn (including after
switching away and back). This guard resets after a successful turn; availability is never cached.
`--account-name` does not automatically switch accounts.
Transient errors matching the case-insensitive substrings in `RETRYABLE_TRANSIENT_ERROR_MESSAGES`
in `src/codette/codex_runner.py` retry using the model-capacity policy. The list covers model capacity,
server overload, and temporary service unavailability. Recognized safety rejections remain non-retryable
even if their messages also match a listed substring.
These errors retry the same logical turn with jittered exponential delays: 5-10 seconds,
10-20, 20-40, then up to 60-120 seconds. These retries keep the selected account; capacity errors
do not count toward the usage-limit guard. `codex.capacity_retry_seconds` limits the elapsed retry
window (default 900 seconds, 0 disables retries). Waits are interruptible, and backoff resets after a
successful turn. The window prevents new attempts after its deadline but does not interrupt an
in-flight Codex invocation. Other Codex errors still stop the run.
Codette sets the returned directory as `CODEX_HOME` only for that Codex subprocess. Set
`CODETTE_ACCOUNT_COMMAND` to override the helper path. Account selection flags are mutually exclusive.

Provider selection:

```bash
./run.bash --work-dir path/to/subdir --best-provider
```

`--best-provider` runs whichever of Codex and Claude has the most plan capacity left and switches
between them as their accounts run out. It uses both account helpers, which must support
`status --json` (and, for Claude, `best --model`). A provider's capacity is the sum, over its usable
accounts, of the weekly remaining percentage times the plan's multiplier, in units of a $20 plan:

| Plan | Multiplier |
| --- | --- |
| Codex Plus, Claude Pro ($20) | 1 |
| Codex Pro Lite, Claude Max 5x ($100) | 5 |
| Codex Pro ($200) | 20 through 2026-10-29, then 10 |
| Claude Max 20x ($200) | 20 |
| Codex Pro Max ($500) | 25 |

Claude capacity is judged for the task's `claude.model`, so an account whose weekly window for that
model is exhausted counts for nothing. Codex accounts usable only through spending credits count for
nothing, and Codex account selection never falls back to credits in this mode. Unknown plans count as
$20 plans, with a warning.

Codette starts on the provider with more capacity (the restored session's provider on ties) and keeps
the current account until it hits its usage limit or, on Claude, has no capacity left for the task's
model. It then chooses a provider again by capacity alone, without preferring the one it was using,
since moving to another account loses the cached context either way. The one exception: if Claude ran
out because of a session (5-hour) limit, the next Codex account to hit its limit sends Codette back to
Claude whenever Claude has capacity again. If neither provider has capacity, Codette checks again after
1 minute, doubling to at most an hour, or sooner at a known reset. Queuetie overrides apply to both
backends, translated as described below, so a task that requests Astra runs Fable on Claude.

Sessions do not carry across providers. Each provider keeps its own sticky session, which resumes when
Codette returns to it. The first prompt after a switch tells the agent that work may have continued in a
session it cannot see and to check the working tree. Checkpoints record which provider owns the saved
session. `--best-provider` excludes `--account-name` and `--best-account`; `--fast` and `--very-fast`
still apply to Codex turns.

Mocked invocation example (no real Codex/API calls):

```bash
./run.bash --work-dir path/to/subdir --mock-responses-file tests/fixtures/mock_responses.json
```

Enable tracker backup parsing/reconciliation:

```bash
./run.bash --work-dir path/to/subdir --tracker-backup
```

## Test

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

## Quality Gates

Install dev tooling once:

```bash
python -m pip install -e ".[dev]"
```

Run lint, type-checking, and tests with one command:

```bash
python -m codette.quality_gates
```

Enable an optional coverage threshold:

```bash
python -m codette.quality_gates --coverage-min 85
```

`--coverage-min` can also be driven by `COVERAGE_MIN` in CI.

The test suite covers command construction, prompt sequencing across full task loops, and mocked Codex response behavior.
It also verifies runner selection/injection behavior so mock and subprocess modes share one execution interface.
Integration-style tests also run against temporary git repositories with synthetic `TODO.md`/`DONE.md` files to validate commit-scope guardrails and checkpoint resume semantics end-to-end.

## Notes

- `TODO.md` must exist in `--work-dir`.
- If `DONE.md` is missing, the script creates it.
- The script reads Codex's final response via `--output-last-message`, so both JSON and text output modes work.
- UI transcript output defaults to `<work-dir>/.codette_ui.log` and captures codette status lines plus final assistant messages by default.
- Set `ui.transcript_capture_mode = "full"` to retain streamed assistant updates in addition to final messages.
- Use `--ui-transcript-file` to place transcript logs elsewhere, or `--no-ui-transcript` to disable transcript files.
- Use `--ui-color auto|always|never` for terminal colorization control.
- Codette always uses Codex's JSONL transport so assistant messages can be separated from tool calls and command output.
- Set `codex.output_mode = "text"` to stream assistant messages live; tool calls and their output are not echoed.
- Set `codex.output_mode = "json"` to suppress live assistant messages while retaining machine-parsed execution.
- Inline file-diff observation is currently disabled.
- Normal/Visual modes support `d` to toggle a diff-only (`file_diff`) filter and then restore the prior filter state when `file_diff` events are present.
- Press `Ctrl-C` once to stop after the current turn completes (or before the next turn starts if idle between turns); press `Ctrl-C` again to stop immediately.
- For unattended operation, configure `codex.extra_args` or `codex.dangerously_bypass_approvals_and_sandbox` in `codette.toml`.
- Set `codex.model_reasoning_effort` in config to control reasoning effort by default.
- You can override reasoning effort per run with `--reasoning-effort <value>`.
- `--fast` and `--very-fast` are Codette convenience flags translated to Codex
  `service_tier="fast"` and `service_tier="ultrafast"` config overrides for every turn.
- Use `--account-name NAME` to select a managed account, or `--best-account` to select the usable
  managed account with the most capacity and keep it until usage exhaustion. Resolved homes are cached.
- You can bypass real Codex calls for tests with `codex.mock_responses_file` or `--mock-responses-file`.
- Mock responses support JSON list, JSON object (`{"responses":[...]}`), or plain text (one response per line).
- Set `codex.mock_log_file` (or `--mock-log-file`) to capture prompt/response JSONL for assertions.
- `codex.mock_strict = true` fails when mock responses are exhausted; `false` reuses the last response.
- `run.bash` installs the package in editable mode and executes the `codette` console script.
- To resume an existing conversation/session, set:
  - `codex.sticky_session = true`
  - `codex.initial_session_id = "<session-id>"` (or `codex.resume_last_session = true`)
- You can override the configured session id per run with `--session-id <id>`.
- To enable periodic WIP commits, set `behavior.wip_commit_every_n_turns > 0` and customize `prompts.wip_commit`.
- To enable Codex-detected TODO series hooks, set `series.enabled = true` and customize `prompts.series_boundary`, `prompts.series_complete`, `prompts.series_is_done`, and `prompts.series_keep_going`.
- If a TODO item includes freeform no-test guidance (for example "no tests", "skip tests", "do not run tests"), Codette asks `prompts.requires_tests` and branches to `prompts.initial` or `prompts.initial_no_tests`.
- Checkpointing is enabled by default and stores progress in `<work-dir>/.codette_checkpoint.json` unless overridden.
- Checkpoints include current task id, phase, work-turn counters, and codex session/mock indices for deterministic resume.
- Event logging is enabled by default and writes JSONL to `<work-dir>/.codette_events.jsonl` unless overridden.
- Event schema includes: prompt type, task id, codex command mode, response classification, elapsed time, and exit status for each turn.
- `--tracker-backup` enables local TODO/DONE parser safeguards (explicit task-id matching and duplicate detection).
- Tracker backup can reconcile `move_to_done` drift by updating `TODO.md`/`DONE.md` locally when Codex output does not.
- Commit-scope guardrails verify staged files are under `--work-dir` before commit prompts.
- `--dry-run` performs safe preflight audits (including commit-scope checks) without invoking Codex or mutating files.
- CI workflow wiring is defined in `.github/workflows/ci.yml` and runs `ruff`, `mypy`, and tests via `python -m codette.quality_gates` using the `.[dev]` extra.
