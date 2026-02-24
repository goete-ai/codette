from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from test_support import make_config

from codette.codex_runner import SessionState
from codette.common import StopController
from codette.task_engine import run_loop


class _NoOpRunner:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
        self.calls += 1
        return "no_task"


class _SignalDuringRunRunner:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
        self.calls += 1
        stop_controller.handle_sigint(2, None)
        return "TASK-1"


class StopControllerTests(unittest.TestCase):
    def test_first_sigint_requests_graceful_stop_and_warns(self) -> None:
        controller = StopController()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            controller.handle_sigint(2, None)
        self.assertTrue(controller.requested)
        self.assertEqual(controller.interrupt_count, 1)
        self.assertIn("Press Ctrl-C again to stop immediately.", stderr.getvalue())

    def test_second_sigint_raises_keyboardinterrupt(self) -> None:
        controller = StopController()
        with redirect_stderr(io.StringIO()):
            controller.handle_sigint(2, None)
        with self.assertRaises(KeyboardInterrupt):
            controller.handle_sigint(2, None)
        self.assertEqual(controller.interrupt_count, 2)

    def test_run_loop_stops_immediately_if_stop_already_requested(self) -> None:
        cfg = make_config()
        runner = _NoOpRunner()
        controller = StopController()
        controller.requested = True
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: demo\n", encoding="utf-8")
            (work_dir / "DONE.md").write_text("# Done\n", encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    controller,
                    runner,
                    max_tasks=0,
                    verbose=False,
                    commit_scope_guardrail=False,
                )

        self.assertEqual(rc, 130)
        self.assertEqual(runner.calls, 0)
        self.assertIn("Stopping after current turn.", stdout.getvalue())

    def test_run_loop_stops_after_current_turn_when_sigint_arrives(self) -> None:
        cfg = make_config()
        runner = _SignalDuringRunRunner()
        controller = StopController()
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: demo\n", encoding="utf-8")
            (work_dir / "DONE.md").write_text("# Done\n", encoding="utf-8")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    controller,
                    runner,
                    max_tasks=0,
                    verbose=False,
                    commit_scope_guardrail=False,
                )

        self.assertEqual(rc, 130)
        self.assertEqual(runner.calls, 1)
        self.assertIn("Stop requested: script will exit after the current Codex turn completes.", stderr.getvalue())
        self.assertIn("Stopping after current turn.", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
