from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_claude_runner import FakeClaude, run_turn
from test_support import make_config

from codette.codex_runner import (
    SessionState,
    SubprocessCodexRunner,
    _ModelCapacityError,
    summarize_failure_output,
)
from codette.common import CodetteError, StopController
from codette.config import ClaudeConfig

# The failure seen on a test host, preceded by a large volume of ordinary events.
NOISE = [json.dumps({"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "x" * 4000}})]
REMOTE_FAILURE = [
    '{"type":"error","message":"Reconnecting... 1/2 (Connection failed: error sending request)"}',
    '{"type":"error","message":"Reconnecting... 2/2 (Connection failed: error sending request)"}',
    '{"type":"error","message":"Error running remote compact task: Connection failed: error sending request"}',
]


def run_codex_lines(lines: list[str], return_code: int = 1) -> CodetteError:
    def spawn(cmd, **kwargs):
        process = MagicMock()
        process.__enter__.return_value = process
        process.wait.return_value = return_code
        process.stdout = iter(line + "\n" for line in lines)
        return process

    cfg = make_config()
    with (
        patch("codette.codex_runner.resolve_codex_account", return_value=None),
        patch("codette.codex_runner.subprocess.Popen", side_effect=spawn),
        redirect_stdout(io.StringIO()),
        redirect_stderr(io.StringIO()),
    ):
        try:
            # A single attempt: transient errors would otherwise be retried indefinitely.
            SubprocessCodexRunner()._run_once(cfg.codex, Path("."), "p", SessionState(), StopController(), False)
        except CodetteError as exc:
            return exc
    raise AssertionError("codex run did not fail")


def saved_output(message: str) -> Path:
    match = re.search(r"\nFull output: (\S+)$", message)
    if match is None:
        raise AssertionError(f"no saved output in {message!r}")
    return Path(match.group(1))


class SummarizeFailureOutputTests(unittest.TestCase):
    def test_keeps_last_distinct_messages(self) -> None:
        messages = [f"error {i}" for i in range(8)] + ["error 7", "  final\n  error  "]
        self.assertEqual(
            summarize_failure_output(messages, "ignored"),
            "error 4\nerror 5\nerror 6\nerror 7\nfinal error",
        )

    def test_falls_back_to_last_output_lines(self) -> None:
        tail = "\n".join(f"line {i}" for i in range(10)) + "\n\n"
        self.assertEqual(summarize_failure_output([], tail), "line 5\nline 6\nline 7\nline 8\nline 9")
        self.assertEqual(summarize_failure_output([""], ""), "unknown error")

    def test_truncates_long_lines_and_total(self) -> None:
        summary = summarize_failure_output(["a" * 10_000] * 1 + [f"{i}" * 600 for i in range(1, 5)], "")
        self.assertLessEqual(len(summary), 2003)
        self.assertTrue(all(len(line) <= 503 for line in summary.splitlines()))


class CodexFailureOutputTests(unittest.TestCase):
    def test_remote_connection_failure_is_short_and_retryable(self) -> None:
        with patch("codette.codex_runner.save_failure_output") as save:
            exc = run_codex_lines(NOISE * 250 + REMOTE_FAILURE)
        save.assert_not_called()
        self.assertIsInstance(exc, _ModelCapacityError)
        message = str(exc)
        self.assertLess(len(message), 1000, message)
        self.assertTrue(message.startswith("codex exec failed (1): Reconnecting... 1/2"), message)
        self.assertIn("Error running remote compact task: Connection failed: error sending request", message)
        self.assertNotIn("aggregated_output", message)

    def test_fatal_failure_is_short_with_full_output_saved(self) -> None:
        fatal = '{"type":"turn.failed","error":{"message":"Unauthorized: invalid token"}}'
        exc = run_codex_lines(NOISE * 250 + [fatal])
        self.assertNotIsInstance(exc, _ModelCapacityError)
        message = str(exc)
        path = saved_output(message)
        try:
            self.assertLess(len(message), 1000, message)
            self.assertTrue(message.startswith("codex exec failed (1): Unauthorized: invalid token\nFull output: "))
            saved = path.read_text()
            self.assertIn("aggregated_output", saved)
            self.assertTrue(saved.rstrip().endswith(fatal))
        finally:
            path.unlink(missing_ok=True)

    def test_plain_text_failure_uses_last_lines(self) -> None:
        exc = run_codex_lines([f"noise {i}" for i in range(100)] + ["fatal: something broke"])
        path = saved_output(str(exc))
        path.unlink(missing_ok=True)
        self.assertIn("noise 99\nfatal: something broke", str(exc))
        self.assertNotIn("noise 95", str(exc))

    def test_retried_capacity_failure_saves_no_file(self) -> None:
        lines = NOISE * 10 + ['{"type":"turn.failed","error":{"message":"Selected model is at capacity."}}']
        with patch("codette.codex_runner.save_failure_output") as save:
            exc = run_codex_lines(lines)
        save.assert_not_called()
        self.assertIn("Selected model is at capacity.", str(exc))
        self.assertNotIn("aggregated_output", str(exc))


class ClaudeFailureOutputTests(unittest.TestCase):
    def test_claude_failure_without_result_is_short(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            binary = root / "claude"
            binary.write_text(
                "#!/bin/sh\nfor i in $(seq 1 3000); do echo \"stderr noise line $i padding padding\"; done\n"
                "echo 'Error: final failure'\nexit 3\n"
            )
            binary.chmod(0o755)
            with self.assertRaises(CodetteError) as caught:
                run_turn(ClaudeConfig(binary=str(binary)), root, "p", SessionState())
        message = str(caught.exception)
        path = saved_output(message)
        try:
            self.assertLess(len(message), 1000, message)
            self.assertIn("claude -p failed (3): stderr noise line 2997", message)
            self.assertTrue(message.split("\nFull output:")[0].endswith("Error: final failure"))
            self.assertIn("stderr noise line 1 padding", path.read_text())
        finally:
            path.unlink(missing_ok=True)

    def test_claude_result_error_stays_concise(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with FakeClaude(root, [{"error": "model_not_found", "status": 404, "text": "bad model " * 200}]) as fake:
                with self.assertRaises(CodetteError) as caught:
                    run_turn(ClaudeConfig(binary=str(fake.binary)), root, "p", SessionState())
        message = str(caught.exception)
        saved_output(message).unlink(missing_ok=True)
        self.assertLess(len(message.split("\nFull output:")[0]), 600)


if __name__ == "__main__":
    unittest.main()
