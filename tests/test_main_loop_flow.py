from __future__ import annotations

import io
import json
import subprocess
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

    def test_main_falls_back_to_local_task_when_initial_derive_reports_no_task(self) -> None:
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
                        "no_task",   # derive_task_id (incorrect)
                        "started",   # initial
                        "y",         # is_done
                        "moved",     # move_to_done
                        "committed", # commit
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
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir), "--max-tasks", "1"])

            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
            prompts = [event["prompt"] for event in events]
            self.assertEqual(
                prompts,
                [
                    "derive",
                    "initial TASK-1",
                    "is_done TASK-1",
                    "move_to_done TASK-1",
                    "commit TASK-1",
                ],
            )
            self.assertIn("Codex reported no_task but local TODO still has TASK-1", stderr.getvalue())
            self.assertIn("Completed task: TASK-1", stdout.getvalue())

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

    def test_main_tracker_backup_reconciles_todo_done_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: demo\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            responses_path = root / "responses.json"
            responses_path.write_text(
                json.dumps(
                    [
                        "NOT-IN-TODO",  # derive_task_id (intentionally wrong)
                        "started",      # initial
                        "y",            # is_done
                        "moved",        # move_to_done
                        "committed",    # commit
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
            with redirect_stdout(stdout):
                rc = main(
                    [
                        "--config",
                        str(config_path),
                        "--work-dir",
                        str(work_dir),
                        "--tracker-backup",
                        "--max-tasks",
                        "1",
                    ]
                )

            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
            prompts = [event["prompt"] for event in events]
            self.assertEqual(
                prompts,
                [
                    "derive",
                    "initial TASK-1",
                    "is_done TASK-1",
                    "move_to_done TASK-1",
                    "commit TASK-1",
                ],
            )
            self.assertNotIn("TASK-1", (work_dir / "TODO.md").read_text())
            self.assertIn("TASK-1", (work_dir / "DONE.md").read_text())

    def test_main_dry_run_does_not_invoke_codex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    """
                    [codex]
                    mock_responses_file = "missing-responses.json"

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
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir), "--dry-run"])

            self.assertEqual(rc, 0)
            self.assertIn("Dry-run mode", stdout.getvalue())
            self.assertIn("TASK-1", stdout.getvalue())

    def test_main_dry_run_fails_when_staged_files_are_out_of_scope(self) -> None:
        has_git = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False).returncode == 0
        if not has_git:
            self.skipTest("git is required for this test")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            outside_dir = root / "outside"
            work_dir.mkdir()
            outside_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            (outside_dir / "bad.txt").write_text("bad\n")

            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)
            subprocess.run(["git", "add", "outside/bad.txt"], cwd=str(root), check=True)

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
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir), "--dry-run"])

            self.assertEqual(rc, 1)
            self.assertIn("Out-of-scope staged files", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
