from __future__ import annotations

import json
import re
import subprocess
from dataclasses import replace
from pathlib import Path

from .common import CodetteError
from .config import AppConfig


def task_config(cfg: AppConfig, work_dir: Path, task_id: str) -> AppConfig:
    if not cfg.queuetie.enabled:
        return cfg
    command = [cfg.queuetie.binary, "status", "--root", str(work_dir.resolve()), "--json", "--", task_id]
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
    if not isinstance(data, dict) or "model_override" not in data:
        raise CodetteError(
            "Queuetie status lacks model_override; update queuetie to a version supporting model overrides"
        )
    override = data["model_override"]
    if override is None:
        return cfg
    provider = cfg.backend
    label = "Claude" if provider == "claude" else "Codex"
    effort_key = "effort" if provider == "claude" else "model_reasoning_effort"
    if not isinstance(override, dict) or override.get("provider") != provider:
        raise CodetteError(f"Queuetie task {task_id!r} must use provider {provider!r}")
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
    if provider == "claude":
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
