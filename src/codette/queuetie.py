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

# Listing a large tracker's requests or planning over it can take far longer than one task's status.
_SLOW_QUERY_SECONDS = 300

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


def _query(
    cfg: AppConfig,
    work_dir: Path,
    verb: str,
    arguments: list[str],
    subject: str,
    *,
    timeout: float = 30,
    ok_codes: tuple[int, ...] = (0,),
) -> dict[str, Any]:
    # Queuetie finds the project from the working directory; a project's launcher may refuse --root.
    command = [cfg.queuetie.binary, verb, "--json", *arguments]
    try:
        result = subprocess.run(
            command,
            cwd=work_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            start_new_session=True,  # A Ctrl-C meant for Codette must not fail this query.
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CodetteError(f"Could not query queuetie for {subject}: {exc}") from exc
    if result.returncode not in ok_codes:
        detail = (result.stderr.strip() or result.stdout.strip())[:2000]
        raise CodetteError(f"Queuetie {verb} failed for {subject} ({result.returncode}): {detail}")
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise CodetteError(f"Queuetie {verb} returned invalid JSON") from exc
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("schema_version") != 1:
        raise CodetteError(f"Queuetie {verb} returned an unsupported or unsuccessful response")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise CodetteError(f"Queuetie {verb} returned an unsupported or unsuccessful response")
    return data


def _status(cfg: AppConfig, work_dir: Path, task_id: str) -> dict[str, Any]:
    return _query(cfg, work_dir, "status", ["--", task_id], f"task {task_id!r}")


@dataclass(frozen=True)
class ModelRequest:
    """An exact model request as queuetie stores it."""

    provider: str
    spec: str


def _model_request(override: Any) -> ModelRequest | None:
    if isinstance(override, dict) and isinstance(override.get("provider"), str) and isinstance(override.get("spec"), str):
        return ModelRequest(override["provider"], override["spec"])
    return None


def pending_model_requests(cfg: AppConfig, work_dir: Path) -> list[ModelRequest]:
    """The distinct model requests of planned, unfinished tasks."""
    data = _query(
        cfg, work_dir, "status", ["--has-model", "--state", "pending", "--disposition", "planned"],
        "pending model requests", timeout=_SLOW_QUERY_SECONDS,
    )
    requests = [_model_request(item.get("model_override")) for item in data.get("items", []) if isinstance(item, dict)]
    return list(dict.fromkeys(request for request in requests if request is not None))


@dataclass(frozen=True)
class FilteredPlan:
    """The best recommendation that leaves out some model requests."""

    task_id: str | None
    # Pending units left out; with no task_id, the work that remains is waiting on them.
    excluded_units: int


def filtered_plan(cfg: AppConfig, work_dir: Path, exclude_arguments: list[str]) -> FilteredPlan:
    # Exit 3 means nothing can be recommended although work remains.
    data = _query(
        cfg, work_dir, "plan", ["--id", *exclude_arguments], "the filtered plan",
        timeout=_SLOW_QUERY_SECONDS, ok_codes=(0, 3),
    )
    exclusions = data.get("model_exclusions")
    forecast = data.get("forecast")
    if not isinstance(exclusions, dict) or not isinstance(forecast, list):
        raise CodetteError("Queuetie plan did not report model exclusions; update queuetie to a version with --exclude-model")
    tasks = forecast[0].get("tasks") if forecast and isinstance(forecast[0], dict) else None
    task_id = tasks[0] if isinstance(tasks, list) and tasks and isinstance(tasks[0], str) else None
    excluded = exclusions.get("pending_units")
    return FilteredPlan(task_id, excluded if isinstance(excluded, int) else 0)


def task_needs_request(cfg: AppConfig, work_dir: Path, task_id: str, requests: set[ModelRequest]) -> bool:
    """Whether the task, or an unfinished member of its joint unit, stores one of these requests."""
    data = _status(cfg, work_dir, task_id)
    overrides = [data.get("model_override")]
    unit_model = data.get("unit_model")
    members = unit_model.get("members") if isinstance(unit_model, dict) else None
    if isinstance(members, list):
        overrides += [m.get("model_override") for m in members if isinstance(m, dict) and not m.get("complete")]
    return any(_model_request(override) in requests for override in overrides)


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
