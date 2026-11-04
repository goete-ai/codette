# Running Codette

How a run proceeds, the command-line options, and the files a run leaves behind. For a first run,
start with [getting-started.md](getting-started.md). Agent backends, accounts and retries are in
[agents-and-accounts.md](agents-and-accounts.md).

## The task loop

1. Asks Codex to derive the next `task_id` from `TODO.md`. The reply must be a single token, the task
   ID or `no_task`; anything else (such as an explanation of why no task could be selected) stops the
   run, and the checkpoint stays at task selection. With queuetie and managed accounts, Codette first
   checks for models no account can run and steers selection away from them (see
   [Working around unavailable models](agents-and-accounts.md#working-around-unavailable-models)).
2. If the TODO text includes a no-test hint, asks Codex whether tests are required (`y`/`n`).
3. Runs an initial prompt for that task (`initial` or `initial_no_tests` based on the decision).
4. Repeatedly asks Codex `is_done` (`y`/`n`).
5. If `n`, sends `keep_going` and asks again. With queuetie, a task that has unfinished blockers is
   set aside while Codette works on a ready blocker, then resumed (see
   [Working on blockers first](agents-and-accounts.md#working-on-blockers-first)).
6. Optionally asks Codex to create periodic WIP commits every N work turns.
7. When done, asks Codex to move the item from `TODO.md` to `DONE.md`.
8. Asks Codex to create a commit scoped to files under that working directory.
9. Optionally asks Codex whether the completed item ended a TODO series.
10. If a series ended, runs a series-end prompt and loops with series `is_done`/`keep_going` prompts until Codex reports the series follow-up is done.

All prompts are configurable in TOML. Most prompt templates support `{task_id}`; `prompts.requires_tests` also supports `{task_text}`. `prompts.series_boundary` and `prompts.series_complete` also support `{completed_tasks}`; `prompts.series_keep_going` also supports `{turn_count}`.

## Command-line options

`run.bash` creates `.venv`, installs Codette into it in editable mode, and runs the `codette`
console script with the arguments you pass. `codette --help` lists every option.

```bash
./run.bash --config codette.toml --work-dir path/to/monorepo/subdir
./run.bash --max-tasks 3 --verbose
```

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

Mocked invocation example (no real Codex/API calls):

```bash
./run.bash --work-dir path/to/subdir --mock-responses-file tests/fixtures/mock_responses.json
```

Enable tracker backup parsing/reconciliation:

```bash
./run.bash --work-dir path/to/subdir --tracker-backup
```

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
- `Ctrl-C` escalates. Press it once to stop at the end of the task, after its work is committed (or before the next task starts if between tasks), again to stop after the current turn (or at once if waiting between turns, such as for capacity), and a third time to stop immediately, which also ends the running agent. The agent runs in its own session, so the first two let its turn finish.
  On any exit, Codette prints the session id and a command that resumes the session interactively with
  the same account and settings, so you can talk to the agent and then rerun Codette to continue (see
  [Stopping and resuming](agents-and-accounts.md#stopping-and-resuming)).
- For unattended operation, configure `codex.extra_args` or `codex.dangerously_bypass_approvals_and_sandbox` in `codette.toml`.
- Set `codex.model_reasoning_effort` in config to control reasoning effort by default.
- You can override reasoning effort per run with `--reasoning-effort <value>`.
- `--fast` and `--very-fast` are Codette convenience flags translated to Codex
  `service_tier="fast"` and `service_tier="ultrafast"` config overrides for every turn.
- Use `--account-name NAME` to select a managed account, or `--best-account` to select the usable
  managed account with the most capacity and keep it until usage exhaustion. Resolved homes are cached.
  A resumed run keeps the account it was using until that account runs out.
- Use `--exclude-account NAME` (repeatable) to keep `--best-account` and `--best-provider` from ever
  selecting a managed account. A bare name belongs to the `--backend` provider; write `codex:NAME` or
  `claude:NAME` to name the provider, which `--best-provider` requires. `codex.exclude_accounts` and
  `claude.exclude_accounts` set the same lists in `codette.toml`, and the flag adds to them.
- You can bypass real Codex calls for tests with `codex.mock_responses_file` or `--mock-responses-file`.
- Mock responses support JSON list, JSON object (`{"responses":[...]}`), or plain text (one response per line).
- Set `codex.mock_log_file` (or `--mock-log-file`) to capture prompt/response JSONL for assertions.
- `codex.mock_strict = true` fails when mock responses are exhausted; `false` reuses the last response.
- Set `codex.transport = "server"` (or pass `--codex-transport server`) to run Codex turns through the
  account's app-server daemon instead of `codex exec`, so the Codex TUI can share the session (see
  [Codex app-server transport](agents-and-accounts.md#codex-app-server-transport)).
- To resume an existing conversation/session, set:
  - `codex.sticky_session = true`
  - `codex.initial_session_id = "<session-id>"` (or `codex.resume_last_session = true`)
- You can override the configured session id per run with `--session-id <id>`.
- To enable periodic WIP commits, set `behavior.wip_commit_every_n_turns > 0` and customize `prompts.wip_commit`.
- To enable Codex-detected TODO series hooks, set `series.enabled = true` and customize `prompts.series_boundary`, `prompts.series_complete`, `prompts.series_is_done`, and `prompts.series_keep_going`.
- If a TODO item includes freeform no-test guidance (for example "no tests", "skip tests", "do not run tests"), Codette asks `prompts.requires_tests` and branches to `prompts.initial` or `prompts.initial_no_tests`.
- Checkpointing is enabled by default and stores progress in `<work-dir>/.codette_checkpoint.json` unless overridden. A finished run keeps the checkpoint, reset to task selection with the run's counts cleared, so the next run continues the same agent session (and account) instead of starting a new one. Delete the file or pass `--no-checkpoint` to start fresh.
- Event logging is enabled by default and writes JSONL to `<work-dir>/.codette_events.jsonl` unless overridden.
- Event schema includes: prompt type, task id, codex command mode, response classification, elapsed time, and exit status for each turn.
- `--tracker-backup` enables local TODO/DONE parser safeguards (explicit task-id matching and duplicate detection).
- Tracker backup can reconcile `move_to_done` drift by updating `TODO.md`/`DONE.md` locally when Codex output does not.
- Commit-scope guardrails verify staged files are under `--work-dir` before commit prompts.
- `--dry-run` performs safe preflight audits (including commit-scope checks) without invoking Codex or mutating files.
- CI workflow wiring is defined in `.github/workflows/ci.yml` and runs `ruff`, `mypy`, and tests via `python -m codette.quality_gates` using the `.[dev]` extra.
