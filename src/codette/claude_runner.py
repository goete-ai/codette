from __future__ import annotations

import json
import os
import random
import re
import shlex
import subprocess
import time
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .account_selection import (
    NoAvailableAccountError,
    account_statuses,
    best_claude_account,
    claude_account_command,
    codex_account_command,
)
from .codex_runner import (
    NETWORK_ERROR_MESSAGES,
    RETRYABLE_TRANSIENT_ERROR_MESSAGES,
    CodexRunner,
    MockCodexRunner,
    ProviderExhaustedError,
    SessionState,
    SubprocessCodexRunner,
    CAPACITY_BACKOFF_INITIAL_SECONDS,
    _ModelCapacityError,
    _report_model,
    _wait_for_capacity_retry,
    capacity_retry_delay,
    codex_command_mode,
    emit_streamed_agent_message,
    excluded_accounts,
    finish_agent_message,
    save_failure_output,
    summarize_failure_output,
)
from .common import CodetteError, StopAfterTurn, StopController, agent_process
from .config import AgentConfig, AppConfig, ClaudeConfig
from .ui import err, out

# Values of the `error` field Claude Code sets on a failed assistant message.
_CLAUDE_CAPACITY_ERRORS = {"overloaded", "server_error"}
_CLAUDE_USAGE_ERRORS = {"rate_limit", "billing_error"}
_CLAUDE_USAGE_LIMIT_MESSAGES = ("hit your session limit", "hit your limit", "usage limit")
_CLAUDE_AUTH_ERRORS = {"authentication_failed"}
_CLAUDE_AUTH_MESSAGES = (
    "failed to authenticate",
    "claude auth login",
    "not logged in",
    "please run /login",
    "oauth token has expired",
    "invalid api key",
)

# A signed-out account is skipped this long before trying it again, in case someone signed it back in;
# without another account to rotate to, the turn is retried this often.
SIGNED_OUT_RETRY_SECONDS = 30.0 * 60.0
_SIGNED_OUT_POLL_SECONDS = 5.0 * 60.0

# Usage-limit waits: margin past the reported reset, and backoff when no reset time is known.
_USAGE_RESET_MARGIN_SECONDS = (30.0, 90.0)
_USAGE_BACKOFF_INITIAL_SECONDS = 60.0
_USAGE_BACKOFF_MAX_SECONDS = 60.0 * 60.0

_RESET_TIME_PATTERN = re.compile(
    r"resets\s+(?:(?P<month>[A-Za-z]{3})[a-z]*\s+(?P<day>\d{1,2}),?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)"
    r"(?:\s*\((?P<tz>[^)]+)\))?",
    re.IGNORECASE,
)


class _ClaudeUsageLimitError(CodetteError):
    def __init__(
        self, detail: str, resets_at: float | None, retryable: bool, session_limited: bool = False
    ) -> None:
        super().__init__(f"Claude usage limit reached; {detail}")
        self.detail = detail
        self.resets_at = resets_at
        self.retryable = retryable
        # The 5-hour session window, which resets within hours, rather than a weekly one.
        self.session_limited = session_limited


class _ClaudeAuthError(CodetteError):
    """The account's login failed, for example because it expired; it works again once signed in again."""


class ModelRefusalError(CodetteError):
    """With claude.refusal_fallback set, a Claude model refused the turn and Claude Code did not fall back."""

    def __init__(self, model: str | None, category: str | None, request_id: str | None) -> None:
        super().__init__(
            f"{model or 'Claude'} refused this turn ({category or 'unspecified'} safeguards; "
            f"request {request_id or 'unknown'})"
        )
        self.model = model
        self.category = category
        self.request_id = request_id


# Claude Code's refusal events in stream-json. With claude.refusal_fallback set, a fallback means Claude Code
# switched models despite CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK, so the turn is stopped rather than continued.
_REFUSAL_EVENTS = {"model_refusal_no_fallback", "model_refusal_fallback"}


def parse_usage_reset_time(message: str, now: datetime | None = None) -> float | None:
    """Epoch seconds of a reset like "resets 8:40pm (America/Los_Angeles)" or "resets Oct 3, 8pm"."""
    match = _RESET_TIME_PATTERN.search(message)
    if match is None:
        return None
    zone: tzinfo | None = None
    if match["tz"]:
        try:
            zone = ZoneInfo(match["tz"].strip())
        except (ZoneInfoNotFoundError, ValueError):
            zone = None
    current = (now or datetime.fromtimestamp(time.time()).astimezone()).astimezone(zone)
    hour = int(match["hour"]) % 12 + (12 if match["ampm"].lower() == "pm" else 0)
    minute = int(match["minute"] or 0)
    if minute > 59:
        return None
    if match["month"]:
        try:
            month = datetime.strptime(match["month"][:3].title(), "%b").month
            candidate = current.replace(month=month, day=int(match["day"]), hour=hour, minute=minute,
                                        second=0, microsecond=0)
        except ValueError:
            return None
        if candidate < current - timedelta(days=180):
            candidate = candidate.replace(year=candidate.year + 1)
    else:
        candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= current:
            candidate += timedelta(days=1)
    return candidate.timestamp()


def _format_wait(seconds: float) -> str:
    minutes = max(int(seconds // 60), 0)
    if minutes < 1:
        return f"{max(seconds, 0):.0f}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def claude_resume_selector(claude: ClaudeConfig, state: SessionState) -> str | None:
    """Session to resume: an id, "--continue" for the most recent session, or None for a fresh one."""
    if not claude.sticky_session:
        return None
    if state.session_id:
        return state.session_id
    if not state.consumed_initial_resume:
        if claude.initial_session_id:
            return claude.initial_session_id
        if claude.resume_last_session:
            return "--continue"
    return None


def claude_command_mode(state: SessionState, claude: ClaudeConfig) -> str:
    return "resume" if claude_resume_selector(claude, state) else "exec"


def build_claude_command(claude: ClaudeConfig, state: SessionState) -> list[str]:
    # The prompt is written to stdin so variadic options in extra_args cannot swallow it.
    cmd = [claude.binary, "-p", "--output-format", "stream-json", "--verbose"]
    selector = claude_resume_selector(claude, state)
    if selector == "--continue":
        cmd.append("--continue")
    elif selector:
        cmd.extend(["--resume", selector])
    model = claude.model or state.claude_model_pin
    if model:
        cmd.extend(["--model", model])
    if claude.effort:
        cmd.extend(["--effort", claude.effort])
    if claude.permission_mode:
        cmd.extend(["--permission-mode", claude.permission_mode])
    if claude.dangerously_skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    if claude.no_session_persistence:
        cmd.append("--no-session-persistence")
    cmd.extend(claude.extra_args)
    return cmd


def parse_claude_json_event(line: str) -> dict | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def claude_assistant_text(event: dict) -> str | None:
    if event.get("type") != "assistant":
        return None
    message = event.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), list):
        return None
    texts = [
        str(block.get("text", ""))
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    text = "\n".join(t for t in texts if t.strip()).strip()
    return text or None


def claude_failure_kind(error_code: str | None, api_status: object, message: str) -> str:
    if error_code in _CLAUDE_AUTH_ERRORS or api_status == 401:
        return "auth"
    if error_code in _CLAUDE_USAGE_ERRORS or api_status == 429:
        return "usage"
    if error_code in _CLAUDE_CAPACITY_ERRORS or (isinstance(api_status, int) and api_status >= 500):
        return "capacity"
    normalized = message.lower().replace("\u2019", "'")
    if any(fragment in normalized for fragment in _CLAUDE_AUTH_MESSAGES):
        return "auth"
    if any(fragment in normalized for fragment in _CLAUDE_USAGE_LIMIT_MESSAGES):
        return "usage"
    if any(fragment in normalized for fragment in NETWORK_ERROR_MESSAGES):
        return "capacity"
    if any(fragment.lower() in normalized for fragment in RETRYABLE_TRANSIENT_ERROR_MESSAGES):
        return "capacity"
    return "other"


def _rejected_limit_type(event: dict) -> str | None:
    info = event.get("rate_limit_info")
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return None
    limit_type = info.get("rateLimitType")
    return limit_type if isinstance(limit_type, str) else None


def _rejected_reset_time(event: dict, previous: float | None) -> float | None:
    info = event.get("rate_limit_info")
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return previous
    resets_at = info.get("resetsAt")
    if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool) and resets_at > 0:
        return max(float(resets_at), previous or 0.0)
    return previous


class SubprocessClaudeRunner:
    def __init__(self) -> None:
        # With --best-account, the selected account is kept across turns until it hits a usage limit or
        # has no capacity left for the turn's model.
        self._best_account: str | None = None
        self._best_account_model: str | None = None
        self._announced_account: str | None = None
        # Whether the account a resumed session ran under has been considered for reuse.
        self._restore_checked = False
        # With --best-account, accounts that hit a usage limit during the current logical turn,
        # which with --best-provider can span several run() calls.
        self._exhausted: dict[str, _ClaudeUsageLimitError] = {}

    def _select_account(self, claude: ClaudeConfig, state: SessionState) -> str | None:
        if claude.account_name is not None:
            account = claude.account_name.strip()
            if not account:
                raise CodetteError("--account-name cannot be empty")
        elif not claude.best_account:
            state.account = None
            return None
        else:
            if self._best_account is None and not self._restore_checked:
                self._restore_checked = True
                self._best_account = self._restored_account(claude, state)
                self._best_account_model = claude.model
            elif self._best_account is not None and claude.model and claude.model != self._best_account_model:
                self._check_model_capacity(claude, self._best_account)
            if self._best_account is None:
                self._best_account, diagnostics = best_claude_account(
                    claude.binary, model=claude.model, exclude=excluded_accounts(claude, state)
                )
                self._best_account_model = claude.model
                for diagnostic in diagnostics:
                    err(f"Claude account helper: {diagnostic}", level="warning")
            account = self._best_account
        if account != self._announced_account:
            err(f"Using Claude account: {account}", level="muted")
            self._announced_account = account
        state.account = account
        return account

    def _restored_account(self, claude: ClaudeConfig, state: SessionState) -> str | None:
        """The account a resumed session last ran under, while it has capacity, so its cached context is kept."""
        name = state.account
        if name is None or name in excluded_accounts(claude, state):
            return None
        try:
            records = account_statuses("claude", claude.binary, claude.model, name=name)
        except CodetteError as exc:
            err(f"Cannot reuse Claude account {name} from the checkpoint; re-querying best. {exc}", level="warning")
            return None
        record = records[0] if records else {}
        if record.get("usable") is False and not record.get("error"):
            message = f"Claude account {name} from the checkpoint has no capacity left"
            if claude.model:
                message += f" for {claude.model}"
            if claude.best_provider:
                raise ProviderExhaustedError("claude", f"{message}.", depleted=True)
            err(f"{message}; re-querying best.", level="warning")
            return None
        err(f"Resuming on Claude account {name}; keeping it until it runs out.", level="info")
        self._announced_account = name
        return name

    def _check_model_capacity(self, claude: ClaudeConfig, account: str) -> None:
        """Keep the current account while it has capacity for the turn's model; otherwise choose again."""
        records = account_statuses("claude", claude.binary, claude.model, name=account)
        record = records[0] if records else {}
        if record.get("usable") is not False or record.get("error"):
            # Usable, or unreadable right now: keep it, and let a usage limit decide.
            self._best_account_model = claude.model
            return
        self._best_account = None
        message = f"Claude account {account} has no {claude.model} capacity left"
        if claude.best_provider:
            raise ProviderExhaustedError("claude", f"{message}.", depleted=True)
        err(f"{message}; re-querying best for it.", level="warning")

    def run(
        self,
        codex: AgentConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        if not isinstance(codex, ClaudeConfig):
            raise CodetteError("Internal error: Claude runner received a non-Claude backend config")
        claude = codex
        backoff = CAPACITY_BACKOFF_INITIAL_SECONDS
        usage_backoff = _USAGE_BACKOFF_INITIAL_SECONDS
        exhausted = self._exhausted
        while True:
            if stop_controller.requested:
                raise StopAfterTurn("Stop requested by user")
            account: str | None = None
            try:
                account = self._select_account(claude, state)
                if account in exhausted:
                    # Its usage is stale, or the limit is one `best` does not rank, such as a
                    # per-model weekly window.
                    self._best_account = None
                    limit = exhausted[account]
                    if not limit.retryable:
                        raise CodetteError(str(limit)) from limit
                    raise NoAvailableAccountError(
                        f"claude-account best chose {account}, which hit its usage limit during this turn"
                    )
                response = self._run_once(claude, work_dir, prompt, state, stop_controller, verbose, account)
                exhausted.clear()
                return response
            except NoAvailableAccountError as exc:
                if claude.best_provider:
                    raise self._unavailable(exc) from exc
                if not claude.usage_limit_retry:
                    raise
                now = time.time()
                delay = random.uniform(usage_backoff, usage_backoff * 1.5)
                usage_backoff = min(usage_backoff * 2, _USAGE_BACKOFF_MAX_SECONDS)
                resets = [
                    limit.resets_at
                    for limit in exhausted.values()
                    if limit.resets_at is not None and limit.resets_at > now
                ]
                if resets:
                    delay = min(delay, min(resets) - now + random.uniform(*_USAGE_RESET_MARGIN_SECONDS))
                err(
                    f"No Claude accounts are currently usable; checking again in {_format_wait(delay)}. {exc}",
                    level="warning",
                )
                _wait_for_capacity_retry(delay, stop_controller)
                exhausted.clear()
                backoff = CAPACITY_BACKOFF_INITIAL_SECONDS
            except _ClaudeUsageLimitError as exc:
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user") from exc
                if claude.best_account and account is not None:
                    # Rotate; the session resumes under the next account because managed
                    # accounts share session data.
                    self._best_account = None
                    exhausted[account] = exc
                    if claude.best_provider:
                        raise ProviderExhaustedError(
                            "claude",
                            f"Claude account {account} hit its usage limit. {exc.detail}",
                            depleted=True,
                            resets_at=exc.resets_at,
                            session_limited=exc.session_limited,
                        ) from exc
                    err(
                        f"Claude account {account} hit its usage limit; re-querying best and retrying "
                        f"this turn. {exc.detail}",
                        level="warning",
                    )
                    continue
                if not claude.usage_limit_retry or not exc.retryable:
                    raise
                now = time.time()
                if exc.resets_at is not None and exc.resets_at > now:
                    delay = exc.resets_at - now + random.uniform(*_USAGE_RESET_MARGIN_SECONDS)
                    resume = datetime.fromtimestamp(now + delay).strftime("%H:%M")
                    when = f"until about {resume} (in {_format_wait(delay)})"
                else:
                    # Unknown or already-passed reset: back off and probe again.
                    delay = random.uniform(usage_backoff, usage_backoff * 1.5)
                    usage_backoff = min(usage_backoff * 2, _USAGE_BACKOFF_MAX_SECONDS)
                    when = f"{_format_wait(delay)}"
                err(
                    f"Claude usage limit reached; waiting {when} before retrying this turn. {exc.detail}",
                    level="warning",
                )
                _wait_for_capacity_retry(delay, stop_controller)
                backoff = CAPACITY_BACKOFF_INITIAL_SECONDS
            except _ClaudeAuthError as exc:
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user") from exc
                if claude.best_account and account is not None:
                    # Rotate past it like an exhausted account, but try it again later: it is usable as
                    # soon as someone signs it in again.
                    self._best_account = None
                    state.signed_out_accounts[("claude", account)] = time.time() + SIGNED_OUT_RETRY_SECONDS
                    message = (
                        f"Claude account {account} cannot sign in; skipping it for "
                        f"{_format_wait(SIGNED_OUT_RETRY_SECONDS)} (sign it in again to use it). {exc}"
                    )
                    if claude.best_provider:
                        raise ProviderExhaustedError("claude", message, depleted=True) from exc
                    err(f"{message} Re-querying best and retrying this turn.", level="warning")
                    continue
                who = f"Claude account {account}" if account is not None else "Claude"
                err(
                    f"{who} cannot sign in; sign in again (`claude auth login`). Retrying this turn in "
                    f"{_format_wait(_SIGNED_OUT_POLL_SECONDS)}. {exc}",
                    level="warning",
                )
                _wait_for_capacity_retry(_SIGNED_OUT_POLL_SECONDS, stop_controller)
                backoff = CAPACITY_BACKOFF_INITIAL_SECONDS
            except _ModelCapacityError as exc:
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user") from exc
                delay, backoff = capacity_retry_delay(backoff, exc)
                err(f"Transient Claude error; retrying this turn in {delay:.1f}s. {exc}", level="warning")
                _wait_for_capacity_retry(delay, stop_controller)

    def _unavailable(self, exc: NoAvailableAccountError) -> ProviderExhaustedError:
        """No Claude account is usable; forget this turn's exhausted accounts so a later return retries them."""
        limits = list(self._exhausted.values())
        self._exhausted.clear()
        resets = [limit.resets_at for limit in limits if limit.resets_at is not None]
        return ProviderExhaustedError(
            "claude",
            f"No Claude account is usable. {exc}",
            depleted=False,
            resets_at=min(resets) if resets else None,
            session_limited=any(limit.session_limited for limit in limits),
        )

    def _run_once(
        self,
        claude: ClaudeConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
        account: str | None = None,
    ) -> str:
        cmd = build_claude_command(claude, state)
        environment: dict[str, str] | None = None
        if account is not None:
            # The account helper sets CLAUDE_CONFIG_DIR for the account and execs $CLAUDE_BIN.
            cmd = [str(claude_account_command()), "run", account, "--", *cmd[1:]]
            environment = {**os.environ, "CLAUDE_BIN": claude.binary}
        if claude.refusal_fallback:
            # Codette handles refusals itself (see ClaudeConfig.refusal_fallback).
            environment = {**(environment or os.environ), "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1"}
        if verbose:
            err(f"$ {' '.join(shlex.quote(c) for c in cmd)} < prompt", level="muted")
            err(f"Prompt:\n{prompt}\n", level="muted")

        stream_messages = claude.output_mode == "text"
        output_tail = ""
        raw_tail = ""
        session_id: str | None = None
        last_agent_message: str | None = None
        result: dict | None = None
        error_code: str | None = None
        rejected_resets_at: float | None = None
        rejected_type: str | None = None
        refusal: dict | None = None
        progressed = False

        with agent_process(
            cmd,
            cwd=str(work_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=environment,
        ) as proc:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            for line in proc.stdout:
                raw_tail = (raw_tail + line)[-262_144:]
                event = parse_claude_json_event(line)
                if event is None:
                    output_tail = (output_tail + line)[-262_144:]
                    continue
                if event.get("session_id"):
                    session_id = str(event["session_id"])
                if event.get("type") == "system" and event.get("subtype") == "init" and event.get("model"):
                    _report_model(state, "Claude", str(event["model"]))
                if event.get("type") == "assistant" and event.get("error"):
                    error_code = str(event["error"])
                elif event.get("type") in {"assistant", "user"}:
                    progressed = True
                if event.get("type") == "rate_limit_event":
                    rejected_resets_at = _rejected_reset_time(event, rejected_resets_at)
                    rejected_type = _rejected_limit_type(event) or rejected_type
                text = claude_assistant_text(event)
                if text is not None:
                    last_agent_message = text
                    emit_streamed_agent_message(text, state, stream_messages)
                if event.get("type") == "result":
                    result = event
                if claude.refusal_fallback and event.get("type") == "system" and event.get("subtype") in _REFUSAL_EVENTS:
                    refusal = event
                    if event.get("subtype") == "model_refusal_fallback":
                        proc.terminate()
                        try:
                            proc.wait(timeout=60)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        break
            return_code = proc.wait()

        if claude.sticky_session and session_id:
            state.session_id = session_id
        if claude.sticky_session:
            state.consumed_initial_resume = True

        if refusal is not None:
            model = refusal.get("original_model")
            category = refusal.get("api_refusal_category")
            request_id = refusal.get("request_id")
            raise ModelRefusalError(
                model if isinstance(model, str) else claude.model or state.claude_model_pin,
                category if isinstance(category, str) else None,
                request_id if isinstance(request_id, str) else None,
            )
        if return_code != 0 or result is None or result.get("is_error"):
            detail = str(result.get("result", "")).strip() if result is not None else ""
            detail = summarize_failure_output([detail or last_agent_message or ""], output_tail)
            message = f"claude -p failed ({return_code}): {detail}"
            api_status = result.get("api_error_status") if result is not None else None
            kind = claude_failure_kind(error_code, api_status, detail)
            if kind == "capacity":
                raise _ModelCapacityError(message, progressed=progressed)
            if kind == "auth":
                raise _ClaudeAuthError(message)
            if kind == "usage":
                resets_at = rejected_resets_at or parse_usage_reset_time(detail)
                raise _ClaudeUsageLimitError(
                    message,
                    resets_at=resets_at,
                    # Billing errors (e.g. no credits) do not clear on their own unless a reset is reported.
                    retryable=error_code != "billing_error" or resets_at is not None,
                    session_limited=rejected_type == "five_hour" or "session limit" in detail.lower(),
                )
            raise CodetteError(message + save_failure_output("codette_claude_failure_", raw_tail))

        final = str(result.get("result") or "").strip() or (last_agent_message or "")
        if not final:
            raise CodetteError("Could not read final assistant message from claude output")
        finish_agent_message(final, last_agent_message, state, stream_messages)
        if stop_controller.requested:
            raise StopAfterTurn("Stop requested by user")
        return final


def agent_command_mode(cfg: AppConfig, state: SessionState) -> str:
    if cfg.codex.mock_responses_file is not None:
        return "mock"
    agent = cfg.agent
    if isinstance(agent, ClaudeConfig):
        return claude_command_mode(state, agent)
    return codex_command_mode(agent, state)


# Options of `claude -p` and `codex exec` that their interactive commands reject, with how many values
# each takes; resume commands leave them out of the configured extra_args.
_CLAUDE_PRINT_ONLY_OPTIONS = {
    "-p": 0,
    "--print": 0,
    "--output-format": 1,
    "--input-format": 1,
    "--include-partial-messages": 0,
    "--replay-user-messages": 0,
    "--max-turns": 1,
    "--max-budget-usd": 1,
    "--fallback-model": 1,
    "--no-session-persistence": 0,
}
_CODEX_EXEC_ONLY_OPTIONS = {
    "--json": 0,
    "--output-schema": 1,
    "-o": 1,
    "--output-last-message": 1,
    "--skip-git-repo-check": 0,
    "--ephemeral": 0,
    "--color": 1,
}


def _without_options(args: list[str], options: dict[str, int]) -> list[str]:
    kept: list[str] = []
    skip = 0
    for arg in args:
        if skip:
            skip -= 1
            continue
        name, has_value, _ = arg.partition("=")
        if name in options:
            skip = 0 if has_value else options[name]
            continue
        kept.append(arg)
    return kept


def interactive_resume_args(agent: AgentConfig, state: SessionState, session_id: str) -> list[str]:
    """Arguments that resume ``session_id`` interactively with the settings Codette's turns used."""
    if isinstance(agent, ClaudeConfig):
        args = ["--resume", session_id]
        model = agent.model or state.claude_model_pin
        if model:
            args.extend(["--model", model])
        if agent.effort:
            args.extend(["--effort", agent.effort])
        if agent.permission_mode:
            args.extend(["--permission-mode", agent.permission_mode])
        if agent.dangerously_skip_permissions:
            args.append("--dangerously-skip-permissions")
        return [*args, *_without_options(agent.extra_args, _CLAUDE_PRINT_ONLY_OPTIONS)]
    args = ["resume"]
    if agent.model:
        args.extend(["--model", agent.model])
    if agent.model_reasoning_effort:
        args.extend(["-c", f'model_reasoning_effort="{agent.model_reasoning_effort}"'])
    if agent.dangerously_bypass_approvals_and_sandbox:
        args.append("--dangerously-bypass-approvals-and-sandbox")
    return [*args, *_without_options(agent.extra_args, _CODEX_EXEC_ONLY_OPTIONS), session_id]


def agent_resume_command(cfg: AppConfig, state: SessionState, work_dir: Path) -> str | None:
    """A shell command that resumes the current session interactively, under the account it ran under and
    with the settings of its latest turn."""
    if cfg.codex.mock_responses_file is not None or not state.session_id:
        return None
    agent: AgentConfig = cfg.claude if state.backend == "claude" else cfg.codex
    if isinstance(state.agent_config, type(agent)):
        agent = state.agent_config
    if isinstance(agent, ClaudeConfig):
        binary_env, helper = "CLAUDE_BIN", claude_account_command()
    else:
        binary_env, helper = "CODEX_BIN", codex_account_command()
    args = interactive_resume_args(agent, state, state.session_id)
    if state.account is not None and (agent.best_account or agent.account_name is not None):
        prefix = [] if agent.binary == state.backend else [f"{binary_env}={agent.binary}"]
        cmd = [*prefix, str(helper), "run", state.account, "--", *args]
    else:
        cmd = [agent.binary, *args]
    return f"cd {shlex.quote(str(work_dir))} && {shlex.join(cmd)}"


def report_session(cfg: AppConfig, state: SessionState, work_dir: Path) -> None:
    """Print the agent session and how to resume it interactively, for when Codette exits."""
    if cfg.codex.mock_responses_file is not None or not state.session_id:
        return
    label = "Claude" if state.backend == "claude" else "Codex"
    out(f"{label} session: {state.session_id}", level="info")
    resume = agent_resume_command(cfg, state, work_dir)
    if resume is not None:
        out(f"To resume it interactively: {resume}", level="info")


class ProviderRunner:
    """Runs each turn on the backend whose config it is given, for --best-provider."""

    def __init__(self) -> None:
        self._codex = SubprocessCodexRunner()
        self._claude = SubprocessClaudeRunner()

    def run(
        self,
        codex: AgentConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        runner: CodexRunner = self._claude if isinstance(codex, ClaudeConfig) else self._codex
        return runner.run(codex, work_dir, prompt, state, stop_controller, verbose)


def make_runner(cfg: AppConfig) -> CodexRunner:
    """Runner for the configured backend; its run() takes ``cfg.agent``."""
    if cfg.codex.mock_responses_file is not None:
        return MockCodexRunner(cfg.codex)
    if cfg.best_provider or (cfg.claude.refusal_fallback and cfg.claude.refusal_fallback_codex):
        return ProviderRunner()
    if cfg.backend == "claude":
        return SubprocessClaudeRunner()
    return SubprocessCodexRunner()

