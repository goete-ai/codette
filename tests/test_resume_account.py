from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_best_provider import best_provider_config, selector
from test_claude_runner import FAKE_ACCOUNT_HELPER, FakeClaude
from test_support import make_config

from codette.account_selection import AccountResolution
from codette.checkpoint import CheckpointStore, PersistedRunState
from codette.burn_down import main
from codette.claude_runner import SubprocessClaudeRunner, agent_resume_command, interactive_resume_args
from codette.codex_runner import ProviderExhaustedError, SessionState, SubprocessCodexRunner
from codette.common import CodetteError, StopController
from codette.config import ClaudeConfig
from codette.refusal_fallback import _run_on_codex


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

    def test_excluded_accounts_are_never_selected_or_restored(self) -> None:
        _, accounts, calls, state = self.turns("a", ["b"], exclude_accounts=["a", "c"], model="claude-fable-5-1")
        self.assertEqual(accounts, ["b", "b"])
        self.assertEqual(calls, [["best", "--model", "claude-fable-5-1", "--exclude", "a", "--exclude", "c"]])
        self.assertEqual(state.account, "b")


class CodexRestoreTests(unittest.TestCase):
    def run_turns(self, records, *, best_provider=False, exclude=()):
        cfg = best_provider_config() if best_provider else make_config()
        cfg.codex.best_account = True
        cfg.codex.exclude_accounts = list(exclude)
        self.excludes = []
        runner = SubprocessCodexRunner()
        state = SessionState(session_id="s", account="a")
        homes = {"a": Path("/accounts/a"), "b": Path("/accounts/b")}

        def resolve(*, account_name, best_account, **kwargs):
            if best_account:
                self.excludes.append(kwargs["exclude"])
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

    def test_excluded_restored_account_is_not_reused(self) -> None:
        used, status_calls = self.run_turns([{"name": "a", "usable": True}], exclude=["a"])
        self.assertEqual((used, status_calls), (["b", "b"], 0))
        self.assertEqual(self.excludes, [["a"]])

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

    def test_resume_keeps_the_settings_turns_ran_with(self) -> None:
        claude = ClaudeConfig(
            model="claude-opus-5-5",
            effort="high",
            permission_mode="acceptEdits",
            dangerously_skip_permissions=True,
            no_session_persistence=True,
            extra_args=["--max-turns", "5", "--add-dir", "/x", "--output-format=json", "--verbose", "-p"],
        )
        self.assertEqual(
            interactive_resume_args(claude, SessionState(), "s1"),
            [
                "--resume", "s1", "--model", "claude-opus-5-5", "--effort", "high",
                "--permission-mode", "acceptEdits", "--dangerously-skip-permissions", "--add-dir", "/x", "--verbose",
            ],
        )
        pinned = ClaudeConfig()
        self.assertEqual(
            interactive_resume_args(pinned, SessionState(claude_model_pin="claude-fable-5-1"), "s1"),
            ["--resume", "s1", "--model", "claude-fable-5-1"],
        )
        codex = make_config().codex
        codex.model, codex.model_reasoning_effort = "gpt-6.1-sol", "xhigh"
        codex.dangerously_bypass_approvals_and_sandbox = codex.skip_git_repo_check = True
        codex.extra_args = ["--json", "-c", "service_tier=\"fast\"", "-o", "out.txt", "--search", "--color=never"]
        self.assertEqual(
            interactive_resume_args(codex, SessionState(), "t1"),
            [
                "resume", "--model", "gpt-6.1-sol", "-c", 'model_reasoning_effort="xhigh"',
                "--dangerously-bypass-approvals-and-sandbox", "-c", 'service_tier="fast"', "--search", "t1",
            ],
        )

    def test_resume_uses_the_latest_turns_config_for_the_sessions_backend(self) -> None:
        work_dir = Path("/w")
        cfg = make_config(backend="claude")
        state = SessionState(backend="claude", session_id="s1", agent_config=ClaudeConfig(model="task-model"))
        self.assertEqual(agent_resume_command(cfg, state, work_dir), "cd /w && claude --resume s1 --model task-model")
        # A config from the other backend's turn does not apply.
        state.agent_config = make_config().codex
        self.assertEqual(agent_resume_command(cfg, state, work_dir), "cd /w && claude --resume s1")


class CodexFallbackTests(unittest.TestCase):
    def test_codex_fallback_turn_keeps_the_claude_account(self) -> None:
        class Runner:
            def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
                state.session_id, state.account = "codex-session", "codex-account"
                return "done"

        state = SessionState(backend="claude", session_id="s", account="claude-account")
        with redirect_stderr(io.StringIO()):
            response = _run_on_codex(make_config(), Runner(), Path("."), "p", state, StopController(), False)
        self.assertEqual(response, "done")
        self.assertEqual((state.backend, state.session_id, state.account), ("claude", "s", "claude-account"))
        self.assertEqual(state.other_sessions["codex"], "codex-session")


class ExitReportTests(unittest.TestCase):
    def run_main(self, outcome):
        """Run main with a run loop that starts a Claude session and then ``outcome``s; returns (rc, stdout)."""

        def run_loop(cfg, work_dir, state, *args, **kwargs):
            state.session_id, state.account = "s1", None
            state.agent_config = cfg.claude
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "TODO.md").write_text("# TODO\n")
            (root / "DONE.md").write_text("# Done\n")
            config_path = root / "codette.toml"
            config_path.write_text(textwrap.dedent(
                """
                backend = "claude"

                [claude]
                model = "claude-opus-5-5"
                dangerously_skip_permissions = true

                [prompts]
                derive_task_id = "derive"
                initial = "initial"
                is_done = "is_done"
                keep_going = "keep_going"
                move_to_done = "move_to_done"
                commit = "commit"
                """
            ))
            stdout = io.StringIO()
            with (
                patch("codette.burn_down.run_loop", side_effect=run_loop),
                redirect_stdout(stdout),
                redirect_stderr(io.StringIO()),
            ):
                try:
                    rc = main(["--config", str(config_path), "--work-dir", td, "--no-event-log"])
                except CodetteError:
                    rc = None
            return rc, stdout.getvalue(), str(root.resolve())

    def test_session_and_resume_command_print_on_every_exit(self) -> None:
        for outcome, expected_rc in ((0, 0), (130, 130), (KeyboardInterrupt(), 130), (CodetteError("boom"), None)):
            with self.subTest(outcome=outcome):
                rc, stdout, td = self.run_main(outcome)
                self.assertEqual(rc, expected_rc)
                self.assertIn("Claude session: s1", stdout)
                self.assertIn(
                    f"To resume it interactively: cd {td} && claude --resume s1 --model claude-opus-5-5 "
                    "--dangerously-skip-permissions",
                    stdout,
                )


if __name__ == "__main__":
    unittest.main()
