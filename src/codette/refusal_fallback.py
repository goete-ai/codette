"""Handle a Claude turn refused by a model's safeguards, per ClaudeConfig.refusal_fallback."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from .model_families import same_model
from .claude_runner import ModelRefusalError
from .codex_runner import CodexRunner, ProviderExhaustedError, SessionState
from .common import CodetteError, StopController
from .config import AgentConfig, AppConfig, ClaudeConfig
from .provider_selection import HANDOFF_NOTE
from .ui import err

RETRY_NOTE = (
    "Note: your previous response to this request stopped before it finished, and its unfinished part was "
    "withheld. Check the working tree, then continue the request.\n\n"
)


def run_turn(
    cfg: AppConfig,
    agent: AgentConfig,
    runner: CodexRunner,
    work_dir: Path,
    prompt: str,
    state: SessionState,
    stop_controller: StopController,
    verbose: bool,
) -> str:
    """Run one turn on ``agent``; if Claude refuses it, fall back as configured for this turn only."""
    state.agent_config = agent
    turn_prompt = HANDOFF_NOTE + prompt if state.handoff_pending else prompt
    try:
        response = runner.run(agent, work_dir, turn_prompt, state, stop_controller, verbose)
    except ModelRefusalError as exc:
        if not isinstance(agent, ClaudeConfig) or not agent.refusal_fallback:
            raise
        return _fall_back(cfg, agent, runner, work_dir, prompt, state, stop_controller, verbose, exc)
    state.handoff_pending = False
    return response


def _fall_back(
    cfg: AppConfig,
    claude: ClaudeConfig,
    runner: CodexRunner,
    work_dir: Path,
    prompt: str,
    state: SessionState,
    stop_controller: StopController,
    verbose: bool,
    refusal: ModelRefusalError,
) -> str:
    err(f"{refusal}.", level="warning")
    if claude.refusal_fallback_codex:
        response = _run_on_codex(cfg, runner, work_dir, prompt, state, stop_controller, verbose)
        if response is not None:
            # The Claude session did not see this turn.
            state.handoff_pending = True
            return response
    if claude.model is None and state.claude_model_pin is None and refusal.model:
        # Return to the refused model next turn rather than staying on a fallback.
        state.claude_model_pin = refusal.model
    for model in _models_after(claude.refusal_fallback, refusal.model):
        err(f"Retrying this turn on {model}.", level="warning")
        try:
            response = runner.run(
                replace(claude, model=model), work_dir, RETRY_NOTE + prompt, state, stop_controller, verbose
            )
        except ModelRefusalError as exc:
            err(f"{exc}.", level="warning")
            refusal = exc
            continue
        state.handoff_pending = False
        return response
    raise CodetteError(f"No fallback could complete this turn after the refusal; last: {refusal}")


def _run_on_codex(
    cfg: AppConfig,
    runner: CodexRunner,
    work_dir: Path,
    prompt: str,
    state: SessionState,
    stop_controller: StopController,
    verbose: bool,
) -> str | None:
    """Run the turn on Codex with the task's model, or return None when no Codex account has subscription capacity."""
    # Use the best account with subscription capacity, never spending credits, and report exhaustion
    # instead of waiting for it.
    codex = replace(cfg.codex, account_name=None, best_account=True, best_provider=True)
    saved = (state.backend, state.session_id, state.consumed_initial_resume, state.selected_account_home, state.account)
    state.backend = "codex"
    state.session_id = state.other_sessions.get("codex")
    state.consumed_initial_resume = True
    state.selected_account_home = None
    state.account = None
    try:
        while True:
            err(f"Running this turn on Codex ({codex.model or 'its default model'}).", level="warning")
            try:
                return runner.run(codex, work_dir, HANDOFF_NOTE + prompt, state, stop_controller, verbose)
            except ProviderExhaustedError as exc:
                err(str(exc), level="warning")
                if not exc.depleted:
                    err("No Codex account has subscription capacity; trying Claude models.", level="warning")
                    return None
    finally:
        state.other_sessions["codex"] = state.session_id
        state.backend, state.session_id, state.consumed_initial_resume, state.selected_account_home, state.account = (
            saved
        )


def _models_after(ladder: list[str], refused: str | None) -> list[str]:
    """The fallback models after the refused one, or all of them if it is not listed."""
    # A listed alias such as `fable` matches the version Claude Code reports refusing.
    for index, model in enumerate(ladder):
        if refused and same_model("claude", model, refused):
            return ladder[index + 1 :]
    return list(ladder)
