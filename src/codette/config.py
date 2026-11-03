from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .common import CodetteError

try:
    import tomllib
except ModuleNotFoundError as exc:  # pragma: no cover
    raise SystemExit("Python 3.11+ is required (tomllib missing).") from exc


CODEX_TRANSPORTS = ("exec", "server")


@dataclass
class CodexConfig:
    binary: str
    model: str | None
    model_reasoning_effort: str | None
    mock_responses_file: Path | None
    mock_log_file: Path | None
    mock_strict: bool
    extra_args: list[str]
    skip_git_repo_check: bool
    ephemeral: bool
    dangerously_bypass_approvals_and_sandbox: bool
    initial_session_id: str | None
    resume_last_session: bool
    sticky_session: bool
    output_mode: str
    account_name: str | None = None
    best_account: bool = False
    # Set by --best-provider: report exhausted accounts to the provider selector instead of waiting.
    best_provider: bool = False
    # "exec" runs `codex exec` per turn; "server" runs turns through the account's app-server daemon.
    transport: str = "exec"
    # Managed accounts --best-account and --best-provider never select.
    exclude_accounts: list[str] = field(default_factory=list)


@dataclass
class ClaudeConfig:
    binary: str = "claude"
    model: str | None = None
    effort: str | None = None
    extra_args: list[str] = field(default_factory=list)
    dangerously_skip_permissions: bool = False
    permission_mode: str | None = None
    no_session_persistence: bool = False
    initial_session_id: str | None = None
    resume_last_session: bool = False
    sticky_session: bool = False
    output_mode: str = "json"
    usage_limit_retry: bool = True
    account_name: str | None = None
    best_account: bool = False
    # Set by --best-provider: report exhausted accounts to the provider selector instead of waiting.
    best_provider: bool = False
    # When set, Claude Code's own refusal fallback is disabled and Codette handles a refused turn: first on
    # Codex with the task's model if refusal_fallback_codex and a Codex account has subscription capacity,
    # then on each of these models after the refused one, in order. The next turn returns to the task's model.
    refusal_fallback: list[str] = field(default_factory=list)
    refusal_fallback_codex: bool = True
    # Managed accounts --best-account and --best-provider never select.
    exclude_accounts: list[str] = field(default_factory=list)


BACKENDS = ("codex", "claude")
AgentConfig = CodexConfig | ClaudeConfig


@dataclass
class BehaviorConfig:
    max_keep_going: int
    yes_values: set[str]
    no_values: set[str]
    none_values: set[str]
    stop_on_task_error: bool
    wip_commit_every_n_turns: int


@dataclass
class SeriesConfig:
    enabled: bool


@dataclass
class PromptConfig:
    derive_task_id: str
    initial: str
    is_done: str
    keep_going: str
    move_to_done: str
    commit: str
    wip_commit: str
    series_boundary: str = (
        "TODO item {task_id} has just been completed and committed.\n"
        "{completed_tasks} TODO item(s) have completed in this run.\n\n"
        "Read TODO.md and DONE.md in the current working directory. Determine whether completing {task_id} "
        "finished a series of related TODO items, such as a numbered/prefixed sequence like X.1 through X.N "
        "or any other series convention visible in the tracker files.\n\n"
        "Reply with exactly one character:\n"
        "y if completing {task_id} finished a series and the series-end prompt should run\n"
        "n if this did not finish a series\n"
        "No other text."
    )
    series_complete: str = (
        "The TODO series ending with {task_id} has just completed.\n"
        "{completed_tasks} TODO item(s) have completed in this run.\n\n"
        "Review TODO.md, DONE.md, git diff, and the working tree for integration issues across the "
        "completed series. Perform any needed cleanup, documentation updates, tests, or follow-up commits.\n"
        "If there is nothing to do, reply with a short explanation."
    )
    series_is_done: str = (
        "The TODO series ending with {task_id} has completed, and series-end follow-up work has run.\n"
        "Inspect TODO.md, DONE.md, git diff, and the working tree.\n\n"
        "Is the series-end follow-up fully complete?\n\n"
        "Reply with exactly one character:\n"
        "y if the series-end follow-up is fully done\n"
        "n if more series-end follow-up is still required\n"
        "No other text."
    )
    series_keep_going: str = (
        "The TODO series ending with {task_id} still needs series-end follow-up after {turn_count} work turns.\n"
        "Enumerate the remaining follow-up work in the task tracker tool, then implement it. "
        "Keep going until the series-end follow-up is complete."
    )
    requires_tests: str = (
        "TODO item {task_id} includes optional testing guidance.\n"
        "Task text:\n"
        "{task_text}\n\n"
        "Should this task require tests?\n\n"
        "Reply with exactly one character:\n"
        "y if tests are required\n"
        "n if tests are not required\n"
        "No other text."
    )
    switch_task: str = (
        "TODO item {task_id} is blocked by {blocker_id}, so Codette will work on {blocker_id} next and "
        "return to {task_id} once it is unblocked.\n"
        "Create a WIP commit of the progress on {task_id} so far, limited to files under the current "
        "working directory, so it stays separate from the work on {blocker_id}. Do not start {blocker_id} yet.\n"
        "If there is nothing to commit, reply with a short explanation."
    )
    initial_no_tests: str = (
        "TODO item {task_id}: Fully, completely, expansively, and exhaustively complete the step in TODO.md. "
        "Go beyond the letter to the spirit of the task. "
        "Do not add or run tests unless that is strictly necessary to fix a discovered bug or prevent regression."
    )


@dataclass
class QueuetieConfig:
    enabled: bool = False
    binary: str = "queuetie"
    # When a task is not done and queuetie reports it blocked, work on a ready blocker first.
    switch_to_blockers: bool = True
    # With managed accounts, steer task selection away from models no account has capacity for.
    exclude_unavailable_models: bool = True


@dataclass
class AppConfig:
    codex: CodexConfig
    behavior: BehaviorConfig
    series: SeriesConfig
    prompts: PromptConfig
    checkpoint: CheckpointConfig
    event_log: EventLogConfig
    ui: UiConfig
    queuetie: QueuetieConfig = field(default_factory=QueuetieConfig)
    backend: str = "codex"
    claude: ClaudeConfig = field(default_factory=ClaudeConfig)
    # --best-provider: switch between Codex and Claude as their accounts run out. The selector is
    # runtime state shared by every task-specific copy of this config.
    best_provider: bool = False
    provider_selector: Any = None

    @property
    def agent(self) -> AgentConfig:
        """Configuration for the selected agent backend."""
        return self.claude if self.backend == "claude" else self.codex


@dataclass
class CheckpointConfig:
    enabled: bool
    file: Path | None


@dataclass
class EventLogConfig:
    enabled: bool
    file: Path | None


@dataclass
class UiConfig:
    color: str
    transcript_enabled: bool
    transcript_file: Path | None
    fold_tool_output: bool
    tool_output_head_lines: int
    tool_output_tail_lines: int
    transcript_capture_mode: str = "messages"


def _resolve_optional_path(config_dir: Path, value: Any) -> Path | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = (config_dir / candidate).resolve()
    return candidate


def _account_names(value: Any, key: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(name, str) and name.strip() for name in value):
        raise CodetteError(f"{key} must be a list of account names")
    return [name.strip() for name in value]


def _load_claude_config(claude_raw: Any) -> ClaudeConfig:
    if not isinstance(claude_raw, dict):
        raise CodetteError("claude must be a TOML table")

    def optional_str(key: str) -> str | None:
        value = claude_raw.get(key)
        return str(value).strip() or None if value else None

    claude = ClaudeConfig(
        binary=str(claude_raw.get("binary", "claude")),
        model=optional_str("model"),
        effort=optional_str("effort"),
        extra_args=[str(arg) for arg in claude_raw.get("extra_args", [])],
        dangerously_skip_permissions=bool(claude_raw.get("dangerously_skip_permissions", False)),
        permission_mode=optional_str("permission_mode"),
        no_session_persistence=bool(claude_raw.get("no_session_persistence", False)),
        initial_session_id=optional_str("initial_session_id"),
        resume_last_session=bool(claude_raw.get("resume_last_session", False)),
        sticky_session=bool(claude_raw.get("sticky_session", False)),
        output_mode=str(claude_raw.get("output_mode", "json")).strip().lower(),
        usage_limit_retry=bool(claude_raw.get("usage_limit_retry", True)),
        refusal_fallback=claude_raw.get("refusal_fallback", []),
        refusal_fallback_codex=claude_raw.get("refusal_fallback_codex", True),
        exclude_accounts=_account_names(claude_raw.get("exclude_accounts", []), "claude.exclude_accounts"),
    )
    if not isinstance(claude.refusal_fallback, list) or not all(
        isinstance(model, str) and model.strip() for model in claude.refusal_fallback
    ):
        raise CodetteError("claude.refusal_fallback must be a list of model names")
    claude.refusal_fallback = [model.strip() for model in claude.refusal_fallback]
    if not isinstance(claude.refusal_fallback_codex, bool):
        raise CodetteError("claude.refusal_fallback_codex must be a boolean")
    if claude.output_mode not in {"json", "text"}:
        raise CodetteError("claude.output_mode must be 'json' or 'text'")
    if claude.initial_session_id and claude.resume_last_session:
        raise CodetteError("claude.initial_session_id and claude.resume_last_session cannot both be set")
    if (claude.initial_session_id or claude.resume_last_session) and not claude.sticky_session:
        raise CodetteError(
            "claude.sticky_session must be true when using claude.initial_session_id/resume_last_session"
        )
    if claude.sticky_session and claude.no_session_persistence:
        raise CodetteError("claude.sticky_session cannot be combined with claude.no_session_persistence")
    return claude


def load_config(path: Path) -> AppConfig:
    if not path.exists():
        raise CodetteError(f"Config not found: {path}")

    raw = tomllib.loads(path.read_text())

    config_dir = path.resolve().parent
    codex_raw = raw.get("codex", {})
    queuetie_raw = raw.get("queuetie", {})
    if not isinstance(queuetie_raw, dict):
        raise CodetteError("queuetie must be a TOML table")
    queuetie_enabled = queuetie_raw.get("enabled", False)
    queuetie_binary = queuetie_raw.get("binary", "queuetie")
    if not isinstance(queuetie_enabled, bool):
        raise CodetteError("queuetie.enabled must be a boolean")
    if not isinstance(queuetie_binary, str) or not queuetie_binary.strip():
        raise CodetteError("queuetie.binary must be a non-empty string")
    queuetie_switch = queuetie_raw.get("switch_to_blockers", True)
    if not isinstance(queuetie_switch, bool):
        raise CodetteError("queuetie.switch_to_blockers must be a boolean")
    queuetie_exclude = queuetie_raw.get("exclude_unavailable_models", True)
    if not isinstance(queuetie_exclude, bool):
        raise CodetteError("queuetie.exclude_unavailable_models must be a boolean")
    backend = str(raw.get("backend", "codex")).strip().lower()
    if backend not in BACKENDS:
        raise CodetteError(f"backend must be one of: {', '.join(BACKENDS)}")
    claude = _load_claude_config(raw.get("claude", {}))
    prompts_raw = raw.get("prompts", {})
    behavior_raw = raw.get("behavior", {})
    series_raw = raw.get("series", {})
    checkpoint_raw = raw.get("checkpoint", {})
    event_log_raw = raw.get("event_log", {})
    ui_raw = raw.get("ui", {})

    required_prompt_fields = [
        "derive_task_id",
        "initial",
        "is_done",
        "keep_going",
        "move_to_done",
        "commit",
    ]
    missing_prompts = [field for field in required_prompt_fields if field not in prompts_raw]
    if missing_prompts:
        raise CodetteError(f"Missing prompts in config: {', '.join(missing_prompts)}")

    codex = CodexConfig(
        binary=str(codex_raw.get("binary", "codex")),
        model=(str(codex_raw["model"]) if "model" in codex_raw and codex_raw["model"] else None),
        model_reasoning_effort=(
            str(codex_raw.get("model_reasoning_effort")).strip()
            if codex_raw.get("model_reasoning_effort")
            else None
        ),
        account_name=None,
        best_account=False,
        mock_responses_file=_resolve_optional_path(config_dir, codex_raw.get("mock_responses_file")),
        mock_log_file=_resolve_optional_path(config_dir, codex_raw.get("mock_log_file")),
        mock_strict=bool(codex_raw.get("mock_strict", True)),
        extra_args=[str(arg) for arg in codex_raw.get("extra_args", [])],
        skip_git_repo_check=bool(codex_raw.get("skip_git_repo_check", False)),
        ephemeral=bool(codex_raw.get("ephemeral", False)),
        dangerously_bypass_approvals_and_sandbox=bool(
            codex_raw.get("dangerously_bypass_approvals_and_sandbox", False)
        ),
        initial_session_id=(
            str(codex_raw.get("initial_session_id")).strip() if codex_raw.get("initial_session_id") else None
        ),
        resume_last_session=bool(codex_raw.get("resume_last_session", False)),
        sticky_session=bool(codex_raw.get("sticky_session", False)),
        output_mode=str(codex_raw.get("output_mode", "json")).strip().lower(),
        transport=str(codex_raw.get("transport", "exec")).strip().lower(),
        exclude_accounts=_account_names(codex_raw.get("exclude_accounts", []), "codex.exclude_accounts"),
    )
    if codex.output_mode not in {"json", "text"}:
        raise CodetteError("codex.output_mode must be 'json' or 'text'")
    if codex.transport not in CODEX_TRANSPORTS:
        raise CodetteError(f"codex.transport must be one of {', '.join(CODEX_TRANSPORTS)}")

    if codex.initial_session_id and codex.resume_last_session:
        raise CodetteError("codex.initial_session_id and codex.resume_last_session cannot both be set")
    if (codex.initial_session_id or codex.resume_last_session) and not codex.sticky_session:
        raise CodetteError(
            "codex.sticky_session must be true when using codex.initial_session_id/resume_last_session"
        )

    behavior = BehaviorConfig(
        max_keep_going=int(behavior_raw.get("max_keep_going", 20)),
        yes_values={str(v).strip().lower() for v in behavior_raw.get("yes_values", ["y", "yes"])},
        no_values={str(v).strip().lower() for v in behavior_raw.get("no_values", ["n", "no"])},
        none_values={
            str(v).strip().lower() for v in behavior_raw.get("none_values", ["", "none", "null", "no_task"])
        },
        stop_on_task_error=bool(behavior_raw.get("stop_on_task_error", True)),
        wip_commit_every_n_turns=int(behavior_raw.get("wip_commit_every_n_turns", 0)),
    )
    if behavior.wip_commit_every_n_turns < 0:
        raise CodetteError("behavior.wip_commit_every_n_turns must be >= 0")

    series = SeriesConfig(
        enabled=bool(series_raw.get("enabled", False)),
    )

    prompts = PromptConfig(
        derive_task_id=str(prompts_raw["derive_task_id"]),
        initial=str(prompts_raw["initial"]),
        is_done=str(prompts_raw["is_done"]),
        keep_going=str(prompts_raw["keep_going"]),
        move_to_done=str(prompts_raw["move_to_done"]),
        commit=str(prompts_raw["commit"]),
        wip_commit=str(
            prompts_raw.get(
                "wip_commit",
                (
                    "Task {task_id} is still in progress after {turn_count} work turns.\n"
                    "Create a WIP commit for progress under the current working directory only.\n"
                    "Use commit message: chore(todo): wip {task_id} (turn {turn_count})\n"
                    "If there is nothing to commit, reply with a short explanation."
                ),
            )
        ),
        series_boundary=str(prompts_raw.get("series_boundary", PromptConfig.series_boundary)),
        series_complete=str(prompts_raw.get("series_complete", PromptConfig.series_complete)),
        series_is_done=str(prompts_raw.get("series_is_done", PromptConfig.series_is_done)),
        series_keep_going=str(prompts_raw.get("series_keep_going", PromptConfig.series_keep_going)),
        requires_tests=str(prompts_raw.get("requires_tests", PromptConfig.requires_tests)),
        initial_no_tests=str(prompts_raw.get("initial_no_tests", PromptConfig.initial_no_tests)),
        switch_task=str(prompts_raw.get("switch_task", PromptConfig.switch_task)),
    )
    checkpoint = CheckpointConfig(
        enabled=bool(checkpoint_raw.get("enabled", True)),
        file=_resolve_optional_path(config_dir, checkpoint_raw.get("file")),
    )
    event_log = EventLogConfig(
        enabled=bool(event_log_raw.get("enabled", True)),
        file=_resolve_optional_path(config_dir, event_log_raw.get("file")),
    )
    ui = UiConfig(
        color=str(ui_raw.get("color", "auto")).strip().lower(),
        transcript_enabled=bool(ui_raw.get("transcript_enabled", True)),
        transcript_file=_resolve_optional_path(config_dir, ui_raw.get("transcript_file")),
        fold_tool_output=bool(ui_raw.get("fold_tool_output", True)),
        tool_output_head_lines=int(ui_raw.get("tool_output_head_lines", 40)),
        tool_output_tail_lines=int(ui_raw.get("tool_output_tail_lines", 20)),
        transcript_capture_mode=str(ui_raw.get("transcript_capture_mode", "messages")).strip().lower(),
    )
    if ui.color not in {"auto", "always", "never"}:
        raise CodetteError("ui.color must be one of: auto, always, never")
    if ui.tool_output_head_lines < 0:
        raise CodetteError("ui.tool_output_head_lines must be >= 0")
    if ui.tool_output_tail_lines < 0:
        raise CodetteError("ui.tool_output_tail_lines must be >= 0")
    if ui.transcript_capture_mode not in {"messages", "full"}:
        raise CodetteError("ui.transcript_capture_mode must be 'messages' or 'full'")

    return AppConfig(
        queuetie=QueuetieConfig(
            enabled=queuetie_enabled,
            binary=queuetie_binary,
            switch_to_blockers=queuetie_switch,
            exclude_unavailable_models=queuetie_exclude,
        ),
        backend=backend,
        claude=claude,
        codex=codex,
        behavior=behavior,
        series=series,
        prompts=prompts,
        checkpoint=checkpoint,
        event_log=event_log,
        ui=ui,
    )
