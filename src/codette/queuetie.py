from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .common import CodetteError
from .config import AppConfig

EFFORT_KEYS = {"codex": "model_reasoning_effort", "claude": "effort"}

# Equivalent models across backends, used when a task's override names the other provider.
CODEX_TO_CLAUDE_MODELS = {
    "gpt-6.1-sol": "claude-opus-5-5",
    "gpt-6-astra": "claude-fable-5-1",
}
CLAUDE_TO_CODEX_MODELS = {claude: codex for codex, claude in CODEX_TO_CLAUDE_MODELS.items()}

# Effort levels without a counterpart on the other backend; unlisted levels carry over unchanged.
CODEX_TO_CLAUDE_EFFORTS = {"none": "low", "minimal": "low"}
CLAUDE_TO_CODEX_EFFORTS: dict[str, str] = {}


def _translate(settings: dict[str, str], provider: str, backend: str, task_id: str) -> dict[str, str]:
    to_claude = backend == "claude"
    models = CODEX_TO_CLAUDE_MODELS if to_claude else CLAUDE_TO_CODEX_MODELS
    efforts = CODEX_TO_CLAUDE_EFFORTS if to_claude else CLAUDE_TO_CODEX_EFFORTS
    translated = {}
    if "model" in settings:
        model = settings["model"]
        if model not in models:
            raise CodetteError(
                f"Queuetie task {task_id!r}: no {backend} equivalent for {provider} model {model!r}"
            )
        translated["model"] = models[model]
    effort = settings.get(EFFORT_KEYS[provider])
    if effort is not None:
        translated[EFFORT_KEYS[backend]] = efforts.get(effort, effort)
    return translated


@dataclass
class TaskStatus:
    complete: bool
    # The unfinished tasks this one directly requires or must come after.
    blockers: list[str]
    # No blockers and no active deferral: it can be worked on now.
    ready: bool


def _status(cfg: AppConfig, work_dir: Path, task_id: str) -> dict[str, Any]:
    # Queuetie finds the project from the working directory; a project's launcher may refuse --root.
    command = [cfg.queuetie.binary, "status", "--json", "--", task_id]
    try:
        result = subprocess.run(command, cwd=work_dir, capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CodetteError(f"Could not query queuetie for task {task_id!r}: {exc}") from exc
    if result.returncode:
        detail = (result.stderr.strip() or result.stdout.strip())[:2000]
        raise CodetteError(f"Queuetie status failed for task {task_id!r} ({result.returncode}): {detail}")
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise CodetteError("Queuetie status returned invalid JSON") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("schema_version") != 1:
        raise CodetteError("Queuetie status returned an unsupported or unsuccessful response")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise CodetteError("Queuetie status returned an unsupported or unsuccessful response")
    return data


def task_status(cfg: AppConfig, work_dir: Path, task_id: str) -> TaskStatus:
    data = _status(cfg, work_dir, task_id)
    rows = data.get("blockers")
    if not isinstance(rows, list) or not all(isinstance(row, dict) and row.get("task") for row in rows):
        raise CodetteError(f"Queuetie status for task {task_id!r} lacks a blockers list")
    blockers = [str(row["task"]) for row in rows]
    return TaskStatus(
        complete=data.get("complete") is True,
        blockers=blockers,
        ready=not blockers and data.get("prerequisite_ready") is True and data.get("deferred") is not True,
    )


def workable_blocker(cfg: AppConfig, work_dir: Path, blockers: list[str]) -> str | None:
    """The first of blockers, or of their own blockers in turn, that can be worked on now."""
    seen: set[str] = set()
    pending = list(reversed(blockers))
    while pending:
        task_id = pending.pop()
        if task_id in seen:
            continue
        seen.add(task_id)
        status = task_status(cfg, work_dir, task_id)
        if status.complete:
            continue
        if status.ready:
            return task_id
        pending.extend(reversed(status.blockers))
    return None


def task_config(cfg: AppConfig, work_dir: Path, task_id: str) -> AppConfig:
    if not cfg.queuetie.enabled:
        return cfg
    data = _status(cfg, work_dir, task_id)
    if "model_override" not in data:
        raise CodetteError(
            "Queuetie status lacks model_override; update queuetie to a version supporting model overrides"
        )
    override = data["model_override"]
    if override is None:
        return cfg
    provider = override.get("provider") if isinstance(override, dict) else None
    if provider not in EFFORT_KEYS:
        raise CodetteError(f"Queuetie task {task_id!r} must use provider 'codex' or 'claude'")
    label = "Claude" if provider == "claude" else "Codex"
    effort_key = EFFORT_KEYS[provider]
    spec = override.get("spec")
    try:
        settings = json.loads(spec) if isinstance(spec, str) else None
    except ValueError as exc:
        raise CodetteError(f"Queuetie task {task_id!r}: {label} spec must be a JSON object") from exc
    allowed = {"model", effort_key}
    if not isinstance(settings, dict) or not settings or settings.keys() - allowed:
        raise CodetteError(
            f"Queuetie task {task_id!r}: {label} spec must contain model and/or {effort_key} only"
        )
    for key, value in settings.items():
        pattern = r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*" if key == "model" else r"[A-Za-z0-9_-]+"
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            raise CodetteError(f"Queuetie task {task_id!r}: invalid {key} value")
    # With --best-provider, or Codex after a Claude refusal, a task can run on either backend; configure both.
    either = cfg.best_provider or bool(cfg.claude.refusal_fallback and cfg.claude.refusal_fallback_codex)
    for backend in EFFORT_KEYS if either else (cfg.backend,):
        cfg = _apply(cfg, backend, settings if provider == backend else _translate(settings, provider, backend, task_id))
    return cfg


def _apply(cfg: AppConfig, backend: str, settings: dict[str, str]) -> AppConfig:
    if backend == "claude":
        return replace(
            cfg,
            claude=replace(
                cfg.claude,
                model=settings.get("model", cfg.claude.model),
                effort=settings.get("effort", cfg.claude.effort),
            ),
        )
    return replace(
        cfg,
        codex=replace(
            cfg.codex,
            model=settings.get("model", cfg.codex.model),
            model_reasoning_effort=settings.get("model_reasoning_effort", cfg.codex.model_reasoning_effort),
        ),
    )
