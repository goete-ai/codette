from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter

from .checkpoint import CheckpointStore, PersistedRunState
from .claude_runner import agent_command_mode
from .codex_runner import CodexRunner, ProviderExhaustedError, SessionState, _wait_for_capacity_retry
from .event_log import EventLogger
from .guardrails import enforce_commit_scope
from .common import CodetteError, StopAfterTurn, StopController
from .config import AppConfig
from .parsing import answer_text, answer_token, format_prompt
from .refusal_fallback import run_turn
from .model_availability import UnavailableRequest, exclude_arguments, selection_note, unavailable_requests
from .queuetie import filtered_plan, task_config, task_needs_request, task_status, workable_blocker
from .tracker import next_todo_task_id, parse_tracker_snapshot, reconcile_task_move
from .ui import err, out


_NO_TEST_HINT_PATTERNS = (
    re.compile(r"\bno\s+tests?\b", re.IGNORECASE),
    re.compile(r"\bwithout\s+tests?\b", re.IGNORECASE),
    re.compile(r"\bskip\s+tests?\b", re.IGNORECASE),
    re.compile(
        r"\b(?:do\s+not|don't|dont|should\s+not|shouldn't|shouldnt)\s+(?:add|write|run)?\s*tests?\b",
        re.IGNORECASE,
    ),
)


def _task_line_text(work_dir: Path, task_id: str) -> str | None:
    todo_path = work_dir / "TODO.md"
    done_path = work_dir / "DONE.md"
    if not todo_path.exists() or not done_path.exists():
        return None
    snapshot = parse_tracker_snapshot(todo_path, done_path)
    for occ in snapshot.todo:
        if occ.task_id == task_id:
            return occ.line_text
    return None


def _task_has_no_test_hint(task_line: str | None) -> bool:
    if not task_line:
        return False
    return any(pattern.search(task_line) for pattern in _NO_TEST_HINT_PATTERNS)


def _requires_tests_from_answer(cfg: AppConfig, task_id: str, answer: str) -> bool:
    token = answer_token(answer)
    if token in cfg.behavior.yes_values:
        return True
    if token in cfg.behavior.no_values:
        return False
    raise CodetteError(
        f"Unexpected requires_tests answer for task {task_id!r}: {answer!r}. "
        f"Expected one of {sorted(cfg.behavior.yes_values | cfg.behavior.no_values)}"
    )


def derive_task_id(
    cfg: AppConfig,
    work_dir: Path,
    state: SessionState,
    stop_controller: StopController,
    verbose: bool,
    runner: CodexRunner,
) -> str | None:
    prompt = format_prompt(cfg.prompts.derive_task_id)
    response = runner.run(cfg.agent, work_dir, prompt, state, stop_controller, verbose)

    token = answer_token(response)
    if token in cfg.behavior.none_values:
        return None

    return answer_text(response)


def process_task(
    cfg: AppConfig,
    work_dir: Path,
    task_id: str,
    state: SessionState,
    stop_controller: StopController,
    verbose: bool,
    runner: CodexRunner,
    tracker_backup: bool = False,
    commit_scope_guardrail: bool = True,
) -> None:
    cfg = task_config(cfg, work_dir, task_id)
    work_turn_count = 1
    task_line = _task_line_text(work_dir, task_id)
    initial_template = cfg.prompts.initial
    if _task_has_no_test_hint(task_line):
        requires_tests_answer = runner.run(
            cfg.agent,
            work_dir,
            format_prompt(cfg.prompts.requires_tests, task_id=task_id, task_text=task_line or ""),
            state,
            stop_controller,
            verbose,
        )
        requires_tests = _requires_tests_from_answer(cfg, task_id, requires_tests_answer)
        if not requires_tests:
            initial_template = cfg.prompts.initial_no_tests

    runner.run(
        cfg.agent,
        work_dir,
        format_prompt(initial_template, task_id=task_id),
        state,
        stop_controller,
        verbose,
    )

    for attempt in range(1, cfg.behavior.max_keep_going + 1):
        answer = runner.run(
            cfg.agent,
            work_dir,
            format_prompt(cfg.prompts.is_done, task_id=task_id),
            state,
            stop_controller,
            verbose,
        )
        token = answer_token(answer)

        if token in cfg.behavior.yes_values:
            break

        if token in cfg.behavior.no_values:
            if (
                cfg.behavior.wip_commit_every_n_turns > 0
                and work_turn_count % cfg.behavior.wip_commit_every_n_turns == 0
            ):
                runner.run(
                    cfg.agent,
                    work_dir,
                    format_prompt(cfg.prompts.wip_commit, task_id=task_id, turn_count=work_turn_count),
                    state,
                    stop_controller,
                    verbose,
                )
            runner.run(
                cfg.agent,
                work_dir,
                format_prompt(cfg.prompts.keep_going, task_id=task_id),
                state,
                stop_controller,
                verbose,
            )
            work_turn_count += 1
            continue

        raise CodetteError(
            f"Unexpected is_done answer for task {task_id!r} on attempt {attempt}: {answer!r}. "
            f"Expected one of {sorted(cfg.behavior.yes_values | cfg.behavior.no_values)}"
        )
    else:
        raise CodetteError(
            f"Task {task_id!r} did not reach a yes answer after {cfg.behavior.max_keep_going} keep-going attempts"
        )

    runner.run(
        cfg.agent,
        work_dir,
        format_prompt(cfg.prompts.move_to_done, task_id=task_id),
        state,
        stop_controller,
        verbose,
    )
    if tracker_backup:
        reconcile_task_move(work_dir / "TODO.md", work_dir / "DONE.md", task_id)
    if commit_scope_guardrail:
        enforce_commit_scope(work_dir)
    runner.run(
        cfg.agent,
        work_dir,
        format_prompt(cfg.prompts.commit, task_id=task_id),
        state,
        stop_controller,
        verbose,
    )


def ensure_baseline_files(work_dir: Path) -> None:
    todo = work_dir / "TODO.md"
    done = work_dir / "DONE.md"
    if not todo.exists():
        raise CodetteError(f"Missing required file: {todo}")
    if not done.exists():
        done.write_text("# Done\n\n")


@dataclass
class LoopState:
    current_task_id: str | None = None
    phase: str = "derive_task_id"
    work_turn_count: int = 1
    completed_tasks: int = 0
    total_turns: int = 0
    switch_task_id: str | None = None
    suspended_task_ids: list[str] = field(default_factory=list)


PHASE_DERIVE = "derive_task_id"
PHASE_REQUIRES_TESTS = "requires_tests"
PHASE_INITIAL = "initial"
PHASE_INITIAL_NO_TESTS = "initial_no_tests"
PHASE_IS_DONE = "is_done"
PHASE_WIP_COMMIT = "wip_commit"
PHASE_KEEP_GOING = "keep_going"
PHASE_SWITCH_TASK = "switch_task"
PHASE_MOVE_TO_DONE = "move_to_done"
PHASE_COMMIT = "commit"
PHASE_SERIES_BOUNDARY = "series_boundary"
PHASE_SERIES_COMPLETE = "series_complete"
PHASE_SERIES_IS_DONE = "series_is_done"
PHASE_SERIES_KEEP_GOING = "series_keep_going"
VALID_PHASES = {
    PHASE_DERIVE,
    PHASE_REQUIRES_TESTS,
    PHASE_INITIAL,
    PHASE_INITIAL_NO_TESTS,
    PHASE_IS_DONE,
    PHASE_WIP_COMMIT,
    PHASE_KEEP_GOING,
    PHASE_SWITCH_TASK,
    PHASE_MOVE_TO_DONE,
    PHASE_COMMIT,
    PHASE_SERIES_BOUNDARY,
    PHASE_SERIES_COMPLETE,
    PHASE_SERIES_IS_DONE,
    PHASE_SERIES_KEEP_GOING,
}
PHASES_WITHOUT_TASK_ID = {PHASE_DERIVE}


def _save_checkpoint(checkpoint_store: CheckpointStore | None, loop_state: LoopState, session_state: SessionState) -> None:
    if checkpoint_store is None or not checkpoint_store.enabled:
        return
    checkpoint_store.save(
        PersistedRunState(
            current_task_id=loop_state.current_task_id,
            phase=loop_state.phase,
            work_turn_count=loop_state.work_turn_count,
            completed_tasks=loop_state.completed_tasks,
            total_turns=loop_state.total_turns,
            session_id=session_state.session_id,
            consumed_initial_resume=session_state.consumed_initial_resume,
            mock_index=session_state.mock_index,
            backend=session_state.backend,
            account=session_state.account,
            switch_task_id=loop_state.switch_task_id,
            suspended_task_ids=list(loop_state.suspended_task_ids),
        )
    )


def _task_id_or_error(loop_state: LoopState) -> str:
    if not loop_state.current_task_id:
        raise CodetteError(f"Checkpoint phase '{loop_state.phase}' requires current_task_id, but none is set")
    return loop_state.current_task_id


def load_loop_state(persisted: PersistedRunState | None) -> LoopState:
    if persisted is None:
        return LoopState()
    return LoopState(
        current_task_id=persisted.current_task_id,
        phase=persisted.phase,
        work_turn_count=persisted.work_turn_count,
        completed_tasks=persisted.completed_tasks,
        total_turns=persisted.total_turns,
        switch_task_id=persisted.switch_task_id,
        suspended_task_ids=list(persisted.suspended_task_ids),
    )


def _start_task(loop_state: LoopState, task_id: str) -> None:
    loop_state.current_task_id = task_id
    loop_state.phase = PHASE_REQUIRES_TESTS
    loop_state.work_turn_count = 1


# Rechecks while every ready task needs a model no account can run: at the reset, and at least this often.
_MODEL_WAIT_MIN_SECONDS = 60.0
_MODEL_WAIT_MAX_SECONDS = 30 * 60.0


def _blocker_to_switch_to(cfg: AppConfig, work_dir: Path, task_id: str, loop_state: LoopState) -> str | None:
    """With queuetie, the blocker of an unfinished task to work on first; None keeps working on the task."""
    if not (cfg.queuetie.enabled and cfg.queuetie.switch_to_blockers):
        return None
    try:
        blockers = task_status(cfg, work_dir, task_id).blockers
        blocker = workable_blocker(cfg, work_dir, blockers) if blockers else None
    except CodetteError as exc:
        err(f"Could not check queuetie blockers of task {task_id}: {exc}", level="warning")
        return None
    if not blockers:
        return None
    if blocker is None:
        err(
            f"Task {task_id} is blocked by {', '.join(blockers)}, but none of them can be worked on now.",
            level="warning",
        )
        return None
    if blocker == task_id or blocker in loop_state.suspended_task_ids:
        raise CodetteError(
            f"Task {task_id} is blocked by {blocker}, which is already waiting on it; fix the cycle in queuetie"
        )
    return blocker


def _selection_needs_avoided_model(
    cfg: AppConfig, work_dir: Path, task_id: str | None, avoid: list[UnavailableRequest]
) -> bool:
    """Whether a reply cannot be used. no_task never can: other work was ready when the note was written."""
    if task_id is None:
        return True
    try:
        return task_needs_request(cfg, work_dir, task_id, {row.request for row in avoid})
    except CodetteError as exc:
        err(f"Could not check the model request of task {task_id}: {exc}", level="warning")
        return False


def _models_to_avoid(
    cfg: AppConfig, work_dir: Path, stop_controller: StopController
) -> list[UnavailableRequest] | None:
    """Before asking the agent to select: the model requests it must avoid.

    None means nothing else can run, and the wait for capacity has passed; check again. Any failure to find
    out leaves selection unconstrained, and the turn itself still waits for capacity.
    """
    if not (cfg.queuetie.enabled and cfg.queuetie.exclude_unavailable_models):
        return []
    try:
        unavailable = unavailable_requests(cfg, work_dir)
        if not unavailable:
            return []
        plan = filtered_plan(cfg, work_dir, exclude_arguments(unavailable))
    except CodetteError as exc:
        err(f"Could not check model availability before task selection: {exc}", level="warning")
        return []
    if plan.task_id is not None:
        return unavailable
    if not plan.excluded_units:
        return []
    resets = [row.resets_at for row in unavailable if row.resets_at is not None]
    delay = _MODEL_WAIT_MAX_SECONDS
    if resets:
        delay = max(_MODEL_WAIT_MIN_SECONDS, min(delay, min(resets) - time.time() + _MODEL_WAIT_MIN_SECONDS))
    models = ", ".join(dict.fromkeys(row.model for row in unavailable))
    err(f"All remaining ready work needs {models}; checking again in {delay / 60:.0f} minutes.", level="warning")
    _wait_for_capacity_retry(delay, stop_controller, between_tasks=True)
    return None


def _resume_suspended(cfg: AppConfig, work_dir: Path, loop_state: LoopState) -> bool:
    """At task selection, return to the latest task set aside for a blocker, or to its next ready blocker.

    False leaves selection to the agent: no task is waiting, or the latest one is blocked with nothing
    ready to work on (it stays waiting and is checked again at the next selection).
    """
    if not cfg.queuetie.enabled:
        return False
    while loop_state.suspended_task_ids:
        task_id = loop_state.suspended_task_ids[-1]
        try:
            status = task_status(cfg, work_dir, task_id)
            blocker = workable_blocker(cfg, work_dir, status.blockers) if status.blockers else None
        except CodetteError as exc:
            err(f"Could not check queuetie status of waiting task {task_id}: {exc}", level="warning")
            return False
        if status.complete:
            loop_state.suspended_task_ids.pop()
            continue
        if not status.blockers:
            loop_state.suspended_task_ids.pop()
            out(f"Returning to task: {task_id}")
            loop_state.current_task_id = task_id
            loop_state.phase = PHASE_KEEP_GOING
            loop_state.work_turn_count = 1
            return True
        if blocker is None or blocker in loop_state.suspended_task_ids:
            return False
        out(f"Task {task_id} is still blocked; working on {blocker} first.")
        _start_task(loop_state, blocker)
        return True
    return False


def _classify_response(cfg: AppConfig, prompt_type: str, response: str) -> str:
    token = answer_token(response)
    if prompt_type == "derive_task_id":
        if token in cfg.behavior.none_values:
            return "none"
        return "task_id"
    if prompt_type == "is_done":
        if token in cfg.behavior.yes_values:
            return "yes"
        if token in cfg.behavior.no_values:
            return "no"
        return "other"
    if prompt_type == "requires_tests":
        if token in cfg.behavior.yes_values:
            return "yes"
        if token in cfg.behavior.no_values:
            return "no"
        return "other"
    if prompt_type in {"series_boundary", "series_is_done"}:
        if token in cfg.behavior.yes_values:
            return "yes"
        if token in cfg.behavior.no_values:
            return "no"
        return "other"
    if not response.strip():
        return "empty"
    return "text"


def _active_config(cfg: AppConfig) -> AppConfig:
    """With --best-provider, the config for the provider currently in use."""
    return cfg.provider_selector.active_config(cfg) if cfg.provider_selector is not None else cfg


def _run_agent(
    cfg: AppConfig,
    work_dir: Path,
    prompt: str,
    state: SessionState,
    stop_controller: StopController,
    runner: CodexRunner,
    verbose: bool,
) -> str:
    selector = cfg.provider_selector
    if selector is None:
        return run_turn(cfg, cfg.agent, runner, work_dir, prompt, state, stop_controller, verbose)
    while True:
        try:
            response = run_turn(
                cfg,
                selector.active_config(cfg).agent,
                runner,
                work_dir,
                selector.prompt(prompt),
                state,
                stop_controller,
                verbose,
            )
        except ProviderExhaustedError as exc:
            selector.handle_exhausted(exc, cfg, state, stop_controller)
            continue
        selector.succeeded()
        return response


def _run_turn_logged(
    cfg: AppConfig,
    work_dir: Path,
    state: SessionState,
    stop_controller: StopController,
    runner: CodexRunner,
    *,
    prompt: str,
    prompt_type: str,
    task_id: str | None,
    phase: str,
    verbose: bool,
    loop_state: LoopState,
    event_logger: EventLogger | None,
) -> str:
    turn_index = loop_state.total_turns + 1
    if cfg.provider_selector is not None:
        cfg.provider_selector.prepare(cfg, state, stop_controller)
    command_mode = agent_command_mode(_active_config(cfg), state)
    start = perf_counter()
    try:
        response = _run_agent(cfg, work_dir, prompt, state, stop_controller, runner, verbose)
    except StopAfterTurn as exc:
        cfg = _active_config(cfg)
        elapsed_ms = int((perf_counter() - start) * 1000)
        if event_logger is not None:
            event_logger.write(
                turn_index=turn_index,
                phase=phase,
                prompt_type=prompt_type,
                task_id=task_id,
                codex_command_mode=command_mode,
                codex_output_mode=cfg.agent.output_mode,
                response_classification="none",
                elapsed_ms=elapsed_ms,
                exit_status="stopped",
                session_id=state.session_id,
                error=str(exc),
            )
        raise
    except CodetteError as exc:
        cfg = _active_config(cfg)
        elapsed_ms = int((perf_counter() - start) * 1000)
        if event_logger is not None:
            event_logger.write(
                turn_index=turn_index,
                phase=phase,
                prompt_type=prompt_type,
                task_id=task_id,
                codex_command_mode=command_mode,
                codex_output_mode=cfg.agent.output_mode,
                response_classification="none",
                elapsed_ms=elapsed_ms,
                exit_status="error",
                session_id=state.session_id,
                error=str(exc),
            )
        raise

    cfg = _active_config(cfg)
    elapsed_ms = int((perf_counter() - start) * 1000)
    if stop_controller.requested:
        if event_logger is not None:
            event_logger.write(
                turn_index=turn_index,
                phase=phase,
                prompt_type=prompt_type,
                task_id=task_id,
                codex_command_mode=command_mode,
                codex_output_mode=cfg.agent.output_mode,
                response_classification="none",
                elapsed_ms=elapsed_ms,
                exit_status="stopped",
                session_id=state.session_id,
                error="Stop requested by user",
            )
        raise StopAfterTurn("Stop requested by user")

    classification = _classify_response(cfg, prompt_type, response)
    if event_logger is not None:
        event_logger.write(
            turn_index=turn_index,
            phase=phase,
            prompt_type=prompt_type,
            task_id=task_id,
            codex_command_mode=command_mode,
            codex_output_mode=cfg.agent.output_mode,
            response_classification=classification,
            elapsed_ms=elapsed_ms,
            exit_status="ok",
            session_id=state.session_id,
            response_text=response,
        )
    loop_state.total_turns += 1
    return response


def run_loop(
    cfg: AppConfig,
    work_dir: Path,
    state: SessionState,
    stop_controller: StopController,
    runner: CodexRunner,
    *,
    max_tasks: int,
    verbose: bool,
    loop_state: LoopState | None = None,
    checkpoint_store: CheckpointStore | None = None,
    tracker_backup: bool = False,
    event_logger: EventLogger | None = None,
    commit_scope_guardrail: bool = True,
) -> int:
    default_cfg = cfg
    configured_task_id: str | None = None
    rejected_selection: str | None = None
    current = loop_state or LoopState()
    if current.phase not in VALID_PHASES:
        raise CodetteError(f"Invalid checkpoint phase: {current.phase!r}")
    if current.phase not in PHASES_WITHOUT_TASK_ID and not current.current_task_id:
        raise CodetteError(f"Invalid checkpoint: phase {current.phase!r} requires current_task_id")
    if current.phase == PHASE_SWITCH_TASK and not current.switch_task_id:
        raise CodetteError(f"Invalid checkpoint: phase {current.phase!r} requires switch_task_id")
    if commit_scope_guardrail:
        try:
            enforce_commit_scope(work_dir)
        except CodetteError as exc:
            err(f"Run failed: {exc}")
            return 1

    while True:
        if current.phase == PHASE_DERIVE and max_tasks and current.completed_tasks >= max_tasks:
            out(f"Reached --max-tasks={max_tasks}; stopping.", level="muted")
            break

        try:
            if stop_controller.requested:
                raise StopAfterTurn("Stop requested by user")

            _save_checkpoint(checkpoint_store, current, state)

            # After a commit, also before a series follow-up, which the next run picks up from the checkpoint.
            if stop_controller.task_end_requested and current.phase in {PHASE_DERIVE, PHASE_SERIES_BOUNDARY}:
                out("Stopping at the end of the task.", level="warning")
                return 130

            if current.phase == PHASE_DERIVE:
                cfg = default_cfg
                configured_task_id = None
                if _resume_suspended(cfg, work_dir, current):
                    _save_checkpoint(checkpoint_store, current, state)
                    continue
                avoid = _models_to_avoid(cfg, work_dir, stop_controller)
                if avoid is None:
                    continue
                note = selection_note(avoid, rejected_selection) if avoid else ""
                derive_response = _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.derive_task_id) + note,
                    prompt_type=PHASE_DERIVE,
                    task_id=None,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                token = answer_token(derive_response)
                if token in cfg.behavior.none_values:
                    task_id = None
                else:
                    task_id = answer_text(derive_response)

                should_validate_initial_no_task = task_id is None and current.completed_tasks == 0
                local_task_id: str | None = None
                local_task_error: CodetteError | None = None
                if tracker_backup or should_validate_initial_no_task:
                    try:
                        local_task_id = next_todo_task_id(work_dir / "TODO.md", work_dir / "DONE.md")
                    except CodetteError as exc:
                        local_task_error = exc

                if tracker_backup:
                    if local_task_error is not None:
                        raise local_task_error
                    if task_id != local_task_id:
                        task_id = local_task_id
                elif should_validate_initial_no_task and local_task_id is not None:
                    err(
                        (
                            f"Codex reported no_task but local TODO still has {local_task_id}; "
                            "continuing with local task ID."
                        ),
                        level="warning",
                    )
                    task_id = local_task_id
                elif should_validate_initial_no_task and local_task_error is not None and verbose:
                    err(
                        f"Could not verify local TODO state after no_task response: {local_task_error}",
                        level="warning",
                    )

                if task_id is not None and (not task_id or any(char.isspace() for char in task_id)):
                    # Typically the agent explaining why it could not select a task; never start it as one.
                    raise CodetteError(f"Task selection did not return a task ID: {task_id[:1000]!r}")
                if avoid and _selection_needs_avoided_model(cfg, work_dir, task_id, avoid):
                    answer = task_id or "no_task"
                    if rejected_selection is None:
                        err(f"Task selection chose {answer}, which cannot run now; asking again.", level="warning")
                        rejected_selection = answer
                        continue
                    if task_id is None:
                        raise CodetteError("Task selection reported no_task while work it was told to avoid remains")
                    err(f"Task selection chose {answer} again; it will wait for capacity.", level="warning")
                rejected_selection = None
                if task_id is None:
                    out("No remaining TODO tasks reported by Codex; stopping.", level="muted")
                    break
                if stop_controller.task_end_requested:
                    # Asked to stop during selection: leave the next run to select again rather than start this.
                    continue

                blocker = _blocker_to_switch_to(cfg, work_dir, task_id, current)
                if blocker is not None:
                    out(f"Task {task_id} is blocked by {blocker}; working on {blocker} first.", level="warning")
                    task_id = blocker
                _start_task(current, task_id)
                out(f"Processing task: {task_id}")
                _save_checkpoint(checkpoint_store, current, state)
                continue

            task_id = _task_id_or_error(current)
            if configured_task_id != task_id:
                cfg = task_config(default_cfg, work_dir, task_id)
                configured_task_id = task_id

            if current.phase == PHASE_SERIES_BOUNDARY:
                if not cfg.series.enabled:
                    current.current_task_id = None
                    current.phase = PHASE_DERIVE
                    current.work_turn_count = 1
                    _save_checkpoint(checkpoint_store, current, state)
                    continue
                answer = _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(
                        cfg.prompts.series_boundary,
                        task_id=task_id,
                        completed_tasks=current.completed_tasks,
                    ),
                    prompt_type=PHASE_SERIES_BOUNDARY,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                token = answer_token(answer)
                if token in cfg.behavior.yes_values:
                    out(f"Completed TODO series ending with: {task_id}", level="success")
                    current.phase = PHASE_SERIES_COMPLETE
                elif token in cfg.behavior.no_values:
                    current.current_task_id = None
                    current.phase = PHASE_DERIVE
                    current.work_turn_count = 1
                else:
                    raise CodetteError(
                        f"Unexpected series_boundary answer for task {task_id!r}: {answer!r}. "
                        f"Expected one of {sorted(cfg.behavior.yes_values | cfg.behavior.no_values)}"
                    )
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_SERIES_COMPLETE:
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(
                        cfg.prompts.series_complete,
                        task_id=task_id,
                        completed_tasks=current.completed_tasks,
                    ),
                    prompt_type=PHASE_SERIES_COMPLETE,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                current.phase = PHASE_SERIES_IS_DONE
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_SERIES_IS_DONE:
                if current.work_turn_count > cfg.behavior.max_keep_going:
                    raise CodetteError(
                        f"Series ending with task {task_id!r} did not reach a yes answer after "
                        f"{cfg.behavior.max_keep_going} keep-going attempts"
                    )
                answer = _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.series_is_done, task_id=task_id),
                    prompt_type=PHASE_SERIES_IS_DONE,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                token = answer_token(answer)
                if token in cfg.behavior.yes_values:
                    current.current_task_id = None
                    current.phase = PHASE_DERIVE
                    current.work_turn_count = 1
                elif token in cfg.behavior.no_values:
                    current.phase = PHASE_SERIES_KEEP_GOING
                else:
                    raise CodetteError(
                        f"Unexpected series_is_done answer for task {task_id!r}: {answer!r}. "
                        f"Expected one of {sorted(cfg.behavior.yes_values | cfg.behavior.no_values)}"
                    )
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_SERIES_KEEP_GOING:
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(
                        cfg.prompts.series_keep_going,
                        task_id=task_id,
                        turn_count=current.work_turn_count,
                    ),
                    prompt_type=PHASE_SERIES_KEEP_GOING,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                current.work_turn_count += 1
                current.phase = PHASE_SERIES_IS_DONE
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_REQUIRES_TESTS:
                task_line = _task_line_text(work_dir, task_id)
                if not _task_has_no_test_hint(task_line):
                    current.phase = PHASE_INITIAL
                    _save_checkpoint(checkpoint_store, current, state)
                    continue

                requires_tests_answer = _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.requires_tests, task_id=task_id, task_text=task_line or ""),
                    prompt_type=PHASE_REQUIRES_TESTS,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                requires_tests = _requires_tests_from_answer(cfg, task_id, requires_tests_answer)
                current.phase = PHASE_INITIAL if requires_tests else PHASE_INITIAL_NO_TESTS
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_INITIAL:
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.initial, task_id=task_id),
                    prompt_type=PHASE_INITIAL,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                current.phase = PHASE_IS_DONE
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_INITIAL_NO_TESTS:
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.initial_no_tests, task_id=task_id),
                    prompt_type=PHASE_INITIAL_NO_TESTS,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                current.phase = PHASE_IS_DONE
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_IS_DONE:
                if current.work_turn_count > cfg.behavior.max_keep_going:
                    raise CodetteError(
                        f"Task {task_id!r} did not reach a yes answer after {cfg.behavior.max_keep_going} "
                        "keep-going attempts"
                    )
                answer = _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.is_done, task_id=task_id),
                    prompt_type=PHASE_IS_DONE,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                token = answer_token(answer)
                # Any answer but yes, such as an agent's own "blocked", first checks queuetie for a blocker to work on.
                blocker = None if token in cfg.behavior.yes_values else _blocker_to_switch_to(cfg, work_dir, task_id, current)
                if token in cfg.behavior.yes_values:
                    current.phase = PHASE_MOVE_TO_DONE
                elif blocker is not None:
                    current.switch_task_id = blocker
                    current.phase = PHASE_SWITCH_TASK
                elif token in cfg.behavior.no_values:
                    if (
                        cfg.behavior.wip_commit_every_n_turns > 0
                        and current.work_turn_count % cfg.behavior.wip_commit_every_n_turns == 0
                    ):
                        current.phase = PHASE_WIP_COMMIT
                    else:
                        current.phase = PHASE_KEEP_GOING
                else:
                    raise CodetteError(
                        f"Unexpected is_done answer for task {task_id!r} on attempt {current.work_turn_count}: "
                        f"{answer!r}. Expected one of {sorted(cfg.behavior.yes_values | cfg.behavior.no_values)}"
                    )
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_WIP_COMMIT:
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.wip_commit, task_id=task_id, turn_count=current.work_turn_count),
                    prompt_type=PHASE_WIP_COMMIT,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                current.phase = PHASE_KEEP_GOING
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_SWITCH_TASK:
                blocker = current.switch_task_id
                assert blocker is not None
                out(f"Task {task_id} is blocked by {blocker}; working on {blocker} first.", level="warning")
                if cfg.prompts.switch_task.strip():
                    _run_turn_logged(
                        cfg,
                        work_dir,
                        state,
                        stop_controller,
                        runner,
                        prompt=format_prompt(cfg.prompts.switch_task, task_id=task_id, blocker_id=blocker),
                        prompt_type=PHASE_SWITCH_TASK,
                        task_id=task_id,
                        phase=current.phase,
                        verbose=verbose,
                        loop_state=current,
                        event_logger=event_logger,
                    )
                current.suspended_task_ids.append(task_id)
                current.switch_task_id = None
                _start_task(current, blocker)
                out(f"Processing task: {blocker}")
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_KEEP_GOING:
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.keep_going, task_id=task_id),
                    prompt_type=PHASE_KEEP_GOING,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                current.work_turn_count += 1
                current.phase = PHASE_IS_DONE
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_MOVE_TO_DONE:
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.move_to_done, task_id=task_id),
                    prompt_type=PHASE_MOVE_TO_DONE,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                if tracker_backup:
                    changed = reconcile_task_move(work_dir / "TODO.md", work_dir / "DONE.md", task_id)
                    if verbose and changed:
                        err(
                            f"Tracker backup moved task {task_id} from TODO.md to DONE.md",
                            level="muted",
                        )
                current.phase = PHASE_COMMIT
                _save_checkpoint(checkpoint_store, current, state)
                continue

            if current.phase == PHASE_COMMIT:
                if commit_scope_guardrail:
                    enforce_commit_scope(work_dir)
                _run_turn_logged(
                    cfg,
                    work_dir,
                    state,
                    stop_controller,
                    runner,
                    prompt=format_prompt(cfg.prompts.commit, task_id=task_id),
                    prompt_type=PHASE_COMMIT,
                    task_id=task_id,
                    phase=current.phase,
                    verbose=verbose,
                    loop_state=current,
                    event_logger=event_logger,
                )
                current.completed_tasks += 1
                out(f"Completed task: {task_id}", level="success")
                if cfg.series.enabled:
                    current.phase = PHASE_SERIES_BOUNDARY
                else:
                    current.current_task_id = None
                    current.phase = PHASE_DERIVE
                current.work_turn_count = 1
                _save_checkpoint(checkpoint_store, current, state)
                continue

            raise CodetteError(f"Unhandled phase: {current.phase!r}")
        except StopAfterTurn:
            _save_checkpoint(checkpoint_store, current, state)
            out("Stopping after current turn.", level="warning")
            return 130
        except CodetteError as exc:
            if current.current_task_id is None:
                err(f"Run failed: {exc}")
                return 1
            err(f"Task failed: {current.current_task_id}: {exc}")
            if cfg.behavior.stop_on_task_error:
                return 1
            err("Continuing to next task because stop_on_task_error=false", level="warning")
            current.current_task_id = None
            current.switch_task_id = None
            current.phase = PHASE_DERIVE
            current.work_turn_count = 1
            _save_checkpoint(checkpoint_store, current, state)

    # Keep the session, account and waiting tasks for the next run, which starts its counts from task selection.
    _save_checkpoint(checkpoint_store, LoopState(suspended_task_ids=current.suspended_task_ids), state)
    out(f"Codette run finished. Tasks completed: {current.completed_tasks}", level="success")
    return 0
