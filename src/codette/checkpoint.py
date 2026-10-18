from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .common import CodetteError


@dataclass
class PersistedRunState:
    version: int = 1
    current_task_id: str | None = None
    phase: str = "derive_task_id"
    work_turn_count: int = 1
    completed_tasks: int = 0
    total_turns: int = 0
    session_id: str | None = None
    consumed_initial_resume: bool = False
    mock_index: int = 0
    backend: str = "codex"
    account: str | None = None


class CheckpointStore:
    def __init__(self, path: Path | None) -> None:
        self.path = path

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def load(self) -> PersistedRunState | None:
        if not self.enabled or self.path is None or not self.path.exists():
            return None

        try:
            raw = json.loads(self.path.read_text())
        except json.JSONDecodeError as exc:
            raise CodetteError(f"Invalid checkpoint JSON at {self.path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise CodetteError(f"Invalid checkpoint format at {self.path}: expected JSON object")

        return self._parse_state(raw)

    def save(self, state: PersistedRunState) -> None:
        if not self.enabled or self.path is None:
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(asdict(state), indent=2, sort_keys=True) + "\n"
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(payload)
        tmp.replace(self.path)

    def clear(self) -> None:
        if not self.enabled or self.path is None:
            return
        self.path.unlink(missing_ok=True)

    def _parse_state(self, raw: dict[str, Any]) -> PersistedRunState:
        version = int(raw.get("version", 1))
        if version != 1:
            raise CodetteError(f"Unsupported checkpoint version {version} in {self.path}")

        phase = str(raw.get("phase", "derive_task_id"))
        current_task_id_raw = raw.get("current_task_id")
        if current_task_id_raw is None:
            current_task_id = None
        else:
            current_task_id = str(current_task_id_raw).strip() or None

        work_turn_count = int(raw.get("work_turn_count", 1))
        completed_tasks = int(raw.get("completed_tasks", 0))
        total_turns = int(raw.get("total_turns", 0))
        if work_turn_count < 1:
            raise CodetteError(f"Invalid checkpoint value work_turn_count={work_turn_count} in {self.path}")
        if completed_tasks < 0:
            raise CodetteError(f"Invalid checkpoint value completed_tasks={completed_tasks} in {self.path}")
        if total_turns < 0:
            raise CodetteError(f"Invalid checkpoint value total_turns={total_turns} in {self.path}")

        session_id_raw = raw.get("session_id")
        session_id = str(session_id_raw).strip() if session_id_raw else None
        consumed_initial_resume = bool(raw.get("consumed_initial_resume", False))
        mock_index = int(raw.get("mock_index", 0))
        if mock_index < 0:
            raise CodetteError(f"Invalid checkpoint value mock_index={mock_index} in {self.path}")
        backend = str(raw.get("backend") or "codex").strip().lower()
        account = str(raw.get("account") or "").strip() or None

        return PersistedRunState(
            version=version,
            current_task_id=current_task_id,
            phase=phase,
            work_turn_count=work_turn_count,
            completed_tasks=completed_tasks,
            total_turns=total_turns,
            session_id=session_id,
            consumed_initial_resume=consumed_initial_resume,
            mock_index=mock_index,
            backend=backend,
            account=account,
        )
