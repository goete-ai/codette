from __future__ import annotations

import unittest

from test_support import make_config

from codette.cli import apply_cli_overrides, parse_args


class CliModuleTests(unittest.TestCase):
    def test_parse_args_defaults(self) -> None:
        args = parse_args([])
        self.assertEqual(args.config, "codette.toml")
        self.assertEqual(args.work_dir, ".")
        self.assertEqual(args.max_tasks, 0)
        self.assertIsNone(args.checkpoint_file)
        self.assertFalse(args.no_checkpoint)
        self.assertIsNone(args.event_log_file)
        self.assertFalse(args.no_event_log)
        self.assertFalse(args.dry_run)
        self.assertFalse(args.tracker_backup)
        self.assertFalse(args.verbose)
        self.assertIsNone(args.account_name)
        self.assertFalse(args.best_account)
        self.assertFalse(args.fast)
        self.assertFalse(args.very_fast)
        self.assertIsNone(args.ui_color)
        self.assertIsNone(args.ui_transcript_file)
        self.assertFalse(args.no_ui_transcript)
        self.assertFalse(args.ui_expand_tool_output)

    def test_apply_cli_overrides_updates_codex_config(self) -> None:
        cfg = make_config()
        args = parse_args(
            [
                "--session-id",
                "sess-123",
                "--reasoning-effort",
                "low",
                "--mock-responses-file",
                "responses.txt",
                "--mock-log-file",
                "mock-log.jsonl",
                "--checkpoint-file",
                "state.json",
                "--event-log-file",
                "events.jsonl",
                "--ui-color",
                "always",
                "--ui-transcript-file",
                "ui.log",
                "--ui-expand-tool-output",
                "--ui-tool-output-head-lines",
                "11",
                "--ui-tool-output-tail-lines",
                "7",
            ]
        )
        apply_cli_overrides(cfg, args)

        self.assertTrue(cfg.codex.sticky_session)
        self.assertFalse(cfg.codex.resume_last_session)
        self.assertEqual(cfg.codex.initial_session_id, "sess-123")
        self.assertEqual(cfg.codex.model_reasoning_effort, "low")
        self.assertEqual(cfg.codex.mock_responses_file.name, "responses.txt")
        self.assertEqual(cfg.codex.mock_log_file.name, "mock-log.jsonl")
        self.assertTrue(cfg.checkpoint.enabled)
        self.assertEqual(cfg.checkpoint.file.name, "state.json")
        self.assertTrue(cfg.event_log.enabled)
        self.assertEqual(cfg.event_log.file.name, "events.jsonl")
        self.assertEqual(cfg.ui.color, "always")
        self.assertTrue(cfg.ui.transcript_enabled)
        self.assertEqual(cfg.ui.transcript_file.name, "ui.log")
        self.assertFalse(cfg.ui.fold_tool_output)
        self.assertEqual(cfg.ui.tool_output_head_lines, 11)
        self.assertEqual(cfg.ui.tool_output_tail_lines, 7)

    def test_apply_cli_overrides_can_disable_checkpoint(self) -> None:
        cfg = make_config()
        args = parse_args(["--no-checkpoint"])
        apply_cli_overrides(cfg, args)
        self.assertFalse(cfg.checkpoint.enabled)

    def test_parse_args_tracker_backup_flag(self) -> None:
        args = parse_args(["--tracker-backup"])
        self.assertTrue(args.tracker_backup)

    def test_account_selection_flags_update_codex_config(self) -> None:
        cfg = make_config()
        apply_cli_overrides(cfg, parse_args(["--account-name", " work "]))
        self.assertEqual(cfg.codex.account_name, "work")
        self.assertFalse(cfg.codex.best_account)

        cfg = make_config()
        apply_cli_overrides(cfg, parse_args(["--best-account"]))
        self.assertIsNone(cfg.codex.account_name)
        self.assertTrue(cfg.codex.best_account)

    def test_account_selection_flags_are_mutually_exclusive(self) -> None:
        with self.assertRaises(SystemExit):
            parse_args(["--account-name", "work", "--best-account"])

    def test_speed_flags_add_codex_service_tier_overrides(self) -> None:
        for flag, service_tier in (("--fast", "fast"), ("--very-fast", "ultrafast")):
            with self.subTest(flag=flag):
                cfg = make_config(codex={"extra_args": ["--ephemeral"]})
                args = parse_args([flag])
                apply_cli_overrides(cfg, args)

                self.assertEqual(
                    cfg.codex.extra_args,
                    ["--ephemeral", "-c", f'service_tier="{service_tier}"'],
                )

    def test_speed_flags_are_mutually_exclusive(self) -> None:
        with self.assertRaises(SystemExit):
            parse_args(["--fast", "--very-fast"])

    def test_apply_cli_overrides_can_disable_event_log(self) -> None:
        cfg = make_config()
        args = parse_args(["--no-event-log"])
        apply_cli_overrides(cfg, args)
        self.assertFalse(cfg.event_log.enabled)

    def test_apply_cli_overrides_can_disable_ui_transcript(self) -> None:
        cfg = make_config(ui={"transcript_enabled": True, "transcript_file": None})
        args = parse_args(["--no-ui-transcript"])
        apply_cli_overrides(cfg, args)
        self.assertFalse(cfg.ui.transcript_enabled)
        self.assertIsNone(cfg.ui.transcript_file)


if __name__ == "__main__":
    unittest.main()
