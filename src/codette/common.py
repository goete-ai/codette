from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any



class CodetteError(RuntimeError):
    pass


# Backward-compatible alias for older integrations/tests.
BurnDownError = CodetteError


class StopAfterTurn(RuntimeError):
    pass


class StopController:
    """Ctrl-C escalates: stop once the current task is committed, then after the turn, then at once."""

    def __init__(self) -> None:
        # Stop before the next task starts.
        self.task_end_requested = False
        # Stop before the next turn starts.
        self.requested = False
        self.interrupt_count = 0

    def handle_sigint(self, signum: int, frame: Any) -> None:  # noqa: ARG002
        from .ui import err

        self.interrupt_count += 1
        if self.interrupt_count == 1:
            self.task_end_requested = True
            err(
                (
                    "Stop requested: will exit once the current task is committed. "
                    "Press Ctrl-C again to stop after the current turn."
                ),
                level="warning",
            )
        elif self.interrupt_count == 2:
            self.requested = True
            err(
                "Stop requested: will exit after the current turn. Press Ctrl-C again to stop immediately.",
                level="warning",
            )
        else:
            raise KeyboardInterrupt


# How long an interrupted agent gets to exit before it is killed.
_AGENT_EXIT_SECONDS = 5


def _signal_group(process: subprocess.Popen[Any], signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError):
        pass


@contextmanager
def agent_process(*args: Any, **kwargs: Any) -> Iterator[subprocess.Popen[Any]]:
    """Run an agent in its own session, so that a Ctrl-C meant for Codette lets its turn finish.

    An immediate stop (KeyboardInterrupt) ends the agent and whatever it started.
    """
    with subprocess.Popen(*args, start_new_session=True, **kwargs) as process:
        try:
            yield process
        except KeyboardInterrupt:
            _signal_group(process, signal.SIGTERM)
            try:
                process.wait(timeout=_AGENT_EXIT_SECONDS)
            except subprocess.TimeoutExpired:
                _signal_group(process, signal.SIGKILL)
            raise
