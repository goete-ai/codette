from __future__ import annotations

import json
import random
import shlex
import subprocess
import time
from pathlib import Path

from .codex_runner import (
    RETRYABLE_TRANSIENT_ERROR_MESSAGES,
    CodexRunner,
    MockCodexRunner,
    SessionState,
    SubprocessCodexRunner,
    _ModelCapacityError,
    _wait_for_capacity_retry,
    codex_command_mode,
    emit_streamed_agent_message,
    finish_agent_message,
)
from .common import CodetteError, StopAfterTurn, StopController
from .config import AgentConfig, AppConfig, ClaudeConfig
from .ui import err

# Values of the `error` field Claude Code sets on a failed assistant message.
_CLAUDE_CAPACITY_ERRORS = {"overloaded", "server_error"}
_CLAUDE_USAGE_ERRORS = {"rate_limit", "billing_error"}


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
    if claude.model:
        cmd.extend(["--model", claude.model])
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
    if error_code in _CLAUDE_USAGE_ERRORS or api_status == 429:
        return "usage"
    if error_code in _CLAUDE_CAPACITY_ERRORS or (isinstance(api_status, int) and api_status >= 500):
        return "capacity"
    normalized = message.lower()
    if any(fragment.lower() in normalized for fragment in RETRYABLE_TRANSIENT_ERROR_MESSAGES):
        return "capacity"
    return "other"


class SubprocessClaudeRunner:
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
        capacity_deadline: float | None = None
        backoff = 5.0
        while True:
            if stop_controller.requested:
                raise StopAfterTurn("Stop requested by user")
            try:
                return self._run_once(claude, work_dir, prompt, state, stop_controller, verbose)
            except _ModelCapacityError as exc:
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user") from exc
                if claude.capacity_retry_seconds == 0:
                    raise
                now = time.monotonic()
                if capacity_deadline is None:
                    capacity_deadline = now + claude.capacity_retry_seconds
                remaining = capacity_deadline - now
                if remaining <= 0:
                    raise CodetteError(
                        f"Transient error retry window exhausted ({claude.capacity_retry_seconds}s). {exc}"
                    ) from exc
                delay = min(random.uniform(backoff, backoff * 2), remaining)
                backoff = min(backoff * 2, 60.0)
                err(f"Transient Claude error; retrying this turn in {delay:.1f}s. {exc}", level="warning")
                _wait_for_capacity_retry(delay, stop_controller)

    def _run_once(
        self,
        claude: ClaudeConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        cmd = build_claude_command(claude, state)
        if verbose:
            err(f"$ {' '.join(shlex.quote(c) for c in cmd)} < prompt", level="muted")
            err(f"Prompt:\n{prompt}\n", level="muted")

        stream_messages = claude.output_mode == "text"
        output_tail = ""
        session_id: str | None = None
        last_agent_message: str | None = None
        result: dict | None = None
        error_code: str | None = None

        with subprocess.Popen(
            cmd,
            cwd=str(work_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        ) as proc:
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            for line in proc.stdout:
                event = parse_claude_json_event(line)
                if event is None:
                    output_tail = (output_tail + line)[-262_144:]
                    continue
                if event.get("session_id"):
                    session_id = str(event["session_id"])
                if event.get("type") == "assistant" and event.get("error"):
                    error_code = str(event["error"])
                text = claude_assistant_text(event)
                if text is not None:
                    last_agent_message = text
                    emit_streamed_agent_message(text, state, stream_messages)
                if event.get("type") == "result":
                    result = event
            return_code = proc.wait()

        if claude.sticky_session and session_id:
            state.session_id = session_id
        if claude.sticky_session:
            state.consumed_initial_resume = True

        if return_code != 0 or result is None or result.get("is_error"):
            detail = str(result.get("result", "")).strip() if result is not None else ""
            detail = detail or (last_agent_message or "") or output_tail.strip() or "unknown error"
            message = f"claude -p failed ({return_code}): {detail}"
            api_status = result.get("api_error_status") if result is not None else None
            kind = claude_failure_kind(error_code, api_status, detail)
            if kind == "capacity":
                raise _ModelCapacityError(message)
            if kind == "usage":
                raise CodetteError(f"Claude usage limit reached; {message}")
            raise CodetteError(message)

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


def make_runner(cfg: AppConfig) -> CodexRunner:
    """Runner for the configured backend; its run() takes ``cfg.agent``."""
    if cfg.codex.mock_responses_file is not None:
        return MockCodexRunner(cfg.codex)
    if cfg.backend == "claude":
        return SubprocessClaudeRunner()
    return SubprocessCodexRunner()

