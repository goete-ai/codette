from __future__ import annotations

import io
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from test_support import make_config

from codette.codex_runner import SessionState, _wait_for_capacity_retry
from codette.common import CodetteError, StopAfterTurn, StopController, agent_process
from codette.task_engine import LoopState, run_loop


class _NoOpRunner:
    def __init__(self) -> None:
        self.calls = 0

    def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
        self.calls += 1
        return "no_task"


class StopControllerTests(unittest.TestCase):
    def test_ctrl_c_escalates_from_task_end_to_turn_end_to_immediate(self) -> None:
        controller = StopController()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            controller.handle_sigint(2, None)
            self.assertTrue(controller.task_end_requested)
            self.assertFalse(controller.requested)
            self.assertIn("will exit once the current task is committed", stderr.getvalue())
            controller.handle_sigint(2, None)
            self.assertTrue(controller.requested)
            self.assertIn("will exit after the current turn", stderr.getvalue())
            with self.assertRaises(KeyboardInterrupt):
                controller.handle_sigint(2, None)
        self.assertEqual(controller.interrupt_count, 3)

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

    def run_tasks(self, replies, *, signal_at=(), signals=1, stop=None, series=False):
        """Run with replies; signals Ctrl-C presses arrive during the turns numbered in signal_at."""
        replies = iter(replies)
        prompts = []
        controller = stop or StopController()

        class Runner:
            def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
                prompts.append(prompt)
                if len(prompts) in signal_at:
                    for _ in range(signals):
                        stop_controller.handle_sigint(2, None)
                if stop_controller.requested:
                    raise StopAfterTurn("Stop requested by user")
                return next(replies, "no_task")

        cfg = make_config()
        cfg.series.enabled = series
        store_loop = LoopState()
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n", encoding="utf-8")
            (work_dir / "DONE.md").write_text("# Done\n", encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    controller,
                    Runner(),
                    max_tasks=0,
                    verbose=False,
                    loop_state=store_loop,
                    commit_scope_guardrail=False,
                )
        return rc, prompts, stdout.getvalue(), store_loop

    # Selection, initial, is_done, move_to_done, commit, then the next selection.
    TASK = ["TASK-1", "started", "y", "moved", "committed"]

    def test_first_ctrl_c_finishes_and_commits_the_task(self) -> None:
        for turn in (2, 3, 4, 5):
            with self.subTest(turn=turn):
                rc, prompts, output, loop = self.run_tasks(self.TASK + ["TASK-2"], signal_at=(turn,))
                self.assertEqual(rc, 130)
                self.assertEqual(len(prompts), 5)
                self.assertIn("Completed task: TASK-1", output)
                self.assertIn("Stopping at the end of the task.", output)
                self.assertEqual((loop.phase, loop.current_task_id, loop.completed_tasks), ("derive_task_id", None, 1))

    def test_first_ctrl_c_keeps_working_while_the_task_is_not_done(self) -> None:
        replies = ["TASK-1", "started", "n", "more", "y", "moved", "committed"]
        rc, prompts, output, _ = self.run_tasks(replies, signal_at=(3,))
        self.assertEqual((rc, len(prompts)), (130, 7))
        self.assertIn("Completed task: TASK-1", output)

    def test_first_ctrl_c_during_selection_starts_no_task(self) -> None:
        rc, prompts, output, loop = self.run_tasks(["TASK-1"], signal_at=(1,))
        self.assertEqual((rc, len(prompts)), (130, 1))
        self.assertNotIn("Processing task", output)
        self.assertEqual((loop.phase, loop.current_task_id), ("derive_task_id", None))

    def test_first_ctrl_c_stops_before_a_series_follow_up(self) -> None:
        rc, prompts, _, loop = self.run_tasks(self.TASK, signal_at=(2,), series=True)
        self.assertEqual((rc, len(prompts)), (130, 5))
        self.assertEqual((loop.phase, loop.current_task_id), ("series_boundary", "TASK-1"))

    def test_second_ctrl_c_stops_after_the_turn(self) -> None:
        rc, prompts, output, loop = self.run_tasks(self.TASK, signal_at=(3,), signals=2)
        self.assertEqual((rc, len(prompts)), (130, 3))
        self.assertIn("Stopping after current turn.", output)
        self.assertNotIn("Completed task", output)
        self.assertEqual((loop.phase, loop.current_task_id), ("is_done", "TASK-1"))

    def test_a_task_failure_after_the_first_ctrl_c_still_stops(self) -> None:
        class Failing:
            calls = 0

            def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
                Failing.calls += 1
                if Failing.calls == 1:
                    return "TASK-1"
                stop_controller.handle_sigint(2, None)
                raise CodetteError("broken")

        cfg = make_config()
        cfg.behavior.stop_on_task_error = False
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            rc = run_loop(
                cfg, Path(td), SessionState(), StopController(), Failing(), max_tasks=0, verbose=False,
                commit_scope_guardrail=False,
            )
        self.assertEqual((rc, Failing.calls), (130, 2))
        self.assertIn("Stopping at the end of the task.", stdout.getvalue())

    def test_a_wait_between_tasks_stops_on_the_first_ctrl_c(self) -> None:
        stop = StopController()
        stop.task_end_requested = True
        _wait_for_capacity_retry(0, stop)
        with self.assertRaises(StopAfterTurn):
            _wait_for_capacity_retry(60, stop, between_tasks=True)


class AgentProcessTests(unittest.TestCase):
    def test_runs_in_its_own_session(self) -> None:
        with agent_process([sys.executable, "-c", "pass"]) as process:
            self.assertEqual(os.getsid(process.pid), process.pid)

    def test_an_immediate_stop_ends_the_agent_and_what_it_started(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            child_pid = Path(td) / "child"
            script = (
                "import pathlib, subprocess, sys, time\n"
                "child = subprocess.Popen(['sleep', '60'])\n"
                f"pathlib.Path({str(child_pid)!r}).write_text(str(child.pid))\n"
                "time.sleep(60)\n"
            )
            with self.assertRaises(KeyboardInterrupt):
                with agent_process([sys.executable, "-c", script]) as process:
                    deadline = time.monotonic() + 20
                    while not child_pid.exists() or not child_pid.read_text():
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    raise KeyboardInterrupt
            self.assertIsNotNone(process.poll())
            pid = int(child_pid.read_text())
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return
                time.sleep(0.05)
            self.fail("The agent's child outlived the immediate stop")


if __name__ == "__main__":
    unittest.main()
