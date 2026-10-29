from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.checkpoint import CheckpointStore
from codette.codex_runner import SessionState
from codette.common import BurnDownError
from codette.common import StopController
from codette.task_engine import LoopState, derive_task_id, process_task, run_loop


class SequenceRunner:
    def __init__(self, responses: list[str]) -> None:
        self._responses = responses
        self.prompts: list[str] = []

    def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
        self.prompts.append(prompt)
        if not self._responses:
            raise AssertionError("runner exhausted")
        return self._responses.pop(0)


class TaskEngineModuleTests(unittest.TestCase):
    def test_derive_task_id_uses_runner_contract(self) -> None:
        cfg = make_config()
        runner = SequenceRunner(["TASK-10"])
        task_id = derive_task_id(cfg, Path("."), SessionState(), StopController(), False, runner)
        self.assertEqual(task_id, "TASK-10")
        self.assertEqual(runner.prompts, ["derive"])

    def test_process_task_uses_runner_contract(self) -> None:
        cfg = make_config()
        runner = SequenceRunner(["started", "n", "continued", "y", "moved", "committed"])
        process_task(cfg, Path("."), "TASK-2", SessionState(), StopController(), False, runner)
        self.assertEqual(
            runner.prompts,
            [
                "initial TASK-2",
                "is_done TASK-2",
                "keep_going TASK-2",
                "is_done TASK-2",
                "move_to_done TASK-2",
                "commit TASK-2",
            ],
        )

    def test_process_task_uses_no_test_initial_when_prompt_says_no(self) -> None:
        cfg = make_config(prompts={"requires_tests": "requires_tests {task_id}", "initial_no_tests": "initial_no_tests {task_id}"})
        runner = SequenceRunner(["n", "started", "y", "moved", "committed"])
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-2: should not add tests for this task\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            process_task(cfg, work_dir, "TASK-2", SessionState(), StopController(), False, runner)

        self.assertEqual(
            runner.prompts,
            [
                "requires_tests TASK-2",
                "initial_no_tests TASK-2",
                "is_done TASK-2",
                "move_to_done TASK-2",
                "commit TASK-2",
            ],
        )

    def test_process_task_uses_standard_initial_when_prompt_says_yes(self) -> None:
        cfg = make_config(prompts={"requires_tests": "requires_tests {task_id}", "initial_no_tests": "initial_no_tests {task_id}"})
        runner = SequenceRunner(["y", "started", "y", "moved", "committed"])
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-2: do not run tests unless needed\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            process_task(cfg, work_dir, "TASK-2", SessionState(), StopController(), False, runner)

        self.assertEqual(
            runner.prompts,
            [
                "requires_tests TASK-2",
                "initial TASK-2",
                "is_done TASK-2",
                "move_to_done TASK-2",
                "commit TASK-2",
            ],
        )

    def test_process_task_raises_on_unexpected_requires_tests_answer(self) -> None:
        cfg = make_config(prompts={"requires_tests": "requires_tests {task_id}", "initial_no_tests": "initial_no_tests {task_id}"})
        runner = SequenceRunner(["maybe"])
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-9: no tests for this change\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            with self.assertRaises(BurnDownError):
                process_task(cfg, work_dir, "TASK-9", SessionState(), StopController(), False, runner)

    def test_process_task_raises_on_unexpected_done_value(self) -> None:
        cfg = make_config()
        runner = SequenceRunner(["started", "maybe"])
        with self.assertRaises(BurnDownError):
            process_task(cfg, Path("."), "TASK-X", SessionState(), StopController(), False, runner)

    def test_run_loop_stops_when_no_task(self) -> None:
        cfg = make_config()
        runner = SequenceRunner(["no_task"])
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=0,
                    verbose=False,
                )

        self.assertEqual(rc, 0)
        self.assertIn("No remaining TODO tasks reported by Codex", out.getvalue())

    def test_finished_run_keeps_its_session_in_the_checkpoint(self) -> None:
        cfg = make_config()
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            store = CheckpointStore(work_dir / "checkpoint.json")
            state = SessionState(session_id="s1", consumed_initial_resume=True, backend="claude", account="work")
            loop_state = LoopState(completed_tasks=3, total_turns=40)
            with redirect_stdout(io.StringIO()):
                rc = run_loop(
                    cfg,
                    work_dir,
                    state,
                    StopController(),
                    SequenceRunner(["no_task"]),
                    max_tasks=0,
                    verbose=False,
                    loop_state=loop_state,
                    checkpoint_store=store,
                    commit_scope_guardrail=False,
                )
            self.assertEqual(rc, 0)
            saved = store.load()
            assert saved is not None
            self.assertEqual(
                (saved.session_id, saved.consumed_initial_resume, saved.backend, saved.account),
                ("s1", True, "claude", "work"),
            )
            self.assertEqual(
                (saved.phase, saved.current_task_id, saved.completed_tasks, saved.total_turns),
                ("derive_task_id", None, 0, 0),
            )

    def test_run_loop_falls_back_to_local_task_when_codex_reports_no_task(self) -> None:
        cfg = make_config()
        runner = SequenceRunner(["no_task", "started", "y", "moved", "committed"])

        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: demo\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=1,
                    verbose=False,
                    tracker_backup=False,
                )

            self.assertEqual(rc, 0)
            self.assertEqual(
                runner.prompts,
                [
                    "derive",
                    "initial TASK-1",
                    "is_done TASK-1",
                    "move_to_done TASK-1",
                    "commit TASK-1",
                ],
            )
            self.assertIn("Completed task: TASK-1", out.getvalue())

    def test_run_loop_uses_no_test_initial_when_task_requests_no_tests(self) -> None:
        cfg = make_config(prompts={"requires_tests": "requires_tests {task_id}", "initial_no_tests": "initial_no_tests {task_id}"})
        runner = SequenceRunner(["TASK-1", "n", "started", "y", "moved", "committed"])

        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: skip tests for this documentation-only change\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=1,
                    verbose=False,
                )

            self.assertEqual(rc, 0)
            self.assertEqual(
                runner.prompts,
                [
                    "derive",
                    "requires_tests TASK-1",
                    "initial_no_tests TASK-1",
                    "is_done TASK-1",
                    "move_to_done TASK-1",
                    "commit TASK-1",
                ],
            )

    def test_run_loop_rejects_a_selection_reply_that_is_not_a_task_id(self) -> None:
        cfg = make_config()
        reply = "There's no task ID to return: `./queue next --id` failed.\n\nThe next item is blocked."
        runner = SequenceRunner([reply])
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            store = CheckpointStore(work_dir / "checkpoint.json")
            loop = LoopState(completed_tasks=3)
            with redirect_stdout(io.StringIO()), patch("codette.task_engine.err") as err:
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=0,
                    verbose=False,
                    loop_state=loop,
                    checkpoint_store=store,
                    commit_scope_guardrail=False,
                )
            persisted = store.load()

        self.assertEqual(rc, 1)
        self.assertEqual(runner.prompts, ["derive"])
        self.assertIn("Task selection did not return a task ID", err.call_args.args[0])
        assert persisted is not None
        self.assertEqual((persisted.phase, persisted.current_task_id), ("derive_task_id", None))

    def test_run_loop_tracker_backup_overrides_derive_and_reconciles_move(self) -> None:
        cfg = make_config()
        runner = SequenceRunner(["BAD-TASK", "started", "y", "moved", "committed"])
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: demo\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=1,
                    verbose=False,
                    tracker_backup=True,
                )

            self.assertEqual(rc, 0)
            self.assertIn("initial TASK-1", runner.prompts)
            self.assertNotIn("initial BAD-TASK", runner.prompts)
            self.assertNotIn("TASK-1", (work_dir / "TODO.md").read_text())
            self.assertIn("TASK-1", (work_dir / "DONE.md").read_text())

    def test_run_loop_runs_series_prompt_until_series_done(self) -> None:
        cfg = make_config(series={"enabled": True})
        runner = SequenceRunner(
            [
                "TASK-1",
                "started",
                "y",
                "moved",
                "committed",
                "n",
                "TASK-2",
                "started",
                "y",
                "moved",
                "committed",
                "y",
                "series-started",
                "n",
                "series-continued",
                "y",
            ]
        )

        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=2,
                    verbose=False,
                )

        self.assertEqual(rc, 0)
        self.assertEqual(
            runner.prompts,
            [
                "derive",
                "initial TASK-1",
                "is_done TASK-1",
                "move_to_done TASK-1",
                "commit TASK-1",
                "series_boundary TASK-1 1",
                "derive",
                "initial TASK-2",
                "is_done TASK-2",
                "move_to_done TASK-2",
                "commit TASK-2",
                "series_boundary TASK-2 2",
                "series_complete TASK-2 2",
                "series_is_done TASK-2",
                "series_keep_going TASK-2 1",
                "series_is_done TASK-2",
            ],
        )
        self.assertIn("Completed TODO series ending with: TASK-2", out.getvalue())
        self.assertIn("Reached --max-tasks=2", out.getvalue())

    def test_run_loop_resumes_series_keep_going_before_max_tasks_stop(self) -> None:
        cfg = make_config(series={"enabled": True})
        runner = SequenceRunner(["series-continued", "y"])

        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_loop(
                    cfg,
                    work_dir,
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=2,
                    verbose=False,
                    loop_state=LoopState(
                        current_task_id="TASK-2",
                        phase="series_keep_going",
                        work_turn_count=2,
                        completed_tasks=2,
                    ),
                )

        self.assertEqual(rc, 0)
        self.assertEqual(runner.prompts, ["series_keep_going TASK-2 2", "series_is_done TASK-2"])
        self.assertIn("Reached --max-tasks=2", out.getvalue())


if __name__ == "__main__":
    unittest.main()
