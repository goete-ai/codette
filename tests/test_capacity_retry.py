from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_support import make_config

from codette.account_selection import AccountResolution
from codette.codex_runner import (
    SessionState,
    SubprocessCodexRunner,
    _ModelCapacityError,
    _codex_failure_kind,
    _wait_for_capacity_retry,
)
from codette.common import CodetteError, StopAfterTurn, StopController
from codette.config import load_config


class CapacityRetryTests(unittest.TestCase):
    def test_transient_messages_and_safety_rejections(self) -> None:
        cases = (
            ("SERVER IS OVERLOADED. Try later.", "capacity"),
            ("Service temporarily unavailable", "capacity"),
            ("Unauthorized", "other"),
            ("This content was flagged for possible cybersecurity risk. Server is overloaded.", "capacity"),
        )
        for message, expected in cases:
            with self.subTest(message=message):
                self.assertEqual(_codex_failure_kind(json.dumps({
                    "type": "turn.failed", "error": {"message": message},
                })), expected)

    def test_real_runner_keeps_account_and_resumes_after_capacity_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(codex={"best_account": True, "sticky_session": True})
            state = SessionState()
            count = 0

            def spawn(cmd, **kwargs):
                nonlocal count
                count += 1
                process = MagicMock()
                process.__enter__.return_value = process
                process.wait.return_value = 1 if count == 1 else 0
                process.stdout = iter(
                    [
                        '{"type":"thread.started","thread_id":"capacity-thread"}\n',
                        '{"type":"turn.failed","error":{"message":"Selected model is at capacity. '
                        'Please try a different model."}}\n'
                        if count == 1
                        else "",
                    ]
                )
                Path(cmd[cmd.index("--output-last-message") + 1]).write_text("done")
                return process

            with (
                patch(
                    "codette.codex_runner.resolve_codex_account",
                    side_effect=[
                        AccountResolution(root / "a"),
                        AccountResolution(root / "b"),
                    ],
                ) as resolve,
                patch("codette.codex_runner.subprocess.Popen", side_effect=spawn) as popen,
                patch("codette.codex_runner._wait_for_capacity_retry") as wait,
                redirect_stderr(io.StringIO()),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(
                    SubprocessCodexRunner().run(
                        cfg.codex,
                        root,
                        "original prompt",
                        state,
                        StopController(),
                        False,
                    ),
                    "done",
                )
                self.assertEqual(resolve.call_count, 1)
                self.assertEqual(
                    [call.kwargs["env"]["CODEX_HOME"] for call in popen.call_args_list],
                    [str(root / "a"), str(root / "a")],
                )
                self.assertEqual(wait.call_count, 1)
                self.assertIn("resume", popen.call_args.args[0])
                self.assertIn("capacity-thread", popen.call_args.args[0])
                self.assertIn("original prompt", popen.call_args.args[0])

    def test_backoff_caps_and_resets_after_success(self) -> None:
        cfg = make_config()
        runner = SubprocessCodexRunner()
        with (
            patch.object(
                runner,
                "_run_once",
                side_effect=[_ModelCapacityError("capacity")] * 7
                + ["done"]
                + [_ModelCapacityError("capacity"), "done"],
            ),
            patch("codette.codex_runner.random.uniform", side_effect=lambda low, high: low) as jitter,
            patch("codette.codex_runner._wait_for_capacity_retry"),
            redirect_stderr(io.StringIO()),
        ):
            for _ in range(2):
                self.assertEqual(
                    runner.run(
                        cfg.codex,
                        Path.cwd(),
                        "prompt",
                        SessionState(),
                        StopController(),
                        False,
                    ),
                    "done",
                )
        self.assertEqual(
            [c.args for c in jitter.call_args_list],
            [(5, 10), (10, 20), (20, 40), (40, 80), (60, 120), (60, 120), (60, 120), (5, 10)],
        )

    def test_retry_window_and_disabled_retries(self) -> None:
        for budget in (0, 3):
            with self.subTest(budget=budget):
                cfg = make_config(codex={"capacity_retry_seconds": budget})
                with (
                    patch.object(
                        SubprocessCodexRunner, "_run_once", side_effect=_ModelCapacityError("capacity")
                    ) as run,
                    patch("codette.codex_runner.time.monotonic", side_effect=[100, 103]),
                    patch("codette.codex_runner._wait_for_capacity_retry") as wait,
                    redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(CodetteError):
                        SubprocessCodexRunner().run(
                            cfg.codex,
                            Path.cwd(),
                            "prompt",
                            SessionState(),
                            StopController(),
                            False,
                        )
                    run.assert_called_once()
                    if budget:
                        self.assertEqual(wait.call_args.args[0], 3)
                    else:
                        wait.assert_not_called()

    def test_wait_is_interruptible(self) -> None:
        stop = StopController()

        def interrupt(seconds):
            stop.requested = True

        with patch("codette.codex_runner.time.sleep", side_effect=interrupt) as sleep:
            with self.assertRaises(StopAfterTurn):
                _wait_for_capacity_retry(120, stop)
        self.assertLessEqual(sleep.call_args.args[0], 0.1)

    def test_capacity_text_in_tool_output_is_ignored(self) -> None:
        self.assertIsNone(
            _codex_failure_kind(
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"text": "Selected model is at capacity"},
                    }
                )
            )
        )

    def test_config_retry_window(self) -> None:
        example = Path(__file__).resolve().parents[1] / "codette.toml.example"
        for value in (0, 45, -1):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                config = Path(td) / "config.toml"
                config.write_text(
                    example.read_text().replace("capacity_retry_seconds = 900", f"capacity_retry_seconds = {value}")
                )
                if value < 0:
                    with self.assertRaisesRegex(CodetteError, "non-negative"):
                        load_config(config)
                else:
                    self.assertEqual(load_config(config).codex.capacity_retry_seconds, value)
