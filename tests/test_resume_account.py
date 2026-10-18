from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_best_provider import best_provider_config, selector
from test_claude_runner import FAKE_ACCOUNT_HELPER, FakeClaude
from test_support import make_config

from codette.account_selection import AccountResolution
from codette.checkpoint import CheckpointStore, PersistedRunState
from codette.claude_runner import SubprocessClaudeRunner, agent_resume_command
from codette.codex_runner import ProviderExhaustedError, SessionState, SubprocessCodexRunner
from codette.common import CodetteError, StopController
from codette.config import ClaudeConfig


class CheckpointTests(unittest.TestCase):
    def test_account_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td) / "checkpoint.json")
            store.save(PersistedRunState(session_id="s", backend="claude", account="work"))
            loaded = store.load()
            assert loaded is not None
            self.assertEqual((loaded.backend, loaded.account), ("claude", "work"))
            store.save(PersistedRunState())
            loaded = store.load()
            assert loaded is not None
            self.assertIsNone(loaded.account)


class ClaudeRestoreTests(unittest.TestCase):
    def turns(self, restored, best, status=None, turns=2, **claude):
        """Run turns for a session restored under ``restored``; returns (results or errors, accounts, helper calls)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            helper = root / "account"
            helper.write_text(FAKE_ACCOUNT_HELPER.format(python=sys.executable))
            helper.chmod(helper.stat().st_mode | stat.S_IEXEC)
            (root / "best.json").write_text(json.dumps(best))
            (root / "status.json").write_text(json.dumps(status or {}))
            outcomes: list[object] = []
            with (
                FakeClaude(root, [{"text": "ok"}]) as fake,
                patch.dict(os.environ, {"CODETTE_CLAUDE_ACCOUNT_COMMAND": str(helper)}),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                runner = SubprocessClaudeRunner()
                state = SessionState(backend="claude", session_id="s", account=restored)
                config = ClaudeConfig(binary=str(fake.binary), best_account=True, **claude)
                for _ in range(turns):
                    try:
                        outcomes.append(runner.run(config, root, "p", state, StopController(), False))
                    except ProviderExhaustedError as exc:
                        outcomes.append(exc)
                accounts = [call["account"] for call in fake.calls()]
            helper_log = root / "helper.jsonl"
            calls = [json.loads(line) for line in helper_log.read_text().splitlines()] if helper_log.exists() else []
        return outcomes, accounts, calls, state

    def test_keeps_the_restored_account_without_asking_best(self) -> None:
        outcomes, accounts, calls, state = self.turns("a", ["b"])
        self.assertEqual((outcomes, accounts), (["ok", "ok"], ["a", "a"]))
        self.assertEqual(calls, [["status", "--json", "a"]])
        self.assertEqual(state.account, "a")

    def test_drained_restored_account_falls_back_to_best(self) -> None:
        outcomes, accounts, calls, state = self.turns("a", ["b"], {"a": False}, model="claude-fable-5-1")
        self.assertEqual((outcomes, accounts), (["ok", "ok"], ["b", "b"]))
        self.assertEqual(
            calls, [["status", "--json", "--model", "claude-fable-5-1", "a"], ["best", "--model", "claude-fable-5-1"]]
        )
        self.assertEqual(state.account, "b")

    def test_unreadable_status_keeps_the_restored_account(self) -> None:
        _, accounts, _, _ = self.turns("a", ["b"], {"a": "Timed out"})
        self.assertEqual(accounts, ["a", "a"])

    def test_best_provider_reports_a_drained_restored_account_to_the_selector(self) -> None:
        outcomes, accounts, calls, _ = self.turns("a", ["b"], {"a": False}, best_provider=True)
        self.assertIsInstance(outcomes[0], ProviderExhaustedError)
        assert isinstance(outcomes[0], ProviderExhaustedError)
        self.assertEqual((outcomes[0].provider, outcomes[0].depleted), ("claude", True))
        self.assertIn("Claude account a from the checkpoint has no capacity left", str(outcomes[0]))
        # The selector chooses again; returning to Claude asks best.
        self.assertEqual((outcomes[1], accounts), ("ok", ["b"]))
        self.assertEqual(calls[-1], ["best"])

    def test_fresh_run_asks_best(self) -> None:
        _, accounts, calls, _ = self.turns(None, ["b"])
        self.assertEqual((accounts, calls), (["b", "b"], [["best"]]))


class CodexRestoreTests(unittest.TestCase):
    def run_turns(self, records, *, best_provider=False):
        cfg = best_provider_config() if best_provider else make_config()
        cfg.codex.best_account = True
        runner = SubprocessCodexRunner()
        state = SessionState(session_id="s", account="a")
        homes = {"a": Path("/accounts/a"), "b": Path("/accounts/b")}

        def resolve(*, account_name, best_account, **kwargs):
            name = "b" if best_account else account_name
            return AccountResolution(homes[name], name=name)

        used = []

        def stop_at_launch(*args, **kwargs):
            used.append(state.account)
            raise CodetteError("launched")

        with (
            patch("codette.codex_runner.account_statuses", return_value=records) as statuses,
            patch("codette.codex_runner.resolve_codex_account", side_effect=resolve),
            patch("codette.codex_runner.build_codex_command", side_effect=stop_at_launch),
            redirect_stderr(io.StringIO()),
        ):
            for _ in range(2):
                try:
                    runner.run(cfg.codex, Path.cwd(), "p", state, StopController(), False)
                except ProviderExhaustedError as exc:
                    used.append(exc)
                except CodetteError:
                    pass
        return used, statuses.call_count

    def test_keeps_the_restored_account(self) -> None:
        used, status_calls = self.run_turns([{"name": "a", "usable": True, "selection": "subscription"}])
        self.assertEqual((used, status_calls), (["a", "a"], 1))

    def test_drained_restored_account_falls_back_to_best(self) -> None:
        used, _ = self.run_turns([{"name": "a", "usable": False}])
        self.assertEqual(used, ["b", "b"])

    def test_best_provider_does_not_keep_a_credits_only_account(self) -> None:
        used, _ = self.run_turns([{"name": "a", "usable": True, "selection": "credits"}], best_provider=True)
        self.assertIsInstance(used[0], ProviderExhaustedError)
        self.assertEqual(used[1], "b")


class SelectorRestoreTests(unittest.TestCase):
    def test_restored_account_keeps_its_provider_without_comparing_capacity(self) -> None:
        chooser, accounts = selector(codex=[[]], claude=[[]])
        state = SessionState(backend="claude", session_id="s", account="a")
        with redirect_stderr(io.StringIO()):
            chooser.prepare(best_provider_config(), state, StopController())
        self.assertEqual((chooser.backend, state.session_id, state.account), ("claude", "s", "a"))
        self.assertEqual(accounts.calls, [])

    def test_switching_provider_forgets_the_account(self) -> None:
        chooser, _ = selector()
        state = SessionState(backend="claude", session_id="s", account="a")
        with redirect_stderr(io.StringIO()):
            chooser._switch("codex", state)
        self.assertIsNone(state.account)


class ResumeCommandTests(unittest.TestCase):
    def test_commands(self) -> None:
        work_dir = Path("/work dir")
        cfg = make_config(backend="claude")
        cfg.claude.best_account = True
        state = SessionState(backend="claude", session_id="s1", account="a")
        with patch.dict(os.environ, {"CODETTE_CLAUDE_ACCOUNT_COMMAND": "/bin/claude-account"}):
            self.assertEqual(
                agent_resume_command(cfg, state, work_dir),
                "cd '/work dir' && /bin/claude-account run a -- --resume s1",
            )
        cfg.claude.best_account = False
        self.assertEqual(agent_resume_command(cfg, state, work_dir), "cd '/work dir' && claude --resume s1")

        cfg = make_config()
        cfg.codex.binary = "/opt/codex"
        cfg.codex.account_name = "a"
        state = SessionState(session_id="t1", account="a")
        with patch.dict(os.environ, {"CODETTE_ACCOUNT_COMMAND": "/bin/account"}):
            self.assertEqual(
                agent_resume_command(cfg, state, work_dir),
                "cd '/work dir' && CODEX_BIN=/opt/codex /bin/account run a -- resume t1",
            )
        self.assertIsNone(agent_resume_command(cfg, SessionState(), work_dir))


if __name__ == "__main__":
    unittest.main()
