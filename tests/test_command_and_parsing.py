from __future__ import annotations

from pathlib import Path
import unittest

from test_support import make_config

from codette.parsing import answer_text, answer_token
from codette.codex_runner import SessionState, build_codex_command
from codette.parsing import (
    normalize_single_token,
    parse_codex_json_output,
    parse_final_message_from_json_output,
    parse_final_message_from_text_output,
    parse_session_id_from_text_output,
)


class CommandAndParsingTests(unittest.TestCase):
    def test_non_resume_command_places_output_last_message_before_prompt(self) -> None:
        cfg = make_config(
            codex={
                "model": "gpt-5.3-codex",
                "model_reasoning_effort": "low",
                "extra_args": ["-c", 'service_tier="fast"'],
            }
        )
        cmd = build_codex_command(
            cfg.codex,
            Path("/repo/work"),
            "hello",
            SessionState(),
            Path("/tmp/codette_last_msg_abcd.txt"),
        )

        self.assertEqual(cmd[0:3], ["codex", "exec", "--output-last-message"])
        self.assertIn("-C", cmd)
        self.assertIn("/repo/work", cmd)
        self.assertIn("--json", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("gpt-5.3-codex", cmd)
        self.assertIn('model_reasoning_effort="low"', cmd)
        service_tier_index = cmd.index('service_tier="fast"')
        self.assertEqual(
            cmd[service_tier_index - 1 : service_tier_index + 1],
            ["-c", 'service_tier="fast"'],
        )
        self.assertEqual(cmd[-1], "hello")

    def test_resume_command_uses_exec_level_output_last_message(self) -> None:
        cfg = make_config(
            codex={
                "sticky_session": True,
                "initial_session_id": "1234",
                "dangerously_bypass_approvals_and_sandbox": True,
                "output_mode": "text",
                "extra_args": ["-c", 'service_tier="ultrafast"'],
            }
        )
        cmd = build_codex_command(
            cfg.codex,
            Path("/repo/work"),
            "followup",
            SessionState(),
            Path("/tmp/msg.txt"),
        )

        self.assertEqual(cmd[:4], ["codex", "exec", "--output-last-message", "/tmp/msg.txt"])
        self.assertIn("resume", cmd)
        self.assertIn("--json", cmd)
        self.assertIn("1234", cmd)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cmd)
        service_tier_index = cmd.index('service_tier="ultrafast"')
        self.assertEqual(
            cmd[service_tier_index - 1 : service_tier_index + 1],
            ["-c", 'service_tier="ultrafast"'],
        )
        self.assertNotIn("-C", cmd)
        self.assertEqual(cmd[-1], "followup")

    def test_resume_uses_last_when_requested(self) -> None:
        cfg = make_config(codex={"sticky_session": True, "resume_last_session": True})
        cmd = build_codex_command(
            cfg.codex,
            Path("/repo/work"),
            "prompt",
            SessionState(),
            Path("/tmp/msg.txt"),
        )
        self.assertIn("resume", cmd)
        self.assertIn("--last", cmd)

    def test_parsers_extract_expected_values(self) -> None:
        json_out = "\n".join(
            [
                '{"type":"thread.started","thread_id":"abc"}',
                '{"type":"item.completed","item":{"type":"command_execution","aggregated_output":"diff --git a/x b/x"}}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"first"}}',
                '{"type":"item.completed","item":{"type":"agent_message","text":"second"}}',
            ]
        )
        self.assertEqual(parse_codex_json_output(json_out), "abc")
        self.assertEqual(parse_final_message_from_json_output(json_out), "second")

        text_out = """OpenAI Codex\nsession id: sess-1\ncodex\nfirst\ntokens used\n10\ncodex\nsecond\n"""
        self.assertEqual(parse_session_id_from_text_output(text_out), "sess-1")
        self.assertEqual(parse_final_message_from_text_output(text_out), "second")

    def test_answer_token_reads_an_answer_after_an_explanation(self) -> None:
        explained = (
            "The consumer-contract clause is satisfied by evidence already in the final batch: "
            "no retest is required to answer this prompt.\n\ny"
        )
        for message, expected in (
            (explained, "y"),
            ("No retest is needed; the gates are green.\n\n`y`", "y"),
            ("Yes, mostly.\n\nn.", "n"),
            ("y", "y"),
            ("`Y.`", "y"),
            ("n\n\nThe remaining work is the wire test.", "n"),
            ("y - all gates pass", "y"),
            # A token the runner must reject reaches it, rather than an incidental first "No".
            ("No implementation can continue without the device.\n\nblocked", "blocked"),
            ("Nothing is left.\n\nno_task", "no_task"),
            ("", ""),
        ):
            with self.subTest(message=message):
                self.assertEqual(answer_token(message), expected)

    def test_answer_text_keeps_the_answer_line_as_written(self) -> None:
        self.assertEqual(answer_text("Next is the codec task.\n\n`06.522`"), "06.522")
        self.assertEqual(answer_text("  06.522  "), "06.522")
        self.assertEqual(answer_text("06.522\nbecause it is ready next"), "06.522\nbecause it is ready next")

    def test_normalize_single_token(self) -> None:
        self.assertEqual(normalize_single_token("`Y.`"), "y")
        self.assertEqual(normalize_single_token(" no\nextra"), "no")


if __name__ == "__main__":
    unittest.main()
