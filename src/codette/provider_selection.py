from __future__ import annotations

import random
import time
from dataclasses import replace
from datetime import date
from typing import Any, Callable

from .account_selection import account_statuses
from .claude_runner import _format_wait
from .codex_runner import ProviderExhaustedError, SessionState, _wait_for_capacity_retry, unusable_accounts
from .common import StopController
from .config import BACKENDS, AppConfig
from .ui import err

# Plan capacity in units of a $20 plan, which counts the same on both providers.
CLAUDE_PLAN_MULTIPLIERS = {
    "pro": 1.0,  # $20
    "max_5x": 5.0,  # $100
    "max": 5.0,  # Max with an unreadable tier: assume the smaller one
    "max_20x": 20.0,  # $200
}
CODEX_PLAN_MULTIPLIERS = {
    "plus": 1.0,  # $20
    "prolite": 5.0,  # $100
    "pro": 20.0,  # $200; 10x after CODEX_PRO_20X_UNTIL
    "promax": 25.0,  # $500
}
CODEX_PRO_20X_UNTIL = date(2026, 10, 29)
CODEX_PRO_LATER_MULTIPLIER = 10.0

# Capacity left at the weekly reset is lost, so an account's juice is its capacity per week until that
# reset: a full week counts as is, 12 hours fourteen times over. Resets under an hour away count as an
# hour, and an unknown reset as a week.
_WEEK_SECONDS = 7 * 24 * 3600.0
_MIN_RESET_SECONDS = 3600.0

# Waits while no provider has capacity: back off from a minute to an hour, or until a known reset.
_WAIT_INITIAL_SECONDS = 60.0
_WAIT_MAX_SECONDS = 60.0 * 60.0
_RESET_MARGIN_SECONDS = (30.0, 90.0)

HANDOFF_NOTE = (
    "Note: another coding agent has been working on this task since you last saw it, in a session you "
    "cannot see. Check the working tree (for example git status and git diff) and the task before you "
    "continue.\n\n"
)

_LABELS = {"codex": "Codex", "claude": "Claude"}


def plan_multiplier(provider: str, plan: str | None, today: date) -> float | None:
    if provider == "claude":
        return CLAUDE_PLAN_MULTIPLIERS.get(plan or "")
    if plan == "pro" and today > CODEX_PRO_20X_UNTIL:
        return CODEX_PRO_LATER_MULTIPLIER
    return CODEX_PLAN_MULTIPLIERS.get(plan or "")


class ProviderSelector:
    """Chooses between Codex and Claude by remaining plan capacity ("juice").

    A provider's juice is the sum, over its usable accounts, of the weekly remaining fraction times the
    plan's multiplier, scaled by how soon the weekly window resets (see ``_WEEK_SECONDS``). Codex accounts usable only through spending credits count for nothing. The selector
    starts on the provider with the most juice and chooses again, by juice alone, whenever an account runs
    out. When Claude runs out because of a session (5-hour) limit, the next exhausted Codex account switches
    back to Claude.
    """

    def __init__(
        self,
        statuses: Callable[[str, str, str | None], list[dict[str, Any]]] = account_statuses,
        today: Callable[[], date] = date.today,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.backend: str | None = None
        self.return_to_claude = False
        self._statuses = statuses
        self._today = today
        self._now = now
        self._sessions: dict[str, str | None] = {}
        self._handoff = False
        self._wait = _WAIT_INITIAL_SECONDS
        self._unknown_plans: set[tuple[str, str | None]] = set()

    def active_config(self, cfg: AppConfig) -> AppConfig:
        return replace(cfg, backend=self.backend) if self.backend else cfg

    def prompt(self, prompt: str) -> str:
        return HANDOFF_NOTE + prompt if self._handoff else prompt

    def succeeded(self) -> None:
        self._handoff = False
        self._wait = _WAIT_INITIAL_SECONDS

    def prepare(self, cfg: AppConfig, state: SessionState, stop_controller: StopController) -> None:
        """Choose the first provider, preferring the one the (possibly restored) session belongs to on ties.

        A session restored with the account it ran under stays on that provider and account, keeping its
        cached context; the runner reports the account as depleted if it has no capacity left.
        """
        if self.backend is None:
            if state.account is not None:
                self._switch(state.backend, state)
            else:
                self._switch(self._choose(cfg, state, stop_controller, preferred=state.backend), state)

    def handle_exhausted(
        self,
        exc: ProviderExhaustedError,
        cfg: AppConfig,
        state: SessionState,
        stop_controller: StopController,
    ) -> None:
        current = exc.provider
        other = "claude" if current == "codex" else "codex"
        err(str(exc), level="warning")
        if exc.depleted:
            # Moving to another account forfeits its cached context either way, so there is no reason to
            # prefer the current provider: choose afresh, except for the return to Claude.
            juice = self._juice_all(cfg, state)
            if current == "codex" and self.return_to_claude and juice["claude"] > 0:
                self.return_to_claude = False
                self._switch("claude", state)
                return
        else:
            # No account of the current provider is usable, whatever its status reports.
            juice = {current: 0.0, other: self.juice(cfg, other, state)}
        backend = self._choose(cfg, state, stop_controller, preferred=current, resets_at=exc.resets_at, juice=juice)
        if current == "claude" and backend == "codex" and exc.session_limited:
            self.return_to_claude = True
        self._switch(backend, state)

    def juice(self, cfg: AppConfig, provider: str, state: SessionState | None = None) -> float:
        agent = cfg.claude if provider == "claude" else cfg.codex
        model = cfg.claude.model if provider == "claude" else None
        # Accounts found unable to use the task's model count for nothing.
        unusable = set(unusable_accounts(state, provider, agent.model)) if state is not None else set()
        today = self._today()
        return sum(
            self._account_juice(provider, account, today)
            for account in self._statuses(provider, agent.binary, model)
            if account.get("name") not in unusable
        )

    def _account_juice(self, provider: str, account: dict[str, Any], today: date) -> float:
        if account.get("usable") is not True:
            return 0.0
        if provider == "codex" and account.get("selection") != "subscription":
            return 0.0
        remaining = account.get("weekly_remaining_percent")
        if remaining is None:
            remaining = 100  # usable with no reported window: headroom unknown
        if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
            return 0.0
        plan = account.get("plan")
        multiplier = plan_multiplier(provider, plan, today)
        if multiplier is None:
            if (provider, plan) not in self._unknown_plans:
                self._unknown_plans.add((provider, plan))
                err(f"Unknown {_LABELS[provider]} plan {plan!r}; counting it like a $20 plan.", level="warning")
            multiplier = 1.0
        capacity = max(0.0, min(float(remaining), 100.0)) / 100.0 * multiplier
        return capacity * _WEEK_SECONDS / self._seconds_until_reset(account.get("weekly_resets_at"))

    def _seconds_until_reset(self, resets_at: Any) -> float:
        if isinstance(resets_at, bool) or not isinstance(resets_at, (int, float)):
            return _WEEK_SECONDS
        return max(_MIN_RESET_SECONDS, float(resets_at) - self._now())

    def _juice_all(self, cfg: AppConfig, state: SessionState) -> dict[str, float]:
        return {provider: self.juice(cfg, provider, state) for provider in BACKENDS}

    def _choose(
        self,
        cfg: AppConfig,
        state: SessionState,
        stop_controller: StopController,
        *,
        preferred: str,
        resets_at: float | None = None,
        juice: dict[str, float] | None = None,
    ) -> str:
        """The provider with the most juice (preferring ``preferred`` on ties), waiting while neither has any."""
        while True:
            current = juice if juice is not None else self._juice_all(cfg, state)
            best = max(BACKENDS, key=lambda provider: (current[provider], provider == preferred))
            summary = ", ".join(f"{_LABELS[provider]} {current[provider]:.2f}" for provider in BACKENDS)
            if current[best] > 0:
                err(f"Plan capacity: {summary}.", level="muted")
                return best
            delay = random.uniform(self._wait, self._wait * 1.5)
            self._wait = min(self._wait * 2, _WAIT_MAX_SECONDS)
            if resets_at is not None:
                until_reset = resets_at - time.time() + random.uniform(*_RESET_MARGIN_SECONDS)
                if 0 < until_reset < delay:
                    delay = until_reset
            err(
                f"Neither Codex nor Claude has plan capacity ({summary}); checking again in {_format_wait(delay)}.",
                level="warning",
            )
            _wait_for_capacity_retry(delay, stop_controller)
            juice = None

    def _switch(self, backend: str, state: SessionState) -> None:
        if backend != state.backend:
            # Sessions are not portable across backends; keep each one to resume if we return.
            self._sessions[state.backend] = state.session_id
            self._handoff = self._handoff or state.session_id is not None
            state.session_id = self._sessions.get(backend)
            state.consumed_initial_resume = True
            state.selected_account_home = None
            state.account = None
            state.backend = backend
        if backend != self.backend:
            err(f"Using {_LABELS[backend]}.", level="info")
        self.backend = backend
