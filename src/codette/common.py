from __future__ import annotations

from typing import Any


class CodetteError(RuntimeError):
    pass


# Backward-compatible alias for older integrations/tests.
BurnDownError = CodetteError


class StopAfterTurn(RuntimeError):
    pass


class StopController:
    def __init__(self) -> None:
        self.requested = False
        self.interrupt_count = 0

    def handle_sigint(self, signum: int, frame: Any) -> None:  # noqa: ARG002
        self.interrupt_count += 1
        if self.interrupt_count == 1:
            self.requested = True
            from .ui import err

            err(
                (
                    "Stop requested: script will exit after the current Codex turn completes. "
                    "Press Ctrl-C again to stop immediately."
                ),
                level="warning",
            )
            return
        raise KeyboardInterrupt
