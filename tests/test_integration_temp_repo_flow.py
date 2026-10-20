from __future__ import annotations

import io
import json
import subprocess
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from codette.burn_down import main


def _has_git() -> bool:
    cmd = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
    return cmd.returncode == 0


def _write_config(
    root: Path,
    *,
    responses_path: Path,
    mock_log_path: Path,
    checkpoint_path: Path,
    event_log_path: Path,
) -> Path:
    config_path = root / "burn_down.toml"
    config_path.write_text(
        textwrap.dedent(
            f"""
            [codex]
            mock_responses_file = "{responses_path}"
            mock_log_file = "{mock_log_path}"
            mock_strict = true

            [checkpoint]
            enabled = true
            file = "{checkpoint_path}"

            [event_log]
            enabled = true
            file = "{event_log_path}"

            [behavior]
            max_keep_going = 6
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
    return config_path


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)


@unittest.skipUnless(_has_git(), "git is required for temp-repo integration tests")

def assert_between_runs(test, checkpoint_path):
    """A finished run leaves a checkpoint that starts the next run at task selection, keeping the session."""
    ckpt = json.loads(checkpoint_path.read_text())
    test.assertEqual(
        (ckpt["phase"], ckpt["current_task_id"], ckpt["work_turn_count"], ckpt["completed_tasks"], ckpt["total_turns"]),
        ("derive_task_id", None, 1, 0, 0),
    )
    return ckpt

class TempRepoIntegrationFlowTests(unittest.TestCase):
    def test_end_to_end_with_tracker_backup_in_temp_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: first\n- [ ] TASK-2: second\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            (work_dir / "in_scope.txt").write_text("staged\n")

            _init_git_repo(root)
            subprocess.run(["git", "add", "work/in_scope.txt"], cwd=str(root), check=True)

            responses_path = root / "responses.json"
            responses_path.write_text(json.dumps(["WRONG-ID", "started", "y", "moved", "committed"]))
            log_path = root / "mock-log.jsonl"
            checkpoint_path = root / "state" / "checkpoint.json"
            event_log_path = root / "state" / "events.jsonl"
            config_path = _write_config(
                root,
                responses_path=responses_path,
                mock_log_path=log_path,
                checkpoint_path=checkpoint_path,
                event_log_path=event_log_path,
            )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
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
            self.assertIn("Completed task: TASK-1", stdout.getvalue())
            assert_between_runs(self, checkpoint_path)

            prompts = [json.loads(line)["prompt"] for line in log_path.read_text().splitlines() if line.strip()]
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

            events = [json.loads(line) for line in event_log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(len(events), 5)
            self.assertEqual([e["prompt_type"] for e in events], ["derive_task_id", "initial", "is_done", "move_to_done", "commit"])
            self.assertTrue(all(e["exit_status"] == "ok" for e in events))

            todo_text = (work_dir / "TODO.md").read_text()
            done_text = (work_dir / "DONE.md").read_text()
            self.assertNotIn("TASK-1", todo_text)
            self.assertIn("TASK-2", todo_text)
            self.assertIn("- TASK-1: first", done_text)

    def test_single_todo_is_completed_moved_and_loop_stops_on_no_task(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: create a new text file named foo\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            (work_dir / "foo.txt").write_text("hello\n")

            _init_git_repo(root)
            subprocess.run(["git", "add", "work/foo.txt"], cwd=str(root), check=True)

            responses_path = root / "responses.json"
            responses_path.write_text(json.dumps(["TASK-1", "created foo", "y", "moved", "committed", "no_task"]))
            log_path = root / "mock-log.jsonl"
            checkpoint_path = root / "state" / "checkpoint.json"
            event_log_path = root / "state" / "events.jsonl"
            config_path = _write_config(
                root,
                responses_path=responses_path,
                mock_log_path=log_path,
                checkpoint_path=checkpoint_path,
                event_log_path=event_log_path,
            )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = main(
                    [
                        "--config",
                        str(config_path),
                        "--work-dir",
                        str(work_dir),
                        "--tracker-backup",
                    ]
                )

            self.assertEqual(rc, 0)
            self.assertIn("Completed task: TASK-1", stdout.getvalue())
            self.assertIn("No remaining TODO tasks reported by Codex; stopping.", stdout.getvalue())
            self.assertIn("Tasks completed: 1", stdout.getvalue())
            assert_between_runs(self, checkpoint_path)

            prompts = [json.loads(line)["prompt"] for line in log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(
                prompts,
                [
                    "derive",
                    "initial TASK-1",
                    "is_done TASK-1",
                    "move_to_done TASK-1",
                    "commit TASK-1",
                    "derive",
                ],
            )

            events = [json.loads(line) for line in event_log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(len(events), 6)
            self.assertEqual(
                [e["prompt_type"] for e in events],
                ["derive_task_id", "initial", "is_done", "move_to_done", "commit", "derive_task_id"],
            )

            todo_text = (work_dir / "TODO.md").read_text()
            done_text = (work_dir / "DONE.md").read_text()
            self.assertNotIn("TASK-1", todo_text)
            self.assertIn("- TASK-1: create a new text file named foo", done_text)

    def test_commit_scope_guardrail_blocks_out_of_scope_staged_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            outside_dir = root / "outside"
            work_dir.mkdir()
            outside_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            (outside_dir / "bad.txt").write_text("bad\n")

            _init_git_repo(root)
            subprocess.run(["git", "add", "outside/bad.txt"], cwd=str(root), check=True)

            responses_path = root / "responses.json"
            responses_path.write_text(json.dumps(["TASK-1", "started", "y", "moved", "committed"]))
            log_path = root / "mock-log.jsonl"
            checkpoint_path = root / "state" / "checkpoint.json"
            event_log_path = root / "state" / "events.jsonl"
            config_path = _write_config(
                root,
                responses_path=responses_path,
                mock_log_path=log_path,
                checkpoint_path=checkpoint_path,
                event_log_path=event_log_path,
            )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir)])

            self.assertEqual(rc, 1)
            self.assertIn("staged files outside --work-dir", stderr.getvalue())
            self.assertFalse(log_path.exists())
            self.assertIn("TASK-1", (work_dir / "TODO.md").read_text())

    def test_resume_semantics_continue_from_checkpoint_phase_in_temp_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: resume\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            (work_dir / "in_scope.txt").write_text("staged\n")

            _init_git_repo(root)
            subprocess.run(["git", "add", "work/in_scope.txt"], cwd=str(root), check=True)

            responses_path = root / "responses.json"
            responses_path.write_text(json.dumps(["TASK-1", "started", "n"]))
            log_path = root / "mock-log.jsonl"
            checkpoint_path = root / "state" / "checkpoint.json"
            event_log_path = root / "state" / "events.jsonl"
            config_path = _write_config(
                root,
                responses_path=responses_path,
                mock_log_path=log_path,
                checkpoint_path=checkpoint_path,
                event_log_path=event_log_path,
            )

            first_stdout = io.StringIO()
            first_stderr = io.StringIO()
            with redirect_stdout(first_stdout), redirect_stderr(first_stderr):
                first_rc = main(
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

            self.assertEqual(first_rc, 1)
            ckpt = json.loads(checkpoint_path.read_text())
            self.assertEqual(ckpt["phase"], "keep_going")
            self.assertEqual(ckpt["current_task_id"], "TASK-1")
            self.assertEqual(ckpt["mock_index"], 3)

            responses_path.write_text(
                json.dumps(
                    [
                        "TASK-1",    # already consumed at index 0
                        "started",   # already consumed at index 1
                        "n",         # already consumed at index 2
                        "kept",      # keep_going
                        "y",         # is_done
                        "moved",     # move_to_done
                        "committed", # commit
                    ]
                )
            )

            second_stdout = io.StringIO()
            second_stderr = io.StringIO()
            with redirect_stdout(second_stdout), redirect_stderr(second_stderr):
                second_rc = main(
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

            self.assertEqual(second_rc, 0)
            assert_between_runs(self, checkpoint_path)
            self.assertIn("Completed task: TASK-1", second_stdout.getvalue())
            self.assertNotIn("TASK-1", (work_dir / "TODO.md").read_text())
            self.assertIn("TASK-1", (work_dir / "DONE.md").read_text())

            prompts = [json.loads(line)["prompt"] for line in log_path.read_text().splitlines() if line.strip()]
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
                ],
            )

    def test_resume_commit_phase_still_enforces_guardrail_before_commit_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            outside_dir = root / "outside"
            work_dir.mkdir()
            outside_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: commit-guard\n")
            (work_dir / "DONE.md").write_text("# Done\n")
            (work_dir / "in_scope.txt").write_text("staged\n")

            _init_git_repo(root)
            subprocess.run(["git", "add", "work/in_scope.txt"], cwd=str(root), check=True)

            responses_path = root / "responses.json"
            responses_path.write_text(json.dumps(["TASK-1", "started", "y", "moved"]))
            log_path = root / "mock-log.jsonl"
            checkpoint_path = root / "state" / "checkpoint.json"
            event_log_path = root / "state" / "events.jsonl"
            config_path = _write_config(
                root,
                responses_path=responses_path,
                mock_log_path=log_path,
                checkpoint_path=checkpoint_path,
                event_log_path=event_log_path,
            )

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                first_rc = main(["--config", str(config_path), "--work-dir", str(work_dir), "--tracker-backup"])
            self.assertEqual(first_rc, 1)
            ckpt = json.loads(checkpoint_path.read_text())
            self.assertEqual(ckpt["phase"], "commit")
            self.assertEqual(ckpt["mock_index"], 4)

            (outside_dir / "bad.txt").write_text("bad\n")
            subprocess.run(["git", "add", "outside/bad.txt"], cwd=str(root), check=True)

            responses_path.write_text(json.dumps(["TASK-1", "started", "y", "moved", "committed"]))
            second_stdout = io.StringIO()
            second_stderr = io.StringIO()
            with redirect_stdout(second_stdout), redirect_stderr(second_stderr):
                second_rc = main(["--config", str(config_path), "--work-dir", str(work_dir), "--tracker-backup"])

            self.assertEqual(second_rc, 1)
            self.assertIn("staged files outside --work-dir", second_stderr.getvalue())
            prompts = [json.loads(line)["prompt"] for line in log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(
                prompts,
                [
                    "derive",
                    "initial TASK-1",
                    "is_done TASK-1",
                    "move_to_done TASK-1",
                ],
            )
            ckpt_after = json.loads(checkpoint_path.read_text())
            self.assertEqual(ckpt_after["phase"], "commit")


if __name__ == "__main__":
    unittest.main()
