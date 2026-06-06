from __future__ import annotations

import textwrap
import tempfile
import unittest
from pathlib import Path

from codette.burn_down import BurnDownError, ensure_baseline_files, load_config


class ConfigAndBaselineTests(unittest.TestCase):
    def test_load_config_reads_expected_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "burn_down.toml"
            cfg_path.write_text(
                textwrap.dedent(
                    """
                    [codex]
                    model = "gpt-5.3-codex"
                    model_reasoning_effort = "high"
                    sticky_session = true
                    initial_session_id = "sess-1"
                    output_mode = "text"
                    mock_responses_file = "fixtures/mock-responses.json"
                    mock_log_file = "logs/mock-log.jsonl"
                    mock_strict = false

                    [behavior]
                    max_keep_going = 7
                    wip_commit_every_n_turns = 3

                    [series]
                    enabled = true

                    [checkpoint]
                    enabled = true
                    file = "state/codette-checkpoint.json"

                    [event_log]
                    enabled = true
                    file = "logs/codette-events.jsonl"

                    [ui]
                    color = "always"
                    transcript_enabled = true
                    transcript_file = "logs/ui-transcript.log"
                    transcript_capture_mode = "full"
                    fold_tool_output = true
                    tool_output_head_lines = 12
                    tool_output_tail_lines = 6

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {task_id}"
                    is_done = "is_done {task_id}"
                    keep_going = "keep_going {task_id}"
                    move_to_done = "move {task_id}"
                    commit = "commit {task_id}"
                    series_boundary = "series_boundary {task_id} {completed_tasks}"
                    series_complete = "series_complete {task_id} {completed_tasks}"
                    series_is_done = "series_is_done {task_id}"
                    series_keep_going = "series_keep_going {task_id} {turn_count}"
                    """
                ).strip()
            )
            cfg = load_config(cfg_path)

            self.assertEqual(cfg.codex.model, "gpt-5.3-codex")
            self.assertEqual(cfg.codex.model_reasoning_effort, "high")
            self.assertTrue(cfg.codex.sticky_session)
            self.assertEqual(cfg.codex.initial_session_id, "sess-1")
            self.assertEqual(cfg.codex.output_mode, "text")
            self.assertEqual(cfg.codex.mock_responses_file, (Path(td) / "fixtures/mock-responses.json").resolve())
            self.assertEqual(cfg.codex.mock_log_file, (Path(td) / "logs/mock-log.jsonl").resolve())
            self.assertFalse(cfg.codex.mock_strict)
            self.assertEqual(cfg.behavior.max_keep_going, 7)
            self.assertEqual(cfg.behavior.wip_commit_every_n_turns, 3)
            self.assertTrue(cfg.series.enabled)
            self.assertIn("{turn_count}", cfg.prompts.wip_commit)
            self.assertIn("{completed_tasks}", cfg.prompts.series_boundary)
            self.assertIn("{completed_tasks}", cfg.prompts.series_complete)
            self.assertIn("{task_id}", cfg.prompts.series_is_done)
            self.assertIn("{turn_count}", cfg.prompts.series_keep_going)
            self.assertIn("{task_text}", cfg.prompts.requires_tests)
            self.assertIn("{task_id}", cfg.prompts.initial_no_tests)
            self.assertTrue(cfg.checkpoint.enabled)
            self.assertEqual(cfg.checkpoint.file, (Path(td) / "state/codette-checkpoint.json").resolve())
            self.assertTrue(cfg.event_log.enabled)
            self.assertEqual(cfg.event_log.file, (Path(td) / "logs/codette-events.jsonl").resolve())
            self.assertEqual(cfg.ui.color, "always")
            self.assertTrue(cfg.ui.transcript_enabled)
            self.assertEqual(cfg.ui.transcript_file, (Path(td) / "logs/ui-transcript.log").resolve())
            self.assertEqual(cfg.ui.transcript_capture_mode, "full")
            self.assertTrue(cfg.ui.fold_tool_output)
            self.assertEqual(cfg.ui.tool_output_head_lines, 12)
            self.assertEqual(cfg.ui.tool_output_tail_lines, 6)

    def test_load_config_rejects_conflicting_session_options(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "burn_down.toml"
            cfg_path.write_text(
                textwrap.dedent(
                    """
                    [codex]
                    sticky_session = true
                    initial_session_id = "sess-1"
                    resume_last_session = true

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {task_id}"
                    is_done = "is_done {task_id}"
                    keep_going = "keep_going {task_id}"
                    move_to_done = "move {task_id}"
                    commit = "commit {task_id}"
                    """
                ).strip()
            )
            with self.assertRaises(BurnDownError):
                load_config(cfg_path)

    def test_ensure_baseline_files_creates_done_and_requires_todo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "TODO.md").write_text("# TODO\n")
            ensure_baseline_files(work_dir)
            self.assertTrue((work_dir / "DONE.md").exists())

        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(BurnDownError):
                ensure_baseline_files(Path(td))

    def test_load_config_rejects_invalid_ui_values(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "burn_down.toml"
            cfg_path.write_text(
                textwrap.dedent(
                    """
                    [ui]
                    color = "wrong"

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {task_id}"
                    is_done = "is_done {task_id}"
                    keep_going = "keep_going {task_id}"
                    move_to_done = "move {task_id}"
                    commit = "commit {task_id}"
                    """
                ).strip()
            )
            with self.assertRaises(BurnDownError):
                load_config(cfg_path)

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "burn_down.toml"
            cfg_path.write_text(
                textwrap.dedent(
                    """
                    [ui]
                    transcript_capture_mode = "verbose"

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {task_id}"
                    is_done = "is_done {task_id}"
                    keep_going = "keep_going {task_id}"
                    move_to_done = "move {task_id}"
                    commit = "commit {task_id}"
                    """
                ).strip()
            )
            with self.assertRaises(BurnDownError):
                load_config(cfg_path)

if __name__ == "__main__":
    unittest.main()
