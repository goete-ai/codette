from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.codex_runner import MockCodexRunner, SessionState, SubprocessCodexRunner, make_codex_runner
from codette.common import CodetteError, StopController


def run_codex(codex, work_dir, prompt, state, stop_controller, verbose):
    return make_codex_runner(codex).run(codex, work_dir, prompt, state, stop_controller, verbose)


class MockInvocationTests(unittest.TestCase):
    def test_make_codex_runner_returns_mock_runner_when_mock_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            responses_path = Path(td) / "responses.json"
            responses_path.write_text(json.dumps(["ok"]))
            cfg = make_config(codex={"mock_responses_file": responses_path})
            runner = make_codex_runner(cfg.codex)
            self.assertIsInstance(runner, MockCodexRunner)

    def test_make_codex_runner_returns_subprocess_runner_without_mock(self) -> None:
        cfg = make_config()
        runner = make_codex_runner(cfg.codex)
        self.assertIsInstance(runner, SubprocessCodexRunner)

    def test_run_codex_uses_mock_sequence_without_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            responses_path = Path(td) / "responses.json"
            responses_path.write_text(json.dumps({"responses": ["alpha", "beta"]}))
            cfg = make_config(codex={"mock_responses_file": responses_path})
            state = SessionState()

            with patch("subprocess.Popen", side_effect=AssertionError("subprocess should not run")):
                first = run_codex(cfg.codex, Path(td), "p1", state, StopController(), verbose=False)
                second = run_codex(cfg.codex, Path(td), "p2", state, StopController(), verbose=False)

            self.assertEqual(first, "alpha")
            self.assertEqual(second, "beta")

    def test_mock_exhaustion_raises_in_strict_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            responses_path = Path(td) / "responses.txt"
            responses_path.write_text("only-one\n")
            cfg = make_config(codex={"mock_responses_file": responses_path, "mock_strict": True})
            state = SessionState()

            one = run_codex(cfg.codex, Path(td), "p1", state, StopController(), verbose=False)
            self.assertEqual(one, "only-one")
            with self.assertRaises(CodetteError):
                run_codex(cfg.codex, Path(td), "p2", state, StopController(), verbose=False)

    def test_mock_exhaustion_reuses_last_when_not_strict(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            responses_path = Path(td) / "responses.txt"
            responses_path.write_text("only-one\n")
            cfg = make_config(codex={"mock_responses_file": responses_path, "mock_strict": False})
            state = SessionState()

            one = run_codex(cfg.codex, Path(td), "p1", state, StopController(), verbose=False)
            two = run_codex(cfg.codex, Path(td), "p2", state, StopController(), verbose=False)
            self.assertEqual(one, "only-one")
            self.assertEqual(two, "only-one")

    def test_mock_log_file_records_prompt_and_response(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            responses_path = Path(td) / "responses.json"
            responses_path.write_text(json.dumps(["r1", "r2"]))
            log_path = Path(td) / "mock-log.jsonl"
            cfg = make_config(codex={"mock_responses_file": responses_path, "mock_log_file": log_path})
            state = SessionState()

            run_codex(cfg.codex, Path(td), "prompt-one", state, StopController(), verbose=False)
            run_codex(cfg.codex, Path(td), "prompt-two", state, StopController(), verbose=False)

            lines = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
            self.assertEqual(lines[0]["mock_index"], 0)
            self.assertEqual(lines[0]["prompt"], "prompt-one")
            self.assertEqual(lines[0]["response"], "r1")
            self.assertEqual(lines[1]["mock_index"], 1)
            self.assertEqual(lines[1]["prompt"], "prompt-two")
            self.assertEqual(lines[1]["response"], "r2")


if __name__ == "__main__":
    unittest.main()
