# Agents and Accounts

Which agent Codette drives, which account it runs under, and how it handles usage limits, capacity
errors and refusals. Command-line basics are in [running.md](running.md).

## Codex app-server transport

```bash
./run.bash --work-dir path/to/subdir --codex-transport server
```

By default each Codex turn runs `codex exec`. With `codex.transport = "server"` (or `--codex-transport
server`), Codette instead runs turns through the account's Codex app-server daemon, the long-lived process
the interactive Codex TUI also uses. Codette connects to `$CODEX_HOME/app-server-control/app-server-control.sock`
for the selected account (starting the daemon with `codex app-server daemon start` if it is not running),
resumes or starts the session there, and runs the turn with `turn/start`. Because Codette and the TUI are
then clients of the same daemon, you can open the session in Codex on the same account (`account run NAME --
resume SESSION`, as printed when Codette stops) while Codette runs, and watch or steer it. If the session
already has a turn running when Codette gets to it, for example one you started from the TUI, Codette waits
for that turn to finish before starting its own. Interrupting Codette immediately (a third Ctrl-C) also
interrupts its turn in the daemon, which would otherwise keep running. A turn interrupted from elsewhere stops
the run. Failures are classified by the daemon's error codes: `usageLimitExceeded` is a usage limit;
overload, server, rate-limit and connection errors retry as transient errors.

Turns are unattended as with `codex exec` (approvals off), and `dangerously_bypass_approvals_and_sandbox`
selects the `danger-full-access` sandbox. `codex.extra_args` may contain only `-c key=value`, `--enable`,
`--disable` and `--model`; `--fast` and `--very-fast` work. `codex.resume_last_session` is not supported;
use `codex.initial_session_id` or `--session-id`.

A daemon keeps every session it has loaded, and that home's writer lock, until it exits: interrupting a turn,
closing the TUI and even `codex app-server daemon restart` (which reloads them) do not release it, and a
`codex exec` on the same account then fails with `thread ... already has an active writer`. Writer locks are
per account, so they do not stop two accounts writing one session. Codette handles this as follows:

- When `codex exec` fails with that error and the account's daemon holds the session (for example because
  you opened it in the Codex TUI), Codette switches to the server transport for the rest of the run and
  retries the turn through that daemon, waiting first for any turn running there. If the configuration
  cannot run through the daemon (unsupported `codex.extra_args`), it instead waits for any running turn,
  releases the session by archiving and then unarchiving it (which unloads it from every daemon and keeps
  its history), and retries once with `codex exec`. If no daemon holds the session (another `codex exec`
  does), the error stops the run.
- With the server transport, when `--best-account` moves the session to another account, Codette first
  releases it from the previous account's daemon.

## Claude backend

```bash
./run.bash --work-dir path/to/subdir --backend claude
```

Set `backend = "claude"` at the top of the TOML (or pass `--backend claude`) to drive Claude Code
instead of Codex. Each turn runs `claude -p --output-format stream-json --verbose` in the work
directory with the prompt on stdin, configured by the `[claude]` table: `binary`, `model`, `effort`
(`--effort`), `dangerously_skip_permissions`, `permission_mode`, `output_mode`, `extra_args`,
`usage_limit_retry`, and the session controls `sticky_session`, `initial_session_id`
(`--resume`), `resume_last_session` (`--continue`), and `no_session_persistence`. Unattended runs need
`dangerously_skip_permissions = true` or a permission mode that allows edits and commands.

`--session-id`, `--reasoning-effort`, `--account-name`, and `--best-account` apply to whichever
backend is active. `--fast` and `--very-fast` are Codex-only and are rejected with the Claude backend.
Overloaded, server and network errors (for example `Can't reach the API server ... (EAI_AGAIN)`) retry
indefinitely with the same jittered backoff as Codex capacity errors.
When Claude reports a usage limit (for example `You've hit your session limit · resets 8:40pm
(America/Los_Angeles)`), Codette waits until the reset and retries the same turn, resuming the session
when sticky sessions are enabled. The reset comes from the CLI's rejected `rate_limit_event` or, failing
that, the "resets ..." text; Codette waits 30-90 seconds past it. Without a reset time it backs off
from 1 minute, doubling to at most an hour between attempts. Waits are interruptible and continue until
the limit clears; a usage wait restarts the capacity backoff. Billing errors with no reset time
still stop the run. Set `claude.usage_limit_retry = false` to stop on any usage limit. Checkpoints record the backend, so a saved session from
the other backend is not resumed. Mock mode (`codex.mock_responses_file`) works with either backend.
With queuetie enabled, the Claude backend accepts `provider = "claude"` with a spec containing `model`
and/or `effort`, or a `provider = "codex"` spec translated as described below.

Claude account selection uses the `claude-account` helper in `helpers/claude-account` (a Git submodule;
override with `CODETTE_CLAUDE_ACCOUNT_COMMAND`, and without either Codette runs `claude-account` from `PATH`). With `--account-name NAME` or `--best-account`, each turn runs
`claude-account run NAME -- <claude args>`, which sets that account's `CLAUDE_CONFIG_DIR` and runs
`claude.binary` (passed as `CLAUDE_BIN`). `--best-account` asks `claude-account best` once and keeps
that account until it reports a usage limit (a resumed run keeps the checkpoint's account; see
[Stopping and resuming](#stopping-and-resuming)). Codette then asks `best` again and retries the same turn on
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

A failed login (the CLI's `authentication_failed` error, HTTP 401, or messages such as `Failed to
authenticate: this login reached its time limit` or `Run claude auth login`) never stops the run. With
`--best-account`, Codette skips that account for 30 minutes, then tries it again in case it was signed
back in, and retries the turn on the next account right away; with `--best-provider` it hands over to
provider selection, which also ignores the account for those 30 minutes. If every account is signed out,
the usual no-usable-account wait applies. A named account or the default login has nothing to rotate to,
so Codette retries the turn every 5 minutes until the account is signed in again.

## Safeguard refusals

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

## Queuetie task model overrides

```toml
[queuetie]
enabled = false
binary = "queuetie" # executable on PATH, or an absolute launcher path
```

Set `enabled = true` to query `queuetie status --json -- TASK_ID`
after task selection, before its first Codex turn. The selected task's settings apply to its
work, completion, and associated series turns. Task selection uses the normal Codette config.
The query runs once per selected task, again when resuming a checkpoint, and after each "not done"
answer to check for blockers (below).

The current queuetie development checkout exposes raw `model_override` metadata but has not yet
implemented its Codex provider parser. Codette's initial adapter accepts `provider = "codex"`
with a JSON-encoded spec containing `model` and/or `model_reasoning_effort`, for example:

```json
{"provider": "codex", "spec": "{\"model\":\"gpt-6-astra\",\"model_reasoning_effort\":\"max\"}"}
```

A request can name a model family instead of a version, such as `{"model":"astra"}`, to mean that
family's latest model. Claude Code resolves its own aliases (`fable`, `opus`, `sonnet`, `haiku`);
for a Codex family (`astra`, `sol`, `terra`, `luna`), Codette picks the newest model of that family
that `codex debug models` lists, so `astra` currently runs `gpt-6-astra`. `codex.model` and
`claude.model` accept family names too.

An override for the other provider is translated to the active backend as the equivalent family's
latest model, since versions do not correspond: astra and Fable, sol and Opus, terra and Sonnet,
luna and Haiku. So with the Claude backend both `gpt-6-astra` and `astra` run as `fable`, and with
the Codex backend `claude-opus-5-5` runs as the latest sol. A request for the backend's own
provider runs exactly what it names. Effort levels carry over unchanged, except Codex
`none`/`minimal` become Claude `low`. A model outside these families has no equivalent and is an
error; the table lives in `src/codette/model_families.py`.

Because a family's latest model depends on the installed CLI, Codette prints the model each backend
actually runs (`Claude model: claude-fable-5-2`), first and whenever it changes. Entries in
`claude.refusal_fallback` can be aliases too: `fable` matches whichever Fable version refused.

A null override uses the configured `codex.model` and `codex.model_reasoning_effort`.
Omitted fields retain their configured defaults. Overrides never modify the defaults for later
tasks. Unknown providers, unsupported specs, missing tasks, query failures, and older queuetie
versions without `model_override` produce errors rather than silently ignoring the request.
The example TOML files opt out; disabled integration never invokes queuetie.

### Working on blockers first

An agent working on a task sometimes files a new one that the task requires. With queuetie enabled,
each time the agent answers `is_done` with anything but yes (`n`, or an answer of its own such as
`blocked`), Codette asks queuetie for the task's unfinished blockers. If one can be worked on,
Codette works on it first instead of sending `keep_going` or failing the task:

1. It picks the first blocker that queuetie reports ready (no blockers of its own and no active
   deferral), searching a blocked blocker's own blockers in turn.
2. It sends `prompts.switch_task` (placeholders `{task_id}` and `{blocker_id}`), which by default
   asks for a WIP commit of the blocked task's progress so that the blocker's commit does not take it
   in. Set it to `""` to skip that turn.
3. It sets the blocked task aside and starts the blocker as a new task, from its initial prompt.

At the next task selection, Codette returns to the latest task it set aside, with `keep_going`,
once queuetie reports it unblocked. If it is still blocked, Codette starts its next ready blocker;
if nothing is ready, the agent selects a task as usual, and the waiting task is checked again at the
following selection. A waiting task that queuetie reports complete is dropped. The waiting tasks
are kept in the checkpoint, including when a run finishes.

When no blocker is ready, or the queuetie query fails, Codette warns and handles the answer as
usual: `keep_going` for `n`, and an unexpected answer fails the task. Task selection gets the same
check: when the selected task has a ready blocker (for example a closing gate whose group still has
pending work), Codette starts the blocker instead, and the selected task comes up again at a later
selection. A blocker that is already waiting on the task (a dependency cycle) fails the task. Set
`switch_to_blockers = false` under `[queuetie]` to always send `keep_going`.

### Working around unavailable models

A task can request a model that no account has capacity for, such as when every account's weekly
Fable window is used up. With queuetie and managed accounts (`--best-account`, `--account-name` or
`--best-provider`), Codette checks before each task selection, so the run moves on to work it can do
instead of stalling on the top recommendation:

1. It lists the pending tasks' model requests with `queuetie status --has-model`, resolves each to the
   model it would run on, and asks the account helper about that model. With `--best-provider`, a
   request counts as unavailable only if neither provider can run it.
2. If everything can run, the selection prompt is unchanged. Otherwise Codette adds a note naming the
   models and when they should return, with the exact `--exclude-model` arguments for `queuetie plan`.
   A task that needs one of these models is never downgraded; it waits, and returns to the
   recommendations once capacity does.
3. If `plan --id` with those arguments has nothing to offer, all remaining work needs those models.
   Codette waits without calling the agent, rechecking at the reset and at least every 30 minutes.
4. If the agent still picks a task that needs one of those models, or says `no_task`, Codette asks once
   more. A second such task is started and waits for capacity as usual; a second `no_task` stops the run.

Selection itself runs on the configured model. Capacity that runs out after selection, or during a task,
is handled by the usual wait. So are tasks Codette starts itself, such as a blocker. Projects that select
with `queuetie next`, which refuses to skip ahead, keep waiting for the model of their next task. If the
check fails, including on a queuetie too old for `--exclude-model`, Codette warns and selects as if every
model were available. Set `exclude_unavailable_models = false` under `[queuetie]` to turn this off.

## Account selection

```bash
./run.bash --work-dir path/to/subdir --account-name work
./run.bash --work-dir path/to/subdir --best-account
```

Named selection resolves `account home NAME` once per Codette run and caches the result. Best selection
queries live usage with `account best` initially (or reuses the checkpoint's account; see
[Stopping and resuming](#stopping-and-resuming)) and keeps the selected account across turns until
usage exhaustion. Each selected account's home is resolved once and cached for the rest of the run.
With `--best-account`, a Codex usage-limit failure re-queries `best` and retries the same logical turn,
preserving the session when sticky sessions are enabled. If no accounts are currently usable,
Codette rechecks after 1 minute, then 2, 4, and so on, capped at 8 hours between checks. Checks continue
until an account becomes available or you interrupt the wait. Setup and other helper errors still
stop the run. Availability waits reset prior usage-failure counts and the model-capacity backoff.
Retries stop if the same account hits its usage limit twice during that logical turn (including after
switching away and back). This guard resets after a successful turn; availability is never cached.
If an account rejects the model itself (errors matching `MODEL_UNAVAILABLE_MESSAGES`, such as "The
'gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account"), Codette skips that
account for that model for the rest of the run: it asks `best --exclude NAME` and retries the turn on
another account, or, with `--best-provider`, chooses a provider again with that account's capacity
not counted. Without `--best-account` the turn fails.
`--account-name` does not automatically switch accounts.
Accounts in `codex.exclude_accounts` or `claude.exclude_accounts` (or given with `--exclude-account`)
are never selected: Codette passes them to `best --exclude`, does not reuse one from the checkpoint, and,
with `--best-provider`, does not count their capacity.
Transient errors matching the case-insensitive substrings in `RETRYABLE_TRANSIENT_ERROR_MESSAGES`
in `src/codette/codex_runner.py` retry using the model-capacity policy. The list covers model capacity,
server overload, and temporary service unavailability. Network failures matching `NETWORK_ERROR_MESSAGES`
(for example `Connection failed: error sending request`, `stream disconnected`) retry the same way. Recognized safety rejections remain non-retryable
even if their messages also match a listed substring.
These errors retry the same logical turn indefinitely with jittered exponential delays: 5-10 seconds,
10-20, 20-40, then 60-120 seconds between attempts until the turn succeeds or you interrupt the wait.
These retries keep the selected account; capacity errors do not count toward the usage-limit guard.
Backoff resets after a successful turn, and after a failed attempt that did work (ran a command or
produced a message) before failing, since its error starts a new outage. Other Codex errors still stop
the run.
When a Codex or Claude invocation fails, the error shows only its last few error messages (or output
lines), truncated, rather than the raw event stream. For errors that stop the run, the full raw output
is saved to a temp file named in the error (`Full output: ...codette_codex_failure_*.log` or
`codette_claude_failure_*.log`).
Codette sets the returned directory as `CODEX_HOME` only for that Codex subprocess. The Codex helper is
`helpers/codex-account` (a Git submodule); set `CODETTE_ACCOUNT_COMMAND` to use another. Account selection flags are mutually exclusive.

## Stopping and resuming

With `--best-account` or `--best-provider`, the "best" account for a run in progress is the one it is
already using: switching forfeits the cached context, so a stopped run resumes where it was rather than
choosing again. The checkpoint records the account that the session last ran under.

Whenever Codette exits (finished, stopped, interrupted or failed), it prints the agent session's id and
a command that resumes it interactively, with the settings of its latest turn (after any queuetie
model override): model, effort, permission or sandbox flags, and `extra_args` other than options only
`claude -p` or `codex exec` accept. With an account option it runs under the session's account:

```text
Claude session: 5f0c...
To resume it interactively: cd /path/to/work && claude-account run work -- --resume 5f0c... --model claude-opus-5-5 --dangerously-skip-permissions
```

Use it to talk to the agent, exit, and rerun Codette with the same flags. It picks up the same session
(Claude's `--resume` and Codex's `resume` keep the session id) on the same provider and account,
without asking `best` or comparing provider capacity. It checks that account's status once first: if it
has no capacity left (for the task's Claude model, or, under `--best-provider`, only through Codex
credits), Codette chooses again as if that account had just run out. An unreadable status keeps the
account and lets a usage limit decide. After that, everything works as before: the account is kept until
it hits its limit, and then Codette chooses afresh. Checkpoints written before this change have no
account and choose as usual.

## Provider selection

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

Capacity still left when an account's weekly window resets is lost, so each account's capacity is
then scaled by a week over the time until that reset: an account that resets in 12 hours counts 14
times over, and one that resets in a week counts as is. So 99% of a Codex Pro plan that resets in 12
hours beats a full Claude Max 20x plan that resets in a week. Resets less than an hour away count as an
hour, and accounts whose helper reports no reset time (`weekly_resets_at` in `status --json`) count
as resetting in a week. Within a provider, the account helpers' `best` ranks accounts the same way.

Claude capacity is judged for the task's `claude.model`, so an account whose weekly window for that
model is exhausted counts for nothing. Codex accounts usable only through spending credits count for
nothing, and Codex account selection never falls back to credits in this mode. Unknown plans count as
$20 plans, with a warning.

Codette starts on the provider with more capacity (the restored session's provider on ties, or always
the restored provider when the checkpoint names its account; see
[Stopping and resuming](#stopping-and-resuming)) and keeps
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
