from __future__ import annotations

import difflib
import json
import os
import random
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Protocol

from .model_families import resolve_codex_model
from .account_selection import (
    AccountHomeCache,
    AccountResolution,
    NoAvailableAccountError,
    account_statuses,
    resolve_codex_account,
)
from . import codex_app_server
from .common import CodetteError, StopAfterTurn, StopController, agent_process
from .config import AgentConfig, CodexConfig
from .parsing import parse_codex_json_event
from .ui import current_ui, err, out

_SNAPSHOT_MAX_FILE_BYTES = 256 * 1024
_SNAPSHOT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_SNAPSHOT_BINARY_SNIFF_BYTES = 8192
_SNAPSHOT_IGNORED_TOP_LEVEL_DIR_NAMES = {
    ".git",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    "build",
    "dist",
    "runtime",
}
_SNAPSHOT_IGNORED_ANYWHERE_DIR_NAMES = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    "node_modules",
    ".venv",
}


@dataclass
class SessionState:
    session_id: str | None = None
    consumed_initial_resume: bool = False
    selected_account_home: Path | None = None
    # Managed account the current backend's session last ran under. With --best-account, a resumed run
    # keeps it (and its cached context) until it runs out.
    account: str | None = None
    mock_responses: list[str] | None = None
    mock_index: int = 0
    live_output_callback: Callable[[str], None] | None = None
    suppress_console_stream: bool = False
    # Backend that owns session_id; session ids are not portable across backends.
    backend: str = "codex"
    # Sessions of other backends that ran single turns, such as Codex after a Claude refusal.
    other_sessions: dict[str, str | None] = field(default_factory=dict)
    # Another agent worked since the current backend's session last ran; tell it on its next turn.
    handoff_pending: bool = False
    # Claude model to request when the config names none, so a turn retried on a fallback model does not
    # leave the session on it.
    claude_model_pin: str | None = None
    # The model each backend last reported running, to say when it changes, such as when an alias moves on.
    reported_models: dict[str, str] = field(default_factory=dict)
    # Config of the backend's latest turn (after any per-task override), for the interactive resume command.
    agent_config: AgentConfig | None = None
    # (provider, account, model) triples found unable to use that model this run, such as an account whose
    # plan does not offer it. Rotating account and provider selection skip them.
    unusable_accounts: set[tuple[str, str, str | None]] = field(default_factory=set)
    # (provider, account) pairs whose login failed, mapped to when to try them again: someone has to sign
    # them in again, which a run cannot notice except by trying.
    signed_out_accounts: dict[tuple[str, str], float] = field(default_factory=dict)


def excluded_accounts(agent: AgentConfig, state: SessionState | None) -> list[str]:
    """Accounts rotation must not select: those excluded by config, those found unable to use the
    agent's model this run, and those signed out until it is time to try them again. Sorted."""
    provider = "codex" if isinstance(agent, CodexConfig) else "claude"
    names = set(agent.exclude_accounts)
    if state is not None:
        names.update(name for p, name, model in state.unusable_accounts if p == provider and model == agent.model)
    if state is not None and state.signed_out_accounts:
        now = time.time()
        names.update(
            name for (p, name), retry_at in state.signed_out_accounts.items() if p == provider and now < retry_at
        )
    return sorted(names)


class CodexRunner(Protocol):
    """Runs one agent turn. ``codex`` is the selected backend's config (``AppConfig.agent``)."""

    def run(
        self,
        codex: AgentConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str: ...


@dataclass(frozen=True)
class WorkDirFileSnapshot:
    size: int
    mtime_ns: int
    content: bytes | None
    content_status: str


def _should_skip_snapshot_dir(parts: tuple[str, ...]) -> bool:
    if not parts:
        return False
    if parts[0].startswith(".codette"):
        return True
    if parts[0] in _SNAPSHOT_IGNORED_TOP_LEVEL_DIR_NAMES:
        return True
    return any(part in _SNAPSHOT_IGNORED_ANYWHERE_DIR_NAMES for part in parts)


def _should_skip_snapshot_file(parts: tuple[str, ...]) -> bool:
    if not parts:
        return False
    if parts[0].startswith(".codette"):
        return True
    return _should_skip_snapshot_dir(parts[:-1])


def _capture_file_snapshot(path: Path, *, remaining_budget: int) -> WorkDirFileSnapshot | None:
    try:
        stat_result = path.stat()
    except OSError:
        return None

    size = int(stat_result.st_size)
    mtime_ns = int(stat_result.st_mtime_ns)
    if size > _SNAPSHOT_MAX_FILE_BYTES:
        return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="too_large")
    if remaining_budget <= 0 or size > remaining_budget:
        return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="budget_exceeded")

    try:
        with path.open("rb") as fh:
            head = fh.read(min(size, _SNAPSHOT_BINARY_SNIFF_BYTES))
            if b"\x00" in head:
                return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="binary")
            tail = fh.read()
    except OSError:
        return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="read_error")

    return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=head + tail, content_status="captured")


def snapshot_work_dir_files(work_dir: Path) -> dict[str, WorkDirFileSnapshot]:
    snapshot: dict[str, WorkDirFileSnapshot] = {}
    remaining_budget = _SNAPSHOT_MAX_TOTAL_BYTES
    for root, dirnames, filenames in os.walk(work_dir, topdown=True):
        root_path = Path(root)
        try:
            rel_root = root_path.relative_to(work_dir)
        except ValueError:
            continue
        rel_root_parts = () if rel_root == Path(".") else rel_root.parts
        dirnames[:] = [
            name for name in dirnames if not _should_skip_snapshot_dir(rel_root_parts + (name,))
        ]
        for filename in filenames:
            rel_parts = rel_root_parts + (filename,)
            if _should_skip_snapshot_file(rel_parts):
                continue
            rel_path = "/".join(rel_parts)
            file_path = root_path / filename
            captured = _capture_file_snapshot(file_path, remaining_budget=remaining_budget)
            if captured is None:
                continue
            snapshot[rel_path] = captured
            if captured.content is not None:
                remaining_budget = max(remaining_budget - len(captured.content), 0)
    return snapshot


def _is_binary_snapshot(snapshot: WorkDirFileSnapshot | None) -> bool:
    return snapshot is not None and snapshot.content_status == "binary"


def _snapshot_content_diffable(before: WorkDirFileSnapshot | None, after: WorkDirFileSnapshot | None) -> bool:
    return (
        (before is None or (before.content is not None and before.content_status == "captured"))
        and (after is None or (after.content is not None and after.content_status == "captured"))
    )


def _snapshot_changed(before: WorkDirFileSnapshot | None, after: WorkDirFileSnapshot | None) -> bool:
    if before is None or after is None:
        return before != after
    if before.content is not None and after.content is not None:
        return before.content != after.content
    return before.size != after.size or before.mtime_ns != after.mtime_ns


def _format_omitted_diff_reason(before: WorkDirFileSnapshot | None, after: WorkDirFileSnapshot | None) -> str:
    if _is_binary_snapshot(before) or _is_binary_snapshot(after):
        return "Binary files differ"

    statuses = {
        snapshot.content_status
        for snapshot in (before, after)
        if snapshot is not None and snapshot.content_status != "captured"
    }
    if "too_large" in statuses:
        return f"Large file diff omitted (>{_SNAPSHOT_MAX_FILE_BYTES} bytes)"
    if "budget_exceeded" in statuses:
        return "Diff omitted (snapshot capture budget exceeded)"
    if "read_error" in statuses:
        return "Diff omitted (file could not be read)"
    return "Diff omitted"


def build_work_dir_diff(
    before: dict[str, WorkDirFileSnapshot],
    after: dict[str, WorkDirFileSnapshot],
) -> str:
    lines: list[str] = []
    for rel_path in sorted(set(before) | set(after)):
        before_snapshot = before.get(rel_path)
        after_snapshot = after.get(rel_path)
        if not _snapshot_changed(before_snapshot, after_snapshot):
            continue

        from_path = f"a/{rel_path}" if before_snapshot is not None else "/dev/null"
        to_path = f"b/{rel_path}" if after_snapshot is not None else "/dev/null"
        lines.append(f"diff --git a/{rel_path} b/{rel_path}")
        lines.append(f"--- {from_path}")
        lines.append(f"+++ {to_path}")

        before_size = before_snapshot.size if before_snapshot is not None else 0
        after_size = after_snapshot.size if after_snapshot is not None else 0
        if not _snapshot_content_diffable(before_snapshot, after_snapshot):
            reason = _format_omitted_diff_reason(before_snapshot, after_snapshot)
            lines.append(f"{reason} ({before_size} -> {after_size} bytes)")
            lines.append("")
            continue

        before_text = (
            before_snapshot.content.decode("utf-8", errors="replace").splitlines()
            if before_snapshot is not None and before_snapshot.content is not None
            else []
        )
        after_text = (
            after_snapshot.content.decode("utf-8", errors="replace").splitlines()
            if after_snapshot is not None and after_snapshot.content is not None
            else []
        )
        unified = list(
            difflib.unified_diff(
                before_text,
                after_text,
                fromfile=from_path,
                tofile=to_path,
                lineterm="",
            )
        )
        if unified:
            lines.extend(unified[2:])
        lines.append("")
    return "\n".join(lines).strip()


def _diff_line_level(line: str) -> str:
    if line.startswith("diff --git") or line.startswith("--- ") or line.startswith("+++ "):
        return "muted"
    if line.startswith("@@"):
        return "warning"
    if line.startswith("+"):
        return "success"
    if line.startswith("-"):
        return "error"
    return "tool"


def emit_work_dir_diff_inline(diff_text: str) -> None:
    if not diff_text:
        return
    ui = current_ui()
    ui.emit("-- observed file changes --", stream=sys.stdout, level="muted", transcript_role="file_diff")
    for line in diff_text.splitlines():
        ui.emit(line, stream=sys.stdout, level=_diff_line_level(line), transcript_role="file_diff")


def codex_session_selector(codex: CodexConfig, state: SessionState) -> tuple[bool, str | None]:
    """Whether this turn resumes a session, and which: a session id, "--last", or None."""
    use_resume = codex.sticky_session and (
        state.session_id is not None
        or (not state.consumed_initial_resume and (codex.initial_session_id is not None or codex.resume_last_session))
    )
    session_selector: str | None = None
    if use_resume:
        if state.session_id:
            session_selector = state.session_id
        elif not state.consumed_initial_resume:
            if codex.initial_session_id:
                session_selector = codex.initial_session_id
            elif codex.resume_last_session:
                session_selector = "--last"
    return use_resume, session_selector


def _report_model(state: SessionState, backend: str, model: str) -> None:
    """Say which model a backend runs, the first time and whenever it changes."""
    if state.reported_models.get(backend) != model:
        state.reported_models[backend] = model
        out(f"{backend} model: {model}", level="muted")


def build_codex_command(
    codex: CodexConfig, work_dir: Path, prompt: str, state: SessionState, output_last_message_path: Path
) -> list[str]:
    use_resume, session_selector = codex_session_selector(codex, state)

    cmd = [codex.binary, "exec", "--output-last-message", str(output_last_message_path)]
    if use_resume:
        cmd.extend(["resume", "--json"])
    else:
        cmd.extend(["-C", str(work_dir), "--json"])
    model = resolve_codex_model(codex.binary, codex.model)
    if model:
        _report_model(state, "Codex", model)
        cmd.extend(["--model", model])
    if codex.model_reasoning_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{codex.model_reasoning_effort}"'])
    if codex.skip_git_repo_check:
        cmd.append("--skip-git-repo-check")
    if codex.ephemeral:
        cmd.append("--ephemeral")
    if codex.dangerously_bypass_approvals_and_sandbox:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    cmd.extend(codex.extra_args)
    if use_resume and session_selector:
        cmd.append(session_selector)
    cmd.append(prompt)
    return cmd


def codex_command_mode(codex: CodexConfig, state: SessionState) -> str:
    if codex.mock_responses_file is not None:
        return "mock"
    use_resume = codex.sticky_session and (
        state.session_id is not None
        or (not state.consumed_initial_resume and (codex.initial_session_id is not None or codex.resume_last_session))
    )
    if use_resume:
        return "resume"
    return "exec"


def load_mock_responses(path: Path) -> list[str]:
    if not path.exists():
        raise CodetteError(f"Mock responses file not found: {path}")
    text = path.read_text()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict):
        raw_responses = parsed.get("responses", [])
        if not isinstance(raw_responses, list):
            raise CodetteError("Mock responses JSON object must contain a list at key 'responses'")
        responses = [str(item) for item in raw_responses]
    elif isinstance(parsed, list):
        responses = [str(item) for item in parsed]
    else:
        responses = [
            line.rstrip("\n")
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    if not responses:
        raise CodetteError(f"Mock responses file is empty: {path}")
    return responses


def _run_codex_mock_once(codex: CodexConfig, prompt: str, state: SessionState, verbose: bool) -> str:
    if codex.mock_responses_file is None:
        raise CodetteError("Internal error: mock mode enabled without codex.mock_responses_file")

    if state.mock_responses is None:
        state.mock_responses = load_mock_responses(codex.mock_responses_file)

    if state.mock_index < len(state.mock_responses):
        response = state.mock_responses[state.mock_index]
        used_index = state.mock_index
        state.mock_index += 1
    else:
        if codex.mock_strict:
            raise CodetteError(
                f"Mock responses exhausted after {state.mock_index} turns "
                f"(file: {codex.mock_responses_file})"
            )
        response = state.mock_responses[-1]
        used_index = state.mock_index
        state.mock_index += 1

    if codex.mock_log_file:
        codex.mock_log_file.parent.mkdir(parents=True, exist_ok=True)
        event = {"mock_index": used_index, "prompt": prompt, "response": response}
        with codex.mock_log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")

    if verbose:
        err(
            f"$ [mock-codex] responses={codex.mock_responses_file} index={used_index}",
            level="muted",
        )
        err(f"Prompt:\n{prompt}\n", level="muted")
        err(f"Mock response:\n{response}\n", level="muted")

    current_ui().capture_assistant_message(response)
    return response


def run_codex_mock(codex: CodexConfig, prompt: str, state: SessionState, verbose: bool) -> str:
    return _run_codex_mock_once(codex, prompt, state, verbose)


class MockCodexRunner:
    def __init__(self, mock_config: CodexConfig | None = None) -> None:
        # Mock settings live in [codex]; binding them here lets mock mode
        # serve any backend, whose config is what run() receives.
        self._mock_config = mock_config

    def run(
        self,
        codex: AgentConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        _ = work_dir
        mock_config = self._mock_config or codex
        if not isinstance(mock_config, CodexConfig):
            raise CodetteError("Internal error: mock runner requires codex mock settings")
        response = _run_codex_mock_once(mock_config, prompt, state, verbose)
        if stop_controller.requested:
            raise StopAfterTurn("Stop requested by user")
        return response


def emit_streamed_agent_message(message: str, state: SessionState, stream_messages: bool) -> None:
    rendered = message.strip()
    if not rendered or not stream_messages:
        return
    if state.live_output_callback is not None:
        state.live_output_callback(rendered + "\n")
    if state.suppress_console_stream:
        return
    current_ui().emit(
        rendered,
        stream=sys.stdout,
        level="info",
        raw=True,
        transcript_role="raw_output",
    )


def finish_agent_message(
    message: str, last_streamed_message: str | None, state: SessionState, stream_messages: bool
) -> None:
    """Stream the final message if it was not already streamed, and record it in the transcript."""
    if message.strip() != (last_streamed_message or "").strip():
        emit_streamed_agent_message(message, state, stream_messages)
    transcript_has_raw_stream = (
        stream_messages
        and current_ui().cfg.transcript_capture_mode == "full"
        and not state.suppress_console_stream
    )
    if not transcript_has_raw_stream:
        current_ui().capture_assistant_message(message)


class _UsageLimitError(CodetteError):
    pass


class _ActiveWriterError(CodetteError):
    """``codex exec`` could not resume a session because another process, usually the account's
    app-server daemon, holds its writer lock."""

    def __init__(self, message: str, thread_id: str) -> None:
        super().__init__(message)
        self.thread_id = thread_id


ACTIVE_WRITER_MESSAGE = "already has an active writer"


class ProviderExhaustedError(CodetteError):
    """With --best-provider, the active provider ran out of usage; the provider selector decides what next.

    ``depleted`` means one account hit its limit and others may remain; otherwise no account is usable.
    """

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        depleted: bool,
        resets_at: float | None = None,
        session_limited: bool = False,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.depleted = depleted
        self.resets_at = resets_at
        self.session_limited = session_limited


class _ModelUnavailableError(CodetteError):
    """The account cannot use the requested model, for example because its plan does not offer it. Another
    account may."""


class _ModelCapacityError(CodetteError):
    """A transient capacity or overload error; progressed means the failed attempt did work first."""

    def __init__(self, message: str, *, progressed: bool = False) -> None:
        super().__init__(message)
        self.progressed = progressed


# Case-insensitive substrings for transient operational errors only.
RETRYABLE_TRANSIENT_ERROR_MESSAGES = [
    "Selected model is at capacity",
    "Server is overloaded",
    "Service temporarily unavailable",
    "This content was flagged for possible",
]

# Lower-case fragments of connection failures, retried like capacity errors. Covers Codex
# ("Connection failed: error sending request", "stream disconnected") and Claude Code
# ("Can't reach the API server ... (EAI_AGAIN)") wording.
NETWORK_ERROR_MESSAGES = [
    "connection failed",
    "error sending request",
    "stream disconnected",
    "can't reach the api server",
    "connection error",
    "connection reset",
    "connection refused",
    "dns error",
    "request timed out",
    "socket hang up",
    "eai_again",
    "enotfound",
    "econnreset",
    "econnrefused",
    "etimedout",
]


_FAILURE_SUMMARY_MAX_MESSAGES = 5
_FAILURE_SUMMARY_MAX_LINE_CHARS = 500
_FAILURE_SUMMARY_MAX_CHARS = 2000


def summarize_failure_output(error_messages: list[str], output_tail: str) -> str:
    """Short failure description: the last few error messages, else the last few output lines."""
    messages: list[str] = []
    for message in error_messages:
        message = " ".join(message.split())
        if message and (not messages or messages[-1] != message):
            messages.append(message)
    if not messages:
        messages = [line.strip() for line in output_tail.splitlines() if line.strip()]
    lines = [
        m if len(m) <= _FAILURE_SUMMARY_MAX_LINE_CHARS else m[:_FAILURE_SUMMARY_MAX_LINE_CHARS] + "..."
        for m in messages[-_FAILURE_SUMMARY_MAX_MESSAGES:]
    ]
    summary = "\n".join(lines)
    if len(summary) > _FAILURE_SUMMARY_MAX_CHARS:
        summary = "..." + summary[-_FAILURE_SUMMARY_MAX_CHARS:]
    return summary or "unknown error"


def save_failure_output(prefix: str, output: str) -> str:
    """Write the raw output of a failed invocation to a temp file; returns a note naming it."""
    if not output.strip():
        return ""
    try:
        fd, path = tempfile.mkstemp(prefix=prefix, suffix=".log")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(output)
    except OSError:
        return ""
    return f"\nFull output: {path}"


def _codex_error_message(line: str) -> str | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return line.strip()[6:].strip() or None if line.strip().lower().startswith("error:") else None
    if not isinstance(event, dict) or event.get("type") not in {"error", "turn.failed"}:
        return None
    error = event.get("error", event)
    message = error.get("message") if isinstance(error, dict) else error
    return str(message).strip() or None if message else None


def _codex_failure_kind(line: str) -> str | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        if not line.strip().lower().startswith("error:"):
            return None
        error = line.strip()[6:]
    else:
        if not isinstance(event, dict) or event.get("type") not in {"error", "turn.failed"}:
            return None
        error = event.get("error", event)
    if isinstance(error, dict):
        code = error.get("code", error.get("codexErrorInfo", ""))
        message = str(error.get("message", ""))
    else:
        code = ""
        message = str(error)
    normalized = message.lower().replace("\u2019", "'")
    if isinstance(code, str) and code.replace("_", "").lower() == "usagelimitexceeded":
        return "usage"
    if any(fragment in normalized for fragment in NETWORK_ERROR_MESSAGES):
        return "capacity"
    if any(fragment.lower() in normalized for fragment in RETRYABLE_TRANSIENT_ERROR_MESSAGES if fragment.strip()):
        return "capacity"
    if any(fragment in normalized for fragment in (
        "you've hit your usage limit", "usage limit exceeded", "usage_limit_exceeded",
        "out of tokens",
    )):
        return "usage"
    if any(fragment in normalized for fragment in MODEL_UNAVAILABLE_MESSAGES):
        return "model"
    return "other"


# Lower-case fragments of errors meaning the account cannot use the requested model.
MODEL_UNAVAILABLE_MESSAGES = [
    "is not supported when using codex with",
    "does not have access to the model",
    "do not have access to the model",
]


CAPACITY_BACKOFF_INITIAL_SECONDS = 5.0
CAPACITY_BACKOFF_MAX_SECONDS = 60.0


def capacity_retry_delay(backoff: float, exc: _ModelCapacityError) -> tuple[float, float]:
    """The jittered wait before retrying after a capacity error, and the backoff for the next one.

    Capacity errors retry indefinitely. An attempt that did work before failing ends one outage, so the
    next failure starts a new one from the initial backoff.
    """
    if exc.progressed:
        backoff = CAPACITY_BACKOFF_INITIAL_SECONDS
    delay = random.uniform(backoff, backoff * 2)
    return delay, min(backoff * 2, CAPACITY_BACKOFF_MAX_SECONDS)


def _is_work_item_event(line: str) -> bool:
    """Whether a Codex JSON event reports a turn item other than an error, i.e. the turn did work."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return False
    if not isinstance(event, dict) or not str(event.get("type", "")).startswith("item."):
        return False
    item = event.get("item")
    return not (isinstance(item, dict) and item.get("type") == "error")


def _wait_for_capacity_retry(delay: float, stop_controller: StopController, *, between_tasks: bool = False) -> None:
    """Sleep, stopping on a request to stop after the turn; between tasks, also on one to stop after the task."""
    deadline = time.monotonic() + delay
    while True:
        if stop_controller.requested or (between_tasks and stop_controller.task_end_requested):
            raise StopAfterTurn("Stop requested by user")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.1))


# App-server error codes (TurnError.codexErrorInfo) retried like capacity errors.
_SERVER_CAPACITY_ERRORS = {
    "serverOverloaded",
    "internalServerError",
    "rateLimitExceeded",
    "httpConnectionFailed",
    "responseStreamConnectionFailed",
    "responseStreamDisconnected",
    "responseTooManyFailedAttempts",
}
# Items that do not show the turn did work.
_SERVER_NON_WORK_ITEMS = {"userMessage", "hookPrompt", "error"}


def _parse_config_value(raw: str) -> object:
    try:
        return tomllib.loads(f"value = {raw}")["value"]
    except tomllib.TOMLDecodeError:
        return raw


def _server_session_params(codex: CodexConfig, work_dir: Path) -> tuple[dict[str, object], dict[str, object]]:
    """thread/start and thread/resume parameters, and per-turn overrides, equivalent to the exec command line."""
    config: dict[str, object] = {}
    model = resolve_codex_model(codex.binary, codex.model)
    service_tier: object = None
    args = list(codex.extra_args)
    while args:
        arg = args.pop(0)
        if arg in {"-c", "--config"} and args:
            key, sep, raw = args.pop(0).partition("=")
            if not sep:
                raise CodetteError(f"codex.extra_args: expected key=value after {arg}")
            value = _parse_config_value(raw.strip())
            if key.strip() == "service_tier":
                service_tier = value
            else:
                config[key.strip()] = value
        elif arg in {"--enable", "--disable"} and args:
            config[f"features.{args.pop(0)}"] = arg == "--enable"
        elif arg in {"-m", "--model"} and args:
            model = args.pop(0)
        else:
            raise CodetteError(
                f'codex.extra_args entry {arg!r} is not supported with codex.transport = "server"; '
                "use -c key=value, --enable, --disable or --model"
            )
    # Unattended like `codex exec`: never ask for approval.
    params: dict[str, object] = {"cwd": str(work_dir), "approvalPolicy": "never"}
    if codex.dangerously_bypass_approvals_and_sandbox:
        params["sandbox"] = "danger-full-access"
    if model:
        params["model"] = model
    if config:
        params["config"] = config
    if service_tier is not None:
        params["serviceTier"] = service_tier
    turn: dict[str, object] = {}
    if model:
        turn["model"] = model
    if codex.model_reasoning_effort:
        turn["effort"] = codex.model_reasoning_effort
    return params, turn


def _turn_error_kind(error: dict[str, object]) -> str:
    info = error.get("codexErrorInfo")
    if info == "usageLimitExceeded":
        return "usage"
    if (isinstance(info, str) and info in _SERVER_CAPACITY_ERRORS) or (
        isinstance(info, dict) and any(key in _SERVER_CAPACITY_ERRORS for key in info)
    ):
        return "capacity"
    return _codex_failure_kind(json.dumps({"type": "error", "message": str(error.get("message", ""))})) or "other"


def _wait_for_thread_idle(
    connection: codex_app_server.AppServerConnection, thread_id: str, stop_controller: StopController
) -> None:
    """Wait for a turn someone else started in this thread to end."""
    while True:
        if stop_controller.requested:
            raise StopAfterTurn("Stop requested by user")
        for message in connection.messages(1.0):
            params = message.get("params") or {}
            if message.get("method") == "turn/completed" and params.get("threadId") == thread_id:
                return
            if stop_controller.requested:
                raise StopAfterTurn("Stop requested by user")
        if codex_app_server.thread_status(connection, thread_id) != "active":
            return


def _run_app_server_turn(
    connection: codex_app_server.AppServerConnection,
    codex: CodexConfig,
    thread_id: str,
    prompt: str,
    turn_overrides: dict[str, object],
    state: SessionState,
    stop_controller: StopController,
) -> str:
    stream_messages = codex.output_mode == "text"
    raw_tail = ""
    error_messages: list[str] = []
    last_agent_message: str | None = None
    progressed = False
    turn_id: str | None = None
    try:
        result = connection.request(
            "turn/start",
            {"threadId": thread_id, "input": [{"type": "text", "text": prompt, "text_elements": []}], **turn_overrides},
        )
        turn_id = str(result["turn"]["id"])
        while True:
            completed: dict[str, object] | None = None
            for message in connection.messages(1.0):
                raw_tail = (raw_tail + json.dumps(message) + "\n")[-262_144:]
                method = message.get("method")
                params = message.get("params") or {}
                if "id" in message and method:
                    # Approval or input requests; turns run with approvals off, so refuse anything else.
                    connection.respond_error(message["id"], "codette does not answer app-server requests")
                    err(f"Declined an unexpected Codex app-server request: {method}", level="warning")
                    continue
                if params.get("threadId") not in (None, thread_id):
                    continue
                item = params.get("item") or {}
                if method == "item/started" and item.get("type") not in _SERVER_NON_WORK_ITEMS:
                    progressed = True
                elif method == "item/completed" and item.get("type") == "agentMessage":
                    text = str(item.get("text") or "")
                    if text.strip():
                        last_agent_message = text
                        emit_streamed_agent_message(text, state, stream_messages)
                elif method == "error":
                    detail = (params.get("error") or {}).get("message")
                    if detail:
                        error_messages = (error_messages + [str(detail)])[-20:]
                elif method == "turn/completed" and (params.get("turn") or {}).get("id") == turn_id:
                    completed = params["turn"]
                    break
            if completed is not None:
                break
    except KeyboardInterrupt:
        # The turn runs in the daemon and would outlive Codette; stop it too.
        if turn_id is not None:
            try:
                connection.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=5)
            except CodetteError:
                pass
        raise
    except codex_app_server.AppServerError as exc:
        raise CodetteError(f"Codex app-server turn failed: {exc}") from exc

    status = completed.get("status")
    if status == "completed":
        if last_agent_message is None:
            raise CodetteError("Codex app-server turn completed without a final assistant message")
        finish_agent_message(last_agent_message, last_agent_message, state, stream_messages)
        if stop_controller.requested:
            raise StopAfterTurn("Stop requested by user")
        return last_agent_message
    if status == "interrupted":
        raise CodetteError(
            "Codex turn was interrupted outside Codette (for example from the Codex TUI attached to this session)"
        )
    error = completed.get("error") if isinstance(completed.get("error"), dict) else {}
    assert isinstance(error, dict)
    if error.get("message"):
        error_messages = (error_messages + [str(error["message"])])[-20:]
    summary = summarize_failure_output(error_messages, raw_tail)
    kind = _turn_error_kind(error)
    failure = f"Codex app-server turn failed: {summary}"
    if kind == "usage":
        raise _UsageLimitError(failure)
    if kind == "capacity":
        raise _ModelCapacityError(failure, progressed=progressed)
    full_output = save_failure_output("codette_codex_failure_", raw_tail)
    if kind == "model":
        raise _ModelUnavailableError(failure + full_output)
    raise CodetteError(failure + full_output)


class SubprocessCodexRunner:
    def __init__(self) -> None:
        self._account_home_cache: AccountHomeCache = {}
        # With --best-account, the selected account is kept across turns until it hits its usage limit.
        self._best_account: AccountResolution | None = None
        # Whether the account a resumed session ran under has been considered for reuse.
        self._restore_checked = False
        # The Codex home the latest turn ran under.
        self._home = codex_app_server.default_codex_home()
        # With codex.transport = "server", the home whose daemon each thread was last loaded into.
        self._loaded_in: dict[str, Path] = {}
        # Use the server transport for the rest of the run: `codex exec` found the session held by a daemon.
        self._server_fallback = False
        # Usage-limit failures per account during the current logical turn, which with
        # --best-provider can span several run() calls.
        self._failures: dict[Path, int] = {}

    def run(
        self,
        codex: AgentConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        if not isinstance(codex, CodexConfig):
            raise CodetteError("Internal error: Codex runner received a non-Codex backend config")
        failures = self._failures
        backoff = CAPACITY_BACKOFF_INITIAL_SECONDS
        account_backoff = 60.0
        released: set[str] = set()
        while True:
            if stop_controller.requested:
                raise StopAfterTurn("Stop requested by user")
            try:
                response = self._run_once(codex, work_dir, prompt, state, stop_controller, verbose)
                failures.clear()
                return response
            except _ActiveWriterError as exc:
                if exc.thread_id in released:
                    raise
                try:
                    recovered = self._recover_active_writer(codex, work_dir, exc, stop_controller)
                except CodetteError as recovery_error:
                    err(f"Could not recover Codex session {exc.thread_id}: {recovery_error}", level="warning")
                    recovered = False
                if not recovered:
                    raise
                released.add(exc.thread_id)
            except NoAvailableAccountError as exc:
                if codex.best_provider:
                    failures.clear()
                    raise ProviderExhaustedError("codex", f"No Codex account is usable. {exc}", depleted=False) from exc
                if not codex.best_account:
                    raise
                err(
                    f"No Codex accounts are currently usable; checking again in {account_backoff / 60:g} minutes.",
                    level="warning",
                )
                _wait_for_capacity_retry(account_backoff, stop_controller)
                account_backoff = min(account_backoff * 2, 8 * 60 * 60)
                # Account availability waits can outlast usage resets. Retry recovered accounts afresh.
                failures.clear()
                backoff = CAPACITY_BACKOFF_INITIAL_SECONDS
            except _ModelCapacityError as exc:
                account_backoff = 60.0
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user") from exc
                delay, backoff = capacity_retry_delay(backoff, exc)
                err(f"Transient Codex error; retrying this turn in {delay:.1f}s. {exc}", level="warning")
                _wait_for_capacity_retry(delay, stop_controller)
            except _ModelUnavailableError as exc:
                account_backoff = 60.0
                name = state.account
                if not codex.best_account or name is None:
                    raise
                self._best_account = None
                state.unusable_accounts.add(("codex", name, codex.model))
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user") from exc
                message = (
                    f"Codex account {name} cannot use {codex.model or 'the default model'}; "
                    "skipping it for that model for the rest of this run."
                )
                if codex.best_provider:
                    raise ProviderExhaustedError("codex", f"{message} {exc}", depleted=True) from exc
                err(f"{message} Re-querying best and retrying this turn. {exc}", level="warning")
            except _UsageLimitError as exc:
                account_backoff = 60.0
                self._best_account = None
                if not codex.best_account or state.selected_account_home is None:
                    raise
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user") from exc
                home = state.selected_account_home
                failures[home] = failures.get(home, 0) + 1
                if failures[home] >= 2:
                    if codex.best_provider:
                        failures.clear()
                        raise ProviderExhaustedError(
                            "codex",
                            f"Codex account {home} hit its usage limit twice during this turn; "
                            f"the account helper may report stale usage. {exc}",
                            depleted=False,
                        ) from exc
                    raise CodetteError(
                        f"Account {home} hit its usage limit twice while retrying the same turn; "
                        f"stopping to prevent a retry loop. The account helper may report stale usage. {exc}"
                    ) from exc
                if codex.best_provider:
                    raise ProviderExhaustedError(
                        "codex", f"Codex account {home} hit its usage limit. {exc}", depleted=True
                    ) from exc
                err(f"Account {home} hit its usage limit; re-querying best and retrying this turn.", level="warning")

    def _recover_active_writer(
        self, codex: CodexConfig, work_dir: Path, exc: _ActiveWriterError, stop_controller: StopController
    ) -> bool:
        """Handle a session that this account's app-server daemon holds, typically left loaded by an interactive
        Codex session: switch this run to the server transport and join it there, or, if this configuration
        cannot run through the daemon, release the session. Returns whether the turn can be retried."""
        thread_id = exc.thread_id
        connection = codex_app_server.connect(self._home, binary=codex.binary, start=False)
        if connection is None:
            return False  # held by another process, such as a concurrent `codex exec`
        with connection:
            status = codex_app_server.thread_status(connection, thread_id)
            if status == "notLoaded":
                return False
            try:
                _server_session_params(codex, work_dir)
            except CodetteError as unsupported:
                err(f"Cannot join Codex session {thread_id} through the app-server: {unsupported}", level="warning")
            else:
                err(
                    f"Codex session {thread_id} is held by the app-server for {self._home} (for example by the "
                    "Codex TUI); running this and later turns through it.",
                    level="warning",
                )
                self._server_fallback = True
                return True
            announced = False
            while status == "active":
                if not announced:
                    err(
                        f"Codex session {thread_id} has a turn running in the app-server for {self._home} "
                        "(for example one started from the Codex TUI); waiting for it to finish.",
                        level="warning",
                    )
                    announced = True
                _wait_for_capacity_retry(5.0, stop_controller)
                status = codex_app_server.thread_status(connection, thread_id)
            err(
                f"Codex session {thread_id} is held by the app-server for {self._home}; releasing it and retrying.",
                level="warning",
            )
            codex_app_server.release_thread(connection, thread_id)
        return True

    def _run_server_turn(
        self,
        codex: CodexConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
        home: Path,
    ) -> str:
        """Run one turn through the account's app-server daemon (codex.transport = "server")."""
        use_resume, selector = codex_session_selector(codex, state)
        if selector == "--last":
            raise CodetteError(
                'codex.resume_last_session is not supported with codex.transport = "server"; '
                "set codex.initial_session_id or pass --session-id"
            )
        thread_params, turn_overrides = _server_session_params(codex, work_dir)
        if use_resume and selector is not None:
            previous = self._loaded_in.get(selector)
            if previous is not None and previous != home:
                self._release_elsewhere(codex, previous, selector)

        def started() -> None:
            err(f"Starting the Codex app-server daemon for {home}.", level="muted")

        connection = codex_app_server.connect(home, binary=codex.binary, on_start=started)
        assert connection is not None
        with connection:
            try:
                if use_resume and selector is not None:
                    if verbose:
                        err(f"[app-server {home}] thread/resume {selector}", level="muted")
                    result = connection.request(
                        "thread/resume", {**thread_params, "threadId": selector, "excludeTurns": True}
                    )
                else:
                    if verbose:
                        err(f"[app-server {home}] thread/start in {work_dir}", level="muted")
                    result = connection.request(
                        "thread/start", {**thread_params, **({"ephemeral": True} if codex.ephemeral else {})}
                    )
            except codex_app_server.AppServerError as exc:
                raise CodetteError(f"Codex app-server could not open the session: {exc}") from exc
            thread = result["thread"]
            thread_id = str(thread["id"])
            self._loaded_in[thread_id] = home
            if codex.sticky_session:
                state.session_id = thread_id
                state.consumed_initial_resume = True
            if (thread.get("status") or {}).get("type") == "active":
                err(
                    f"Codex session {thread_id} already has a turn running (for example one started from the "
                    "Codex TUI); waiting for it to finish before starting this one.",
                    level="warning",
                )
                _wait_for_thread_idle(connection, thread_id, stop_controller)
            if verbose:
                err(f"Prompt:\n{prompt}\n", level="muted")
            return _run_app_server_turn(
                connection, codex, thread_id, prompt, turn_overrides, state, stop_controller
            )

    def _release_elsewhere(self, codex: CodexConfig, home: Path, thread_id: str) -> None:
        """Unload a thread from another account's daemon before using it here; writer locks are per account."""
        connection = codex_app_server.connect(home, binary=codex.binary, start=False)
        if connection is None:
            return
        with connection:
            if codex_app_server.thread_status(connection, thread_id) not in {"notLoaded", "active"}:
                err(f"Releasing Codex session {thread_id} from the app-server for {home}.", level="muted")
                codex_app_server.release_thread(connection, thread_id)
        self._loaded_in.pop(thread_id, None)

    def _restored_account(self, codex: CodexConfig, state: SessionState) -> AccountResolution | None:
        """The account a resumed session last ran under, while it has capacity, so its cached context is kept."""
        name = state.account
        if name is None or name in excluded_accounts(codex, state):
            return None
        try:
            records = account_statuses("codex", codex.binary, name=name)
            record = records[0] if records else {}
            usable = record.get("usable") is not False or bool(record.get("error"))
            if codex.best_provider and record.get("selection") not in (None, "subscription"):
                usable = False  # credits only
            account = (
                resolve_codex_account(
                    account_name=name,
                    best_account=False,
                    codex_binary=codex.binary,
                    home_cache=self._account_home_cache,
                )
                if usable
                else None
            )
        except CodetteError as exc:
            err(f"Cannot reuse Codex account {name} from the checkpoint; re-querying best. {exc}", level="warning")
            return None
        if account is None:
            message = f"Codex account {name} from the checkpoint has no capacity left"
            if codex.best_provider:
                raise ProviderExhaustedError("codex", f"{message}.", depleted=True)
            err(f"{message}; re-querying best.", level="warning")
            return None
        err(f"Resuming on Codex account {name}; keeping it until it runs out.", level="info")
        return account

    def _run_once(
        self,
        codex: CodexConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        account: AccountResolution | None
        if codex.best_account and self._best_account is None and not self._restore_checked:
            self._restore_checked = True
            self._best_account = self._restored_account(codex, state)
        if codex.best_account and self._best_account is not None:
            account = self._best_account
        else:
            account = resolve_codex_account(
                account_name=codex.account_name,
                best_account=codex.best_account,
                codex_binary=codex.binary,
                home_cache=self._account_home_cache,
                # Spending credits are not plan capacity; switch providers instead of using them.
                no_credits=codex.best_provider,
                exclude=excluded_accounts(codex, state),
            )
            if codex.best_account and account is not None:
                self._best_account = replace(account, diagnostics=())
        environment = os.environ.copy()
        state.account = account.name if account is not None else None
        if account is not None:
            environment["CODEX_HOME"] = str(account.codex_home)
            for diagnostic in account.diagnostics:
                err(f"Codex account helper: {diagnostic}", level="warning")
            if state.selected_account_home != account.codex_home:
                err(f"Using Codex account home: {account.codex_home}", level="muted")
                state.selected_account_home = account.codex_home
        self._home = account.codex_home if account is not None else codex_app_server.default_codex_home()
        if codex.transport == "server" or self._server_fallback:
            return self._run_server_turn(codex, work_dir, prompt, state, stop_controller, verbose, self._home)
        _, resume_selector = codex_session_selector(codex, state)

        fd, temp_path = tempfile.mkstemp(prefix="codette_last_msg_", suffix=".txt")
        os.close(fd)
        output_path = Path(temp_path)
        cmd = build_codex_command(codex, work_dir, prompt, state, output_path)
        if verbose:
            if account is not None:
                err(f"CODEX_HOME={account.codex_home}", level="muted")
            err(f"$ {' '.join(shlex.quote(c) for c in cmd)}", level="muted")
            err(f"Prompt:\n{prompt}\n", level="muted")

        stream_messages = codex.output_mode == "text"
        error_tail = ""
        error_messages: list[str] = []
        failure_kind: str | None = None
        streamed_thread_id: str | None = None
        last_agent_message: str | None = None
        progressed = False
        return_code: int

        def emit_agent_message(message: str) -> None:
            emit_streamed_agent_message(message, state, stream_messages)

        try:
            with agent_process(
                cmd,
                cwd=str(work_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=environment,
            ) as proc:
                assert proc.stdout is not None
                for line in proc.stdout:
                    error_tail = (error_tail + line)[-262_144:]
                    failure = _codex_failure_kind(line)
                    if failure is not None:
                        failure_kind = failure
                        error_message = _codex_error_message(line)
                        if error_message:
                            error_messages = (error_messages + [error_message])[-20:]
                    elif not progressed:
                        progressed = _is_work_item_event(line)
                    thread_id, agent_message = parse_codex_json_event(line)
                    if thread_id:
                        streamed_thread_id = thread_id
                    if agent_message is not None:
                        last_agent_message = agent_message
                        emit_agent_message(agent_message)
                return_code = proc.wait()
        except KeyboardInterrupt:
            raise

        if return_code != 0:
            output_path.unlink(missing_ok=True)
            err_msg = summarize_failure_output(error_messages, error_tail)
            if ACTIVE_WRITER_MESSAGE in err_msg and resume_selector and resume_selector != "--last":
                raise _ActiveWriterError(f"codex exec failed ({return_code}): {err_msg}", resume_selector)
            if failure_kind in {"usage", "capacity", "model"}:
                if codex.sticky_session and streamed_thread_id:
                    state.session_id = streamed_thread_id
                    state.consumed_initial_resume = True
                message = f"codex exec failed ({return_code}): {err_msg}"
                if failure_kind == "usage":
                    raise _UsageLimitError(message)
                if failure_kind == "capacity":
                    raise _ModelCapacityError(message, progressed=progressed)
            full_output = save_failure_output("codette_codex_failure_", error_tail)
            if failure_kind == "model":
                raise _ModelUnavailableError(f"codex exec failed ({return_code}): {err_msg}{full_output}")
            raise CodetteError(f"codex exec failed ({return_code}): {err_msg}{full_output}")

        if codex.sticky_session:
            if streamed_thread_id:
                state.session_id = streamed_thread_id
            state.consumed_initial_resume = True

        if output_path.exists():
            message = output_path.read_text().strip()
        else:
            if not last_agent_message:
                raise CodetteError("Could not read final assistant message from output file or parse command output")
            message = last_agent_message
        output_path.unlink(missing_ok=True)

        finish_agent_message(message, last_agent_message, state, stream_messages)
        if stop_controller.requested:
            raise StopAfterTurn("Stop requested by user")

        return message


def make_codex_runner(codex: CodexConfig) -> CodexRunner:
    if codex.mock_responses_file is not None:
        return MockCodexRunner()
    return SubprocessCodexRunner()


def run_codex(
    codex: CodexConfig,
    work_dir: Path,
    prompt: str,
    state: SessionState,
    stop_controller: StopController,
    verbose: bool,
) -> str:
    return make_codex_runner(codex).run(codex, work_dir, prompt, state, stop_controller, verbose)
