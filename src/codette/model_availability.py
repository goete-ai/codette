"""Which of a tracker's model requests no account can run right now."""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .account_selection import account_statuses
from .config import AppConfig
from .queuetie import CLAUDE_TO_CODEX_MODELS, CODEX_TO_CLAUDE_MODELS, ModelRequest, pending_model_requests


@dataclass(frozen=True)
class UnavailableRequest:
    request: ModelRequest
    model: str
    resets_at: float | None


def _managed(cfg: AppConfig, backend: str) -> bool:
    agent = cfg.claude if backend == "claude" else cfg.codex
    return bool(agent.best_account or agent.account_name)


def _backends(cfg: AppConfig) -> tuple[str, ...]:
    return ("claude", "codex") if cfg.best_provider else (cfg.backend,)


def _resolved_model(request: ModelRequest, backend: str) -> str | None:
    """The model a request runs on under backend; None when it names none or has no equivalent there."""
    try:
        settings = json.loads(request.spec)
    except ValueError:
        return None
    model = settings.get("model") if isinstance(settings, dict) else None
    if not isinstance(model, str) or request.provider == backend:
        return model if isinstance(model, str) else None
    return (CODEX_TO_CLAUDE_MODELS if backend == "claude" else CLAUDE_TO_CODEX_MODELS).get(model)


def _model_capacity(cfg: AppConfig, backend: str, model: str) -> tuple[bool, float | None]:
    """Whether an account can run model, and otherwise when the first one resets. Unreadable counts as able."""
    agent = cfg.claude if backend == "claude" else cfg.codex
    records = account_statuses(
        backend, agent.binary, model if backend == "claude" else None, name=agent.account_name
    )
    records = [record for record in records if record.get("name") not in agent.exclude_accounts]
    if any(record.get("usable") is not False or record.get("error") for record in records):
        return True, None
    resets = [record["weekly_resets_at"] for record in records if isinstance(record.get("weekly_resets_at"), int | float)]
    return False, float(min(resets)) if resets else None


def unavailable_requests(cfg: AppConfig, work_dir: Path) -> list[UnavailableRequest]:
    """Pending model requests that no usable account can run on any backend this run may use.

    Without managed accounts there is nothing to consult, so nothing counts as unavailable.
    """
    backends = _backends(cfg)
    if not all(_managed(cfg, backend) for backend in backends):
        return []
    capacity: dict[tuple[str, str], tuple[bool, float | None]] = {}
    unavailable = []
    for request in pending_model_requests(cfg, work_dir):
        blocked_on: list[tuple[str, float | None]] = []
        for backend in backends:
            model = _resolved_model(request, backend)
            if model is None:
                break
            key = (backend, model)
            if key not in capacity:
                capacity[key] = _model_capacity(cfg, backend, model)
            able, resets_at = capacity[key]
            if able:
                break
            blocked_on.append((model, resets_at))
        else:
            resets = [resets_at for _, resets_at in blocked_on if resets_at is not None]
            unavailable.append(UnavailableRequest(request, blocked_on[0][0], min(resets) if resets else None))
    return unavailable


def exclude_arguments(unavailable: list[UnavailableRequest]) -> list[str]:
    arguments = []
    for row in unavailable:
        arguments += ["--exclude-model", row.request.provider, row.request.spec]
    return arguments


def selection_note(unavailable: list[UnavailableRequest], rejected: str | None = None) -> str:
    """Added to the selection prompt: what cannot run now, and how to ask queuetie for what can."""
    models = []
    for row in unavailable:
        when = (
            f", expected back around {datetime.fromtimestamp(row.resets_at, timezone.utc):%Y-%m-%d %H:%M} UTC"
            if row.resets_at is not None
            else ""
        )
        entry = f"{row.model}{when}"
        if entry not in models:
            models.append(entry)
    lines = [
        "No account has capacity for these models right now: " + "; ".join(models) + ".",
        "Work requesting them cannot run, so choose the best other ready work. This is a deliberate reason to leave "
        "an unfinished current selection open: do not resume it if it needs one of these models. Waiting work stays "
        "open and returns to the recommendations once capacity does.",
        "Add these arguments to every queuetie plan command so that it leaves that work out:",
        shlex.join(exclude_arguments(unavailable)),
    ]
    if rejected:
        reason = "ready work that can run remains" if rejected == "no_task" else "it needs one of these models"
        lines.append(f"Your previous answer, {rejected}, cannot be used: {reason}.")
    return "\n\n" + "\n".join(lines)
