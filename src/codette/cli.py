from __future__ import annotations

import argparse
from pathlib import Path

from .common import CodetteError
from .config import BACKENDS, AppConfig


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Codette TODO.md items with codex exec or claude -p prompts configured in TOML.")
    parser.add_argument(
        "--config",
        default="codette.toml",
        help="Path to TOML config file (default: %(default)s)",
    )
    parser.add_argument(
        "--work-dir",
        default=".",
        help="Monorepo subdirectory where Codex should operate (default: current directory)",
    )
    parser.add_argument(
        "--max-tasks",
        type=int,
        default=0,
        help="Optional hard cap on tasks to process in this run (0 = unlimited)",
    )
    parser.add_argument(
        "--backend",
        choices=list(BACKENDS),
        default=None,
        help="Agent backend to drive: codex exec or claude -p (overrides top-level backend)",
    )
    parser.add_argument(
        "--session-id",
        default=None,
        help="Override the active backend's initial_session_id from config for this run",
    )
    account_group = parser.add_mutually_exclusive_group()
    account_group.add_argument(
        "--account-name",
        default=None,
        help="Use a named account managed by the active backend's account helper",
    )
    account_group.add_argument(
        "--best-account",
        action="store_true",
        help=(
            "Select the managed account with the most usable capacity, keep it until usage exhaustion, "
            "then rotate to the next best account"
        ),
    )
    account_group.add_argument(
        "--best-provider",
        action="store_true",
        help=(
            "Run whichever of Codex and Claude has the most plan capacity left, rotating accounts within it "
            "and switching providers when its accounts run out"
        ),
    )
    parser.add_argument(
        "--exclude-account",
        action="append",
        default=[],
        metavar="[PROVIDER:]NAME",
        help=(
            "Never select this managed account with --best-account or --best-provider (repeatable). "
            "Prefix codex: or claude: to name the provider; without one it is the --backend provider"
        ),
    )
    parser.add_argument(
        "--reasoning-effort",
        default=None,
        help=(
            "Override codex.model_reasoning_effort or claude.effort from config for this run "
            "(e.g. low, medium, high, xhigh)"
        ),
    )
    speed_group = parser.add_mutually_exclusive_group()
    speed_group.add_argument(
        "--fast",
        action="store_true",
        help="Use the Codex Fast service tier for every turn (increased usage)",
    )
    speed_group.add_argument(
        "--very-fast",
        action="store_true",
        help="Use the Codex Ultrafast service tier for every turn (requires eligible access and model)",
    )
    parser.add_argument(
        "--codex-transport",
        choices=["exec", "server"],
        default=None,
        help=(
            "Override codex.transport: run Codex turns with `codex exec` or through the account's "
            "app-server daemon, which the Codex TUI shares"
        ),
    )
    parser.add_argument(
        "--mock-responses-file",
        default=None,
        help="Use local mock responses instead of invoking codex (overrides codex.mock_responses_file)",
    )
    parser.add_argument(
        "--mock-log-file",
        default=None,
        help="Write mock prompt/response events as JSONL (overrides codex.mock_log_file)",
    )
    parser.add_argument(
        "--checkpoint-file",
        default=None,
        help="Persist run checkpoint to this file (overrides [checkpoint].file)",
    )
    parser.add_argument(
        "--no-checkpoint",
        action="store_true",
        help="Disable checkpoint persistence for this run",
    )
    parser.add_argument(
        "--tracker-backup",
        action="store_true",
        help="Enable local TODO/DONE parser backup checks and reconciliation",
    )
    parser.add_argument(
        "--event-log-file",
        default=None,
        help="Write structured per-turn events to this JSONL file (overrides [event_log].file)",
    )
    parser.add_argument(
        "--no-event-log",
        action="store_true",
        help="Disable structured per-turn event logging for this run",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print codex prompts and command lines for debugging",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run preflight/audit checks without invoking codex or modifying files",
    )
    parser.add_argument(
        "--ui-color",
        choices=["auto", "always", "never"],
        default=None,
        help="UI color mode override",
    )
    parser.add_argument(
        "--ui-transcript-file",
        default=None,
        help="Write human-readable UI transcript to this file",
    )
    parser.add_argument(
        "--no-ui-transcript",
        action="store_true",
        help="Disable UI transcript file output for this run",
    )
    parser.add_argument(
        "--ui-expand-tool-output",
        action="store_true",
        help="Disable tool-output folding and print full output",
    )
    parser.add_argument(
        "--ui-tool-output-head-lines",
        type=int,
        default=None,
        help="Number of leading lines to keep when folding tool output",
    )
    parser.add_argument(
        "--ui-tool-output-tail-lines",
        type=int,
        default=None,
        help="Number of trailing lines to keep when folding tool output",
    )
    return parser.parse_args(argv)


def apply_cli_overrides(cfg: AppConfig, args: argparse.Namespace) -> None:
    if args.backend:
        cfg.backend = args.backend
    if cfg.backend == "claude" and not args.best_provider:
        codex_only = [
            flag
            for flag, used in (
                ("--fast", args.fast),
                ("--very-fast", args.very_fast),
            )
            if used
        ]
        if codex_only:
            raise CodetteError(f"{', '.join(codex_only)} only apply to the codex backend")
    if args.session_id:
        cfg.agent.initial_session_id = args.session_id
        cfg.agent.resume_last_session = False
        cfg.agent.sticky_session = True
        cfg.claude.no_session_persistence = False
    if args.account_name is not None:
        cfg.agent.account_name = args.account_name.strip()
        cfg.agent.best_account = False
    if args.best_account:
        cfg.agent.account_name = None
        cfg.agent.best_account = True
    if args.best_provider:
        cfg.best_provider = True
        for agent in (cfg.codex, cfg.claude):
            agent.account_name = None
            agent.best_account = True
            agent.best_provider = True
    for value in args.exclude_account:
        provider, separator, name = value.strip().rpartition(":")
        if not separator:
            if args.best_provider:
                raise CodetteError(
                    f"--exclude-account {value}: name the provider (codex:NAME or claude:NAME) with --best-provider"
                )
            provider = cfg.backend
        if provider not in BACKENDS or not name.strip():
            raise CodetteError(f"--exclude-account {value}: expected NAME, codex:NAME or claude:NAME")
        agent = cfg.claude if provider == "claude" else cfg.codex
        if name.strip() not in agent.exclude_accounts:
            agent.exclude_accounts.append(name.strip())
    for agent in (cfg.codex, cfg.claude):
        if agent.account_name is not None and agent.account_name in agent.exclude_accounts:
            raise CodetteError(f"Account {agent.account_name} is both named with --account-name and excluded")
    if args.reasoning_effort:
        if cfg.backend == "claude":
            cfg.claude.effort = args.reasoning_effort.strip()
        else:
            cfg.codex.model_reasoning_effort = args.reasoning_effort.strip()
    if args.fast:
        cfg.codex.extra_args.extend(["-c", 'service_tier="fast"'])
    if args.very_fast:
        cfg.codex.extra_args.extend(["-c", 'service_tier="ultrafast"'])
    if args.codex_transport:
        cfg.codex.transport = args.codex_transport
    if args.mock_responses_file:
        cfg.codex.mock_responses_file = Path(args.mock_responses_file).resolve()
    if args.mock_log_file:
        cfg.codex.mock_log_file = Path(args.mock_log_file).resolve()
    if args.checkpoint_file:
        cfg.checkpoint.enabled = True
        cfg.checkpoint.file = Path(args.checkpoint_file).resolve()
    if args.no_checkpoint:
        cfg.checkpoint.enabled = False
    if args.event_log_file:
        cfg.event_log.enabled = True
        cfg.event_log.file = Path(args.event_log_file).resolve()
    if args.no_event_log:
        cfg.event_log.enabled = False
    if args.ui_color:
        cfg.ui.color = args.ui_color
    if args.ui_transcript_file:
        cfg.ui.transcript_enabled = True
        cfg.ui.transcript_file = Path(args.ui_transcript_file).resolve()
    if args.no_ui_transcript:
        cfg.ui.transcript_enabled = False
        cfg.ui.transcript_file = None
    if args.ui_expand_tool_output:
        cfg.ui.fold_tool_output = False
    if args.ui_tool_output_head_lines is not None:
        cfg.ui.tool_output_head_lines = max(args.ui_tool_output_head_lines, 0)
    if args.ui_tool_output_tail_lines is not None:
        cfg.ui.tool_output_tail_lines = max(args.ui_tool_output_tail_lines, 0)
