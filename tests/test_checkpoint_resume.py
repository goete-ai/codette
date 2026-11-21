from __future__ import annotations

import io
import json
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from codette.common import CodetteError
from codette.main import main
from codette.checkpoint import CheckpointStore, PersistedRunState



def assert_between_runs(test, checkpoint_path):
    """A finished run leaves a checkpoint that starts the next run at task selection, keeping the session."""
    ckpt = json.loads(checkpoint_path.read_text())
    test.assertEqual(
        (ckpt["phase"], ckpt["current_task_id"], ckpt["work_turn_count"], ckpt["completed_tasks"], ckpt["total_turns"]),
        ("derive_task_id", None, 1, 0, 0),
    )
    return ckpt

class CheckpointResumeTests(unittest.TestCase):
    def test_checkpoint_store_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state" / "checkpoint.json"
            store = CheckpointStore(state_path)
            persisted = PersistedRunState(
                current_task_id="TASK-9",
                phase="keep_going",
                work_turn_count=3,
                completed_tasks=1,
                total_turns=8,
                session_id="sess-123",
                consumed_initial_resume=True,
                mock_index=5,
            )
            store.save(persisted)
            loaded = store.load()
            assert loaded is not None
            self.assertEqual(loaded.current_task_id, "TASK-9")
            self.assertEqual(loaded.phase, "keep_going")
            self.assertEqual(loaded.work_turn_count, 3)
            self.assertEqual(loaded.completed_tasks, 1)
            self.assertEqual(loaded.total_turns, 8)
            self.assertEqual(loaded.session_id, "sess-123")
            self.assertTrue(loaded.consumed_initial_resume)
            self.assertEqual(loaded.mock_index, 5)

    def test_checkpoint_store_rejects_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "checkpoint.json"
            state_path.write_text("{invalid")
            store = CheckpointStore(state_path)
            with self.assertRaises(CodetteError):
                store.load()

    def test_main_resumes_from_checkpoint_after_interruption(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            responses_path = root / "responses.json"
            responses_path.write_text(json.dumps(["TASK-1", "started", "n"]))
            log_path = root / "mock-log.jsonl"
            checkpoint_path = root / "state" / "checkpoint.json"
            config_path = root / "codette.toml"
            config_path.write_text(
                textwrap.dedent(
                    f"""
                    [codex]
                    mock_responses_file = "{responses_path}"
                    mock_log_file = "{log_path}"
                    mock_strict = true

                    [checkpoint]
                    enabled = true
                    file = "{checkpoint_path}"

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

            first_stdout = io.StringIO()
            with redirect_stdout(first_stdout):
                first_rc = main(["--config", str(config_path), "--work-dir", str(work_dir)])
            self.assertEqual(first_rc, 1)
            self.assertTrue(checkpoint_path.exists())
            ckpt = json.loads(checkpoint_path.read_text())
            self.assertEqual(ckpt["current_task_id"], "TASK-1")
            self.assertEqual(ckpt["phase"], "keep_going")
            self.assertEqual(ckpt["work_turn_count"], 1)
            self.assertEqual(ckpt["mock_index"], 3)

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

            second_stdout = io.StringIO()
            with redirect_stdout(second_stdout):
                second_rc = main(["--config", str(config_path), "--work-dir", str(work_dir)])
            self.assertEqual(second_rc, 0)
            assert_between_runs(self, checkpoint_path)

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


if __name__ == "__main__":
    unittest.main()
