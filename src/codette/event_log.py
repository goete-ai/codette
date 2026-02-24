from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


@dataclass
class TurnEvent:
    schema_version: int
    run_id: str
    timestamp_utc: str
    turn_index: int
    phase: str
    prompt_type: str
    task_id: str | None
    codex_command_mode: str
    codex_output_mode: str
    response_classification: str
    elapsed_ms: int
    exit_status: str
    session_id: str | None
    response_chars: int
    response_preview: str
    error: str | None


def _preview(text: str, limit: int = 200) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"


class EventLogger:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.run_id = uuid4().hex

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def write(
        self,
        *,
        turn_index: int,
        phase: str,
        prompt_type: str,
        task_id: str | None,
        codex_command_mode: str,
        codex_output_mode: str,
        response_classification: str,
        elapsed_ms: int,
        exit_status: str,
        session_id: str | None,
        response_text: str = "",
        error: str | None = None,
    ) -> None:
        if not self.enabled or self.path is None:
            return

        event = TurnEvent(
            schema_version=1,
            run_id=self.run_id,
            timestamp_utc=datetime.now(timezone.utc).isoformat(),
            turn_index=turn_index,
            phase=phase,
            prompt_type=prompt_type,
            task_id=task_id,
            codex_command_mode=codex_command_mode,
            codex_output_mode=codex_output_mode,
            response_classification=response_classification,
            elapsed_ms=elapsed_ms,
            exit_status=exit_status,
            session_id=session_id,
            response_chars=len(response_text),
            response_preview=_preview(response_text) if response_text else "",
            error=error,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(event), sort_keys=True) + "\n")
