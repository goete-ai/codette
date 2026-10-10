from __future__ import annotations

import io
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_claude_runner import FakeClaude
from test_queuetie import reply as queuetie_reply
from test_support import make_config

from codette.claude_runner import (
    ModelRefusalError,
    ProviderRunner,
    SubprocessClaudeRunner,
    build_claude_command,
    make_runner,
)
from codette.codex_runner import ProviderExhaustedError, SessionState
from codette.common import CodetteError, StopController
from codette.config import ClaudeConfig, load_config
from codette.provider_selection import HANDOFF_NOTE
from codette.queuetie import task_config
from codette.refusal_fallback import RETRY_NOTE, run_turn

LADDER = ["claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-4-8"]


def refusal(model="claude-fable-5-1"):
    return ModelRefusalError(model, "cyber", "req_1")


class Runner:
    """Scripted turns: each outcome is a reply string or an exception to raise."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def run(self, agent, work_dir, prompt, state, stop_controller, verbose):
        backend = "claude" if isinstance(agent, ClaudeConfig) else "codex"
        self.calls.append(
            {
                "backend": backend,
                "model": agent.model,
                "prompt": prompt,
                "session": state.session_id,
                "state_backend": state.backend,
                "best_provider": agent.best_provider,
            }
        )
        if backend == "codex" and state.session_id is None:
            state.session_id = "codex-session"
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def config(model="claude-fable-5-1", ladder=LADDER, codex=True):
    cfg = make_config(
        backend="claude",
        codex={"model": "gpt-6-astra", "model_reasoning_effort": "max"},
        claude={"model": model, "refusal_fallback": ladder, "refusal_fallback_codex": codex},
    )
    return cfg


def turn(cfg, runner, state, prompt="work"):
    with redirect_stderr(io.StringIO()):
        return run_turn(cfg, cfg.agent, runner, Path.cwd(), prompt, state, StopController(), False)


class RunTurnTests(unittest.TestCase):
    def test_refused_turn_runs_on_codex_then_returns_to_claude(self) -> None:
        cfg = config()
        state = SessionState(backend="claude", session_id="claude-session")
        runner = Runner(refusal(), "codex did it", "back on fable")
        self.assertEqual(turn(cfg, runner, state), "codex did it")
        self.assertEqual((state.backend, state.session_id, state.handoff_pending), ("claude", "claude-session", True))
        self.assertEqual(state.other_sessions, {"codex": "codex-session"})
        self.assertEqual(turn(cfg, runner, state, "is it done?"), "back on fable")
        self.assertFalse(state.handoff_pending)
        codex_call, next_call = runner.calls[1], runner.calls[2]
        self.assertEqual(
            (codex_call["backend"], codex_call["model"], codex_call["state_backend"], codex_call["best_provider"]),
            ("codex", "gpt-6-astra", "codex", True),
        )
        self.assertEqual(codex_call["prompt"], HANDOFF_NOTE + "work")
        self.assertEqual((next_call["backend"], next_call["model"]), ("claude", "claude-fable-5-1"))
        self.assertEqual((next_call["session"], next_call["prompt"]), ("claude-session", HANDOFF_NOTE + "is it done?"))

    def test_codex_tries_its_next_account_after_one_runs_out(self) -> None:
        runner = Runner(
            refusal(), ProviderExhaustedError("codex", "a ran out", depleted=True), "codex did it"
        )
        self.assertEqual(turn(config(), runner, SessionState(backend="claude")), "codex did it")
        self.assertEqual([call["backend"] for call in runner.calls], ["claude", "codex", "codex"])

    def test_without_codex_capacity_steps_down_the_ladder_and_returns(self) -> None:
        cfg = config()
        state = SessionState(backend="claude", session_id="claude-session")
        runner = Runner(
            refusal(),
            ProviderExhaustedError("codex", "none usable", depleted=False),
            refusal("claude-opus-5-5"),
            "sonnet did it",
            "back on fable",
        )
        self.assertEqual(turn(cfg, runner, state), "sonnet did it")
        self.assertEqual(turn(cfg, runner, state, "next"), "back on fable")
        self.assertEqual(
            [(call["backend"], call["model"]) for call in runner.calls],
            [
                ("claude", "claude-fable-5-1"),
                ("codex", "gpt-6-astra"),
                ("claude", "claude-opus-5-5"),
                ("claude", "claude-sonnet-5-5"),
                ("claude", "claude-fable-5-1"),
            ],
        )
        self.assertEqual(runner.calls[2]["prompt"], RETRY_NOTE + "work")
        self.assertEqual(runner.calls[2]["session"], "claude-session")
        self.assertEqual(runner.calls[4]["prompt"], "next")
        self.assertIsNone(state.claude_model_pin)

    def test_ladder_starts_after_the_refused_model(self) -> None:
        runner = Runner(refusal("claude-opus-5-5"), "sonnet did it")
        turn(config(model="claude-opus-5-5", codex=False), runner, SessionState(backend="claude"))
        self.assertEqual([call["model"] for call in runner.calls], ["claude-opus-5-5", "claude-sonnet-5-5"])

    def test_every_model_refusing_fails_the_turn(self) -> None:
        runner = Runner(refusal("claude-sonnet-5-5"), refusal("claude-opus-4-8"))
        with self.assertRaisesRegex(CodetteError, "No fallback could complete this turn.*claude-opus-4-8"):
            turn(config(model="claude-sonnet-5-5", codex=False), runner, SessionState(backend="claude"))
        self.assertEqual([call["model"] for call in runner.calls], ["claude-sonnet-5-5", "claude-opus-4-8"])

    def test_unconfigured_model_is_pinned_to_the_refused_one(self) -> None:
        state = SessionState(backend="claude")
        runner = Runner(refusal("claude-opus-5-5"), "sonnet did it")
        turn(config(model=None, codex=False), runner, state)
        self.assertEqual(state.claude_model_pin, "claude-opus-5-5")
        self.assertIn("claude-opus-5-5", build_claude_command(ClaudeConfig(), state))
        self.assertIn("other", build_claude_command(ClaudeConfig(model="other"), state))

    def test_refusals_propagate_without_a_fallback_list(self) -> None:
        cfg = config(ladder=[])
        with self.assertRaises(ModelRefusalError):
            turn(cfg, Runner(refusal()), SessionState(backend="claude"))


class ClaudeRunnerRefusalTests(unittest.TestCase):
    def run_refusal(self, reply, **claude):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with FakeClaude(root, [reply]) as fake, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                config = ClaudeConfig(binary=str(fake.binary), sticky_session=True, **claude)
                state = SessionState()
                start = time.monotonic()
                try:
                    outcome = SubprocessClaudeRunner().run(config, root, "p", state, StopController(), False)
                except ModelRefusalError as exc:
                    outcome = exc
                elapsed = time.monotonic() - start
                calls = fake.calls()
        return outcome, calls, state, elapsed

    def test_refusal_without_fallback_raises_with_its_details(self) -> None:
        event = {
            "subtype": "model_refusal_no_fallback",
            "original_model": "claude-fable-5-1",
            "request_id": "req_9",
            "api_refusal_category": "cyber",
        }
        outcome, calls, state, _ = self.run_refusal(
            {"text": "partial", "refusal": event}, refusal_fallback=LADDER, model="claude-fable-5-1"
        )
        self.assertIsInstance(outcome, ModelRefusalError)
        self.assertEqual((outcome.model, outcome.category, outcome.request_id), ("claude-fable-5-1", "cyber", "req_9"))
        self.assertEqual(calls[0]["no_refusal_fallback"], "1")
        self.assertEqual(state.session_id, "sess-0")

    def test_fallback_despite_the_setting_is_stopped(self) -> None:
        event = {"subtype": "model_refusal_fallback", "original_model": "claude-fable-5-1", "fallback_model": "claude-opus-4-8"}
        outcome, _, _, elapsed = self.run_refusal({"text": "x", "refusal": event, "hang": True}, refusal_fallback=LADDER)
        self.assertIsInstance(outcome, ModelRefusalError)
        self.assertLess(elapsed, 30)

    def test_refusal_events_are_ignored_without_a_fallback_list(self) -> None:
        event = {"subtype": "model_refusal_no_fallback", "original_model": "claude-fable-5-1"}
        outcome, calls, _, _ = self.run_refusal({"text": "fine", "refusal": event})
        self.assertEqual(outcome, "fine")
        self.assertIsNone(calls[0]["no_refusal_fallback"])


class ConfigTests(unittest.TestCase):
    def write(self, body: str) -> Path:
        root = Path(tempfile.mkdtemp())
        example = Path(__file__).resolve().parents[1] / "codette.toml.example"
        path = root / "codette.toml"
        path.write_text(example.read_text().replace("[claude]\n", "[claude]\n" + body + "\n", 1))
        return path

    def test_refusal_fallback_settings(self) -> None:
        cfg = load_config(self.write('refusal_fallback = [" claude-opus-5-5 ", "claude-opus-4-8"]\nrefusal_fallback_codex = false'))
        self.assertEqual(cfg.claude.refusal_fallback, ["claude-opus-5-5", "claude-opus-4-8"])
        self.assertFalse(cfg.claude.refusal_fallback_codex)
        self.assertEqual(load_config(self.write("")).claude.refusal_fallback, [])
        for body, message in (
            ('refusal_fallback = "claude-opus-5-5"', "list of model names"),
            ('refusal_fallback = ["", "x"]', "list of model names"),
            ('refusal_fallback = ["x"]\nrefusal_fallback_codex = "yes"', "must be a boolean"),
        ):
            with self.subTest(body=body), self.assertRaisesRegex(CodetteError, message):
                load_config(self.write(body))

    def test_codex_fallback_configures_codex_for_the_task_and_runner(self) -> None:
        cfg = config(model=None)
        cfg.codex.model = "default-codex"
        cfg.queuetie.enabled = True
        self.assertIsInstance(make_runner(cfg), ProviderRunner)
        override = {"provider": "codex", "spec": '{"model":"gpt-6-astra","model_reasoning_effort":"max"}'}
        with patch("codette.queuetie.subprocess.run", return_value=queuetie_reply(override)):
            selected = task_config(cfg, Path.cwd(), "T1")
        self.assertEqual((selected.claude.model, selected.codex.model), ("claude-fable-5-1", "gpt-6-astra"))
        self.assertNotIsInstance(make_runner(config(codex=False)), ProviderRunner)


if __name__ == "__main__":
    unittest.main()
