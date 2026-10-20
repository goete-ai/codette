#!/usr/bin/env python3
"""Codette TODO.md items with codex exec prompts configured in TOML.

This module remains the historical compatibility facade.
"""

from __future__ import annotations

import signal
from pathlib import Path

from .checkpoint import CheckpointStore
from .claude_runner import SubprocessClaudeRunner, make_runner, report_session
from .cli import apply_cli_overrides, parse_args
from .codex_runner import (
    SessionState,
    build_codex_command,
    load_mock_responses,
    make_codex_runner,
    run_codex,
    run_codex_mock,
)
from .event_log import EventLogger
from .guardrails import audit_commit_scope
from .common import CodetteError, StopAfterTurn, StopController
from .config import (
    BACKENDS,
    AgentConfig,
    AppConfig,
    BehaviorConfig,
    CheckpointConfig,
    ClaudeConfig,
    CodexConfig,
    EventLogConfig,
    PromptConfig,
    SeriesConfig,
    UiConfig,
    load_config,
)
from .provider_selection import ProviderSelector
from .parsing import (
    format_prompt,
    normalize_single_token,
    parse_codex_json_output,
    parse_final_message_from_json_output,
    parse_final_message_from_text_output,
    parse_session_id_from_text_output,
)
from .task_engine import (
    derive_task_id as _derive_task_id,
    ensure_baseline_files,
    load_loop_state,
    process_task as _process_task,
    run_loop,
)
from .tracker import parse_tracker_snapshot
from .ui import configure_ui, err, out, resolve_ui_config

__all__ = [
    "AppConfig",
    "BehaviorConfig",
    "BurnDownError",
    "CodetteError",
    "CheckpointConfig",
    "ClaudeConfig",
    "CodexConfig",
    "EventLogConfig",
    "PromptConfig",
    "SeriesConfig",
    "UiConfig",
    "SessionState",
    "StopAfterTurn",
    "StopController",
    "apply_cli_overrides",
    "audit_commit_scope",
    "build_codex_command",
    "derive_task_id",
    "format_prompt",
    "load_config",
    "load_mock_responses",
    "main",
    "make_codex_runner",
    "make_runner",
    "normalize_single_token",
    "parse_args",
    "parse_codex_json_output",
    "parse_final_message_from_json_output",
    "parse_final_message_from_text_output",
    "parse_session_id_from_text_output",
    "process_task",
    "run_codex",
    "run_codex_mock",
    "run_loop",
]

# Backward-compatible alias for older imports.
BurnDownError = CodetteError


class _LegacyFunctionRunner:
    def run(
        self,
        codex: AgentConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        if isinstance(codex, ClaudeConfig):
            return SubprocessClaudeRunner().run(codex, work_dir, prompt, state, stop_controller, verbose)
        return run_codex(codex, work_dir, prompt, state, stop_controller, verbose)


def derive_task_id(
    cfg: AppConfig, work_dir: Path, state: SessionState, stop_controller: StopController, verbose: bool
) -> str | None:
    return _derive_task_id(cfg, work_dir, state, stop_controller, verbose, _LegacyFunctionRunner())


def process_task(
    cfg: AppConfig, work_dir: Path, task_id: str, state: SessionState, stop_controller: StopController, verbose: bool
) -> None:
    _process_task(cfg, work_dir, task_id, state, stop_controller, verbose, _LegacyFunctionRunner())


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = load_config(Path(args.config))
    apply_cli_overrides(cfg, args)

    work_dir = Path(args.work_dir).resolve()
    active_ui = resolve_ui_config(cfg.ui, work_dir)
    configure_ui(active_ui)
    if active_ui.transcript_enabled and active_ui.transcript_file is not None:
        out(f"UI transcript: {active_ui.transcript_file}", level="muted")
    ensure_baseline_files(work_dir)

    if args.dry_run:
        return _run_dry_run_audit(work_dir, max_tasks=args.max_tasks)

    checkpoint_path: Path | None = None
    if cfg.checkpoint.enabled:
        checkpoint_path = cfg.checkpoint.file or (work_dir / ".codette_checkpoint.json")
    checkpoint_store = CheckpointStore(checkpoint_path)

    event_log_path: Path | None = None
    if cfg.event_log.enabled:
        event_log_path = cfg.event_log.file or (work_dir / ".codette_events.jsonl")
    event_logger = EventLogger(event_log_path)

    stop_controller = StopController()
    signal.signal(signal.SIGINT, stop_controller.handle_sigint)
    state = SessionState(backend=cfg.backend)
    if cfg.best_provider and cfg.codex.mock_responses_file is None:
        cfg.provider_selector = ProviderSelector()
    persisted = checkpoint_store.load()
    if persisted is not None:
        if cfg.provider_selector is not None and persisted.backend in BACKENDS:
            # The selector keeps this provider while the checkpoint's account has capacity.
            state.backend = persisted.backend
        if persisted.backend == state.backend:
            state.session_id = persisted.session_id
            state.consumed_initial_resume = persisted.consumed_initial_resume
            state.account = persisted.account
        elif persisted.session_id:
            err(
                f"Checkpoint session {persisted.session_id} belongs to the {persisted.backend} backend; "
                f"starting a fresh {cfg.backend} session.",
                level="warning",
            )
        state.mock_index = persisted.mock_index

    loop_state = load_loop_state(persisted)

    if args.verbose and persisted is not None:
        err(
            (
                f"Loaded checkpoint: phase={loop_state.phase} "
                f"task={loop_state.current_task_id or '-'} "
                f"work_turn_count={loop_state.work_turn_count} "
                f"completed_tasks={loop_state.completed_tasks} "
                f"total_turns={loop_state.total_turns}"
            ),
            level="muted",
        )
    if args.verbose and event_logger.enabled and event_logger.path is not None:
        err(f"Event log file: {event_logger.path}", level="muted")

    runner = make_runner(cfg)

    try:
        return run_loop(
            cfg,
            work_dir,
            state,
            stop_controller,
            runner,
            max_tasks=args.max_tasks,
            verbose=args.verbose,
            loop_state=loop_state,
            checkpoint_store=checkpoint_store,
            tracker_backup=args.tracker_backup,
            event_logger=event_logger,
            commit_scope_guardrail=True,
        )
    except KeyboardInterrupt:
        err("Interrupted immediately.")
        return 130
    finally:
        report_session(cfg, state, work_dir)

def _run_dry_run_audit(work_dir: Path, *, max_tasks: int) -> int:
    out("Dry-run mode: no codex turns will be executed and no files will be modified.", level="muted")

    snapshot = parse_tracker_snapshot(work_dir / "TODO.md", work_dir / "DONE.md")
    todo_ids = [occ.task_id for occ in snapshot.todo]
    if max_tasks > 0:
        todo_ids = todo_ids[:max_tasks]

    if todo_ids:
        out(f"Dry-run planned tasks ({len(todo_ids)}): {', '.join(todo_ids)}")
    else:
        out("Dry-run planned tasks: none", level="muted")

    audit = audit_commit_scope(work_dir)
    if not audit.in_git_repo:
        out("Commit-scope preflight: --work-dir is not inside a git repository.", level="warning")
        return 0

    out(
        "Commit-scope preflight: "
        f"staged_files={len(audit.staged_paths)} out_of_scope={len(audit.out_of_scope_paths)}"
    )
    if audit.out_of_scope_paths:
        out("Out-of-scope staged files:", level="warning")
        for path in sorted(audit.out_of_scope_paths):
            out(f"- {path}", level="warning")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
