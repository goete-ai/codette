from __future__ import annotations

import io
import json
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from codette.burn_down import main


class EventLogFlowTests(unittest.TestCase):
    def test_event_log_records_structured_turns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            responses_path = root / "responses.json"
            responses_path.write_text(
                json.dumps(["TASK-1", "started", "n", "kept", "y", "moved", "committed", "no_task"])
            )
            event_log_path = root / "events.jsonl"
            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    f"""
                    [codex]
                    mock_responses_file = "{responses_path}"
                    mock_strict = true

                    [checkpoint]
                    enabled = false

                    [event_log]
                    enabled = true
                    file = "{event_log_path}"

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

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir)])
            self.assertEqual(rc, 0)

            events = [json.loads(line) for line in event_log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(len(events), 8)
            first = events[0]
            self.assertEqual(first["prompt_type"], "derive_task_id")
            self.assertEqual(first["task_id"], None)
            self.assertEqual(first["codex_command_mode"], "mock")
            self.assertEqual(first["response_classification"], "task_id")
            self.assertEqual(first["exit_status"], "ok")
            self.assertIsInstance(first["elapsed_ms"], int)
            self.assertIn("schema_version", first)
            self.assertIn("run_id", first)
            self.assertIn("timestamp_utc", first)

            is_done_events = [event for event in events if event["prompt_type"] == "is_done"]
            self.assertEqual([event["response_classification"] for event in is_done_events], ["no", "yes"])

    def test_event_log_captures_error_exit_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1\n")
            (work_dir / "DONE.md").write_text("# Done\n")

            responses_path = root / "responses.json"
            responses_path.write_text(json.dumps(["TASK-1"]))
            event_log_path = root / "events.jsonl"
            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    f"""
                    [codex]
                    mock_responses_file = "{responses_path}"
                    mock_strict = true

                    [checkpoint]
                    enabled = false

                    [event_log]
                    enabled = true
                    file = "{event_log_path}"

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

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = main(["--config", str(config_path), "--work-dir", str(work_dir)])
            self.assertEqual(rc, 1)

            events = [json.loads(line) for line in event_log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(events[-1]["prompt_type"], "initial")
            self.assertEqual(events[-1]["exit_status"], "error")
            self.assertEqual(events[-1]["response_classification"], "none")
            self.assertTrue(events[-1]["error"])


if __name__ == "__main__":
    unittest.main()
