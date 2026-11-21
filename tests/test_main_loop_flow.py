from __future__ import annotations

import io
import json
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codette.burn_down import main


class MainLoopFlowTests(unittest.TestCase):
    def test_main_uses_run_loop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    """
                    [codex]

                    [behavior]
                    max_keep_going = 3
                    stop_on_task_error = true
                    wip_commit_every_n_turns = 0
                    yes_values = ["y", "yes"]
                    no_values = ["n", "no"]
                    none_values = ["", "none", "null", "no_task"]

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {task_id}"
                    is_done = "is_done {task_id}"
                    keep_going = "keep_going {task_id}"
                    move_to_done = "move_to_done {task_id}"
                    commit = "commit {task_id}"
                    """
                ).strip()
            )

            with patch("codette.burn_down.run_loop", return_value=9) as run_loop_mock:
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir)])

            self.assertEqual(rc, 9)
            run_loop_mock.assert_called_once()
            self.assertEqual(run_loop_mock.call_args.args[0].codex.output_mode, "json")

    def test_main_prompt_sequence_matches_codex_responses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            responses_path = root / "responses.json"
            responses_path.write_text(
                json.dumps(
                    [
                        "TASK-1",    # derive_task_id
                        "started",   # initial
                        "n",         # is_done
                        "kept",      # keep_going
                        "y",         # is_done
                        "moved",     # move_to_done
                        "committed", # commit
                        "no_task",   # derive_task_id
                    ]
                )
            )
            log_path = root / "mock-log.jsonl"
            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    f"""
                    [codex]
                    mock_responses_file = "{responses_path}"
                    mock_log_file = "{log_path}"
                    mock_strict = true

                    [behavior]
                    max_keep_going = 5
                    stop_on_task_error = true
                    wip_commit_every_n_turns = 0
                    yes_values = ["y", "yes"]
                    no_values = ["n", "no"]
                    none_values = ["", "none", "null", "no_task"]

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {{task_id}}"
                    is_done = "is_done {{task_id}}"
                    keep_going = "keep_going {{task_id}}"
                    move_to_done = "move_to_done {{task_id}}"
                    commit = "commit {{task_id}}"
                    wip_commit = "wip {{task_id}} {{turn_count}}"
                    """
                ).strip()
            )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir)])

            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
            prompts = [event["prompt"] for event in events]
            self.assertEqual(
                prompts,
                [
                    "derive",
                    "initial TASK-1",
                    "is_done TASK-1",
                    "keep_going TASK-1",
                    "is_done TASK-1",
                    "move_to_done TASK-1",
                    "commit TASK-1",
                    "derive",
                ],
            )
            self.assertIn("Completed task: TASK-1", stdout.getvalue())
            self.assertIn("Tasks completed: 1", stdout.getvalue())

    def test_main_cli_mock_overrides_work_without_config_mock_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            responses_path = root / "responses.txt"
            responses_path.write_text("no_task\n")
            log_path = root / "mock-log.jsonl"
            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    """
                    [codex]

                    [behavior]
                    max_keep_going = 3
                    stop_on_task_error = true
                    wip_commit_every_n_turns = 0
                    yes_values = ["y", "yes"]
                    no_values = ["n", "no"]
                    none_values = ["", "none", "null", "no_task"]

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {task_id}"
                    is_done = "is_done {task_id}"
                    keep_going = "keep_going {task_id}"
                    move_to_done = "move_to_done {task_id}"
                    commit = "commit {task_id}"
                    """
                ).strip()
            )

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = main(
                    [
                        "--config",
                        str(config_path),
                        "--work-dir",
                        str(work_dir),
                        "--mock-responses-file",
                        str(responses_path),
                        "--mock-log-file",
                        str(log_path),
                    ]
                )

            self.assertEqual(rc, 0)
            self.assertTrue(log_path.exists())
            event = json.loads(log_path.read_text().splitlines()[0])
            self.assertEqual(event["prompt"], "derive")
            self.assertEqual(event["response"], "no_task")
            self.assertIn("No remaining TODO tasks reported by Codex", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
