from __future__ import annotations

import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.burn_down import BurnDownError, SessionState, StopController, derive_task_id, process_task


class TaskFlowTests(unittest.TestCase):
    def test_derive_task_id_returns_none_for_none_token(self) -> None:
        cfg = make_config()
        state = SessionState()
        stop = StopController()

        with patch("codette.burn_down.run_codex", return_value="no_task") as run_mock:
            result = derive_task_id(cfg, Path("."), state, stop, verbose=False)

        self.assertIsNone(result)
        run_mock.assert_called_once()

    def test_derive_task_id_returns_trimmed_text(self) -> None:
        cfg = make_config()
        with patch("codette.burn_down.run_codex", return_value=" TASK-1  "):
            result = derive_task_id(cfg, Path("."), SessionState(), StopController(), verbose=False)
        self.assertEqual(result, "TASK-1")

    def test_process_task_happy_path(self) -> None:
        cfg = make_config()
        calls = []

        def fake_run(codex, work_dir, prompt, state, stop_controller, verbose):
            calls.append(prompt)
            responses = {
                "initial TASK-1": "working",
                "is_done TASK-1": "y",
                "move_to_done TASK-1": "ok",
                "commit TASK-1": "ok",
            }
            return responses[prompt]

        with patch("codette.burn_down.run_codex", side_effect=fake_run):
            process_task(cfg, Path("."), "TASK-1", SessionState(), StopController(), verbose=False)

        self.assertEqual(
            calls,
            ["initial TASK-1", "is_done TASK-1", "move_to_done TASK-1", "commit TASK-1"],
        )

    def test_process_task_with_wip_commit_every_turn(self) -> None:
        cfg = make_config(behavior={"wip_commit_every_n_turns": 1})
        calls = []
        responses = iter(["working", "n", "wip-ok", "continued", "y", "moved", "committed"])

        def fake_run(codex, work_dir, prompt, state, stop_controller, verbose):
            calls.append(prompt)
            return next(responses)

        with patch("codette.burn_down.run_codex", side_effect=fake_run):
            process_task(cfg, Path("."), "TASK-2", SessionState(), StopController(), verbose=False)

        self.assertEqual(
            calls,
            [
                "initial TASK-2",
                "is_done TASK-2",
                "wip TASK-2 1",
                "keep_going TASK-2",
                "is_done TASK-2",
                "move_to_done TASK-2",
                "commit TASK-2",
            ],
        )

    def test_process_task_raises_on_unexpected_is_done_answer(self) -> None:
        cfg = make_config()
        responses = iter(["working", "maybe"])  # initial then is_done

        def fake_run(codex, work_dir, prompt, state, stop_controller, verbose):
            return next(responses)

        with patch("codette.burn_down.run_codex", side_effect=fake_run):
            with self.assertRaises(BurnDownError):
                process_task(cfg, Path("."), "TASK-X", SessionState(), StopController(), verbose=False)

    def test_process_task_without_tests_path_uses_no_test_initial_prompt(self) -> None:
        cfg = make_config(prompts={"requires_tests": "requires_tests {task_id}", "initial_no_tests": "initial_no_tests {task_id}"})
        calls = []
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-3: no tests for this docs-only update\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            def fake_run(codex, work_dir, prompt, state, stop_controller, verbose):
                calls.append(prompt)
                responses = {
                    "requires_tests TASK-3": "n",
                    "initial_no_tests TASK-3": "working",
                    "is_done TASK-3": "y",
                    "move_to_done TASK-3": "ok",
                    "commit TASK-3": "ok",
                }
                return responses[prompt]

            with patch("codette.burn_down.run_codex", side_effect=fake_run):
                process_task(cfg, work_dir, "TASK-3", SessionState(), StopController(), verbose=False)

        self.assertEqual(
            calls,
            ["requires_tests TASK-3", "initial_no_tests TASK-3", "is_done TASK-3", "move_to_done TASK-3", "commit TASK-3"],
        )


if __name__ == "__main__":
    unittest.main()
