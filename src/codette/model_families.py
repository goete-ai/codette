"""Model families shared by Codex and Claude, so that a request can name a family rather than a version.

A bare family name means its latest model: Claude Code resolves aliases such as `fable` itself, and Codette
resolves a Codex family such as `astra` to the newest model `codex debug models` lists. Translating to the
other provider always gives the equivalent family's latest model, since versions do not correspond.
"""

from __future__ import annotations

import json
import re
import subprocess

from .common import CodetteError

CODEX_TO_CLAUDE_FAMILIES = {"astra": "fable", "sol": "opus", "terra": "sonnet", "luna": "haiku"}
CLAUDE_TO_CODEX_FAMILIES = {claude: codex for codex, claude in CODEX_TO_CLAUDE_FAMILIES.items()}

_CODEX_MODEL = re.compile(r"gpt-(\d+(?:\.\d+)*)-([a-z]+)")
_CLAUDE_MODEL = re.compile(r"claude-([a-z]+)-\d+(?:-\d+)*")


def family(provider: str, model: str) -> str | None:
    """The family of a model name, or None if it belongs to none Codette knows."""
    known = CODEX_TO_CLAUDE_FAMILIES if provider == "codex" else CLAUDE_TO_CODEX_FAMILIES
    name = model.removesuffix("[1m]")
    if name in known:
        return name
    match = (_CODEX_MODEL if provider == "codex" else _CLAUDE_MODEL).fullmatch(name)
    found = match.group(2 if provider == "codex" else 1) if match else None
    return found if found in known else None


def equivalent(provider: str, model: str, backend: str) -> str | None:
    """The model a request names, as backend runs it: unchanged on its own provider, else the family's latest."""
    if provider == backend:
        return model
    name = family(provider, model)
    if name is None:
        return None
    return (CODEX_TO_CLAUDE_FAMILIES if backend == "claude" else CLAUDE_TO_CODEX_FAMILIES)[name]


def same_model(provider: str, a: str, b: str) -> bool:
    """Whether two names can mean the same model: equal, or an alias and a version of its family."""
    a, b = a.removesuffix("[1m]"), b.removesuffix("[1m]")
    known = CODEX_TO_CLAUDE_FAMILIES if provider == "codex" else CLAUDE_TO_CODEX_FAMILIES
    if a == b:
        return True
    return (a in known or b in known) and family(provider, a) == family(provider, b)


_codex_models: dict[str, list[dict]] = {}


def _listed_codex_models(binary: str) -> list[dict]:
    if binary not in _codex_models:
        try:
            result = subprocess.run(
                [binary, "debug", "models"],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
                start_new_session=True,
            )
            models = json.loads(result.stdout).get("models") if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise CodetteError(f"Could not list Codex models with `{binary} debug models`: {exc}") from exc
        if not isinstance(models, list):
            raise CodetteError(
                f"Could not list Codex models with `{binary} debug models`: {result.stderr.strip()[:500]}"
            )
        _codex_models[binary] = [model for model in models if isinstance(model, dict)]
    return _codex_models[binary]


def resolve_codex_model(binary: str, model: str | None) -> str | None:
    """A model name for `codex`: a bare family becomes its newest listed model; anything else is unchanged."""
    if model not in CODEX_TO_CLAUDE_FAMILIES:
        return model
    candidates = []
    for entry in _listed_codex_models(binary):
        slug = entry.get("slug")
        match = _CODEX_MODEL.fullmatch(slug) if isinstance(slug, str) else None
        if match and match.group(2) == model and entry.get("visibility") != "hide":
            candidates.append((tuple(int(part) for part in match.group(1).split(".")), slug))
    if not candidates:
        raise CodetteError(f"Codex lists no {model} model")
    return max(candidates)[1]
