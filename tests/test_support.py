from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from codette.burn_down import (  # noqa: E402
    AppConfig,
    BehaviorConfig,
    CheckpointConfig,
    ClaudeConfig,
    CodexConfig,
    EventLogConfig,
    PromptConfig,
    SeriesConfig,
    UiConfig,
)


def make_config(**overrides):
    codex_defaults = dict(
        binary="codex",
        model=None,
        model_reasoning_effort=None,
        account_name=None,
        best_account=False,
        mock_responses_file=None,
        mock_log_file=None,
        mock_strict=True,
        extra_args=[],
        skip_git_repo_check=False,
        ephemeral=False,
        dangerously_bypass_approvals_and_sandbox=False,
        initial_session_id=None,
        resume_last_session=False,
        sticky_session=False,
        output_mode="json",
    )
    behavior_defaults = dict(
        max_keep_going=5,
        yes_values={"y", "yes"},
        no_values={"n", "no"},
        none_values={"", "none", "null", "no_task"},
        stop_on_task_error=True,
        wip_commit_every_n_turns=0,
    )
    series_defaults = dict(
        enabled=False,
    )
    prompt_defaults = dict(
        derive_task_id="derive",
        initial="initial {task_id}",
        initial_no_tests="initial_no_tests {task_id}",
        requires_tests="requires_tests {task_id}: {task_text}",
        is_done="is_done {task_id}",
        keep_going="keep_going {task_id}",
        move_to_done="move_to_done {task_id}",
        commit="commit {task_id}",
        wip_commit="wip {task_id} {turn_count}",
        series_boundary="series_boundary {task_id} {completed_tasks}",
        series_complete="series_complete {task_id} {completed_tasks}",
        series_is_done="series_is_done {task_id}",
        series_keep_going="series_keep_going {task_id} {turn_count}",
    )
    checkpoint_defaults = dict(
        enabled=True,
        file=None,
    )
    event_log_defaults = dict(
        enabled=True,
        file=None,
    )
    ui_defaults = dict(
        color="auto",
        transcript_enabled=False,
        transcript_file=None,
        fold_tool_output=False,
        tool_output_head_lines=40,
        tool_output_tail_lines=20,
        transcript_capture_mode="messages",
    )

    codex_over = overrides.get("codex", {})
    behavior_over = overrides.get("behavior", {})
    series_over = overrides.get("series", {})
    prompts_over = overrides.get("prompts", {})
    checkpoint_over = overrides.get("checkpoint", {})
    event_log_over = overrides.get("event_log", {})
    ui_over = overrides.get("ui", {})

    codex = CodexConfig(**(codex_defaults | codex_over))
    behavior = BehaviorConfig(**(behavior_defaults | behavior_over))
    series = SeriesConfig(**(series_defaults | series_over))
    prompts = PromptConfig(**(prompt_defaults | prompts_over))
    checkpoint = CheckpointConfig(**(checkpoint_defaults | checkpoint_over))
    event_log = EventLogConfig(**(event_log_defaults | event_log_over))
    ui = UiConfig(**(ui_defaults | ui_over))
    return AppConfig(
        backend=overrides.get("backend", "codex"),
        claude=ClaudeConfig(**overrides.get("claude", {})),
        codex=codex,
        behavior=behavior,
        series=series,
        prompts=prompts,
        checkpoint=checkpoint,
        event_log=event_log,
        ui=ui,
    )
