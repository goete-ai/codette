from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

from test_claude_runner import FAKE_ACCOUNT_HELPER, FakeClaude, run_turn
from test_queuetie import reply as queuetie_reply
from test_support import make_config

from codette.account_selection import NoAvailableAccountError, account_statuses, best_claude_account
from codette.claude_runner import ProviderRunner, SubprocessClaudeRunner, make_runner
from codette.cli import apply_cli_overrides, parse_args
from codette.codex_runner import (
    ProviderExhaustedError,
    SessionState,
    SubprocessCodexRunner,
    _UsageLimitError,
)
from codette.common import CodetteError, StopController
from codette.config import ClaudeConfig, load_config
from codette.provider_selection import HANDOFF_NOTE, ProviderSelector, plan_multiplier
from codette.queuetie import task_config
from codette.task_engine import LoopState, run_loop


NOW = 1_800_000_000.0
HOUR = 3600.0


def account(plan, weekly, usable=True, selection="subscription", resets_in_hours=None, name=None):
    record = {"plan": plan, "weekly_remaining_percent": weekly, "usable": usable, "selection": selection}
    if name is not None:
        record["name"] = name
    if resets_in_hours is not None:
        record["weekly_resets_at"] = int(NOW + resets_in_hours * HOUR)
    return record


class Accounts:
    """Scripted `account status --json` results: each provider maps to a list of account lists, used in turn."""

    def __init__(self, **scripts):
        self.scripts = {provider: list(script) for provider, script in scripts.items()}
        self.calls = []

    def __call__(self, provider, binary, model):
        self.calls.append((provider, binary, model))
        script = self.scripts[provider]
        return script.pop(0) if len(script) > 1 else script[0]


def selector(today=date(2026, 10, 9), **scripts):
    accounts = Accounts(**scripts)
    return ProviderSelector(statuses=accounts, today=lambda: today, now=lambda: NOW), accounts


def best_provider_config(**config):
    cfg = make_config(**config)
    cfg.best_provider = True
    for agent in (cfg.codex, cfg.claude):
        agent.best_account = agent.best_provider = True
    return cfg


def quiet():
    return redirect_stderr(io.StringIO())


class PlanTests(unittest.TestCase):
    def test_plan_multipliers(self) -> None:
        before, deadline, after = date(2026, 10, 28), date(2026, 10, 29), date(2026, 10, 30)
        for provider, plan, today, expected in (
            ("claude", "pro", before, 1),
            ("claude", "max_5x", before, 5),
            ("claude", "max_20x", after, 20),
            ("codex", "plus", before, 1),
            ("codex", "prolite", after, 5),
            ("codex", "pro", before, 20),
            ("codex", "pro", deadline, 20),
            ("codex", "pro", after, 10),
            ("codex", "promax", after, 25),
            ("codex", "free", before, None),
            ("claude", "team", before, None),
        ):
            with self.subTest(provider=provider, plan=plan, today=today):
                self.assertEqual(plan_multiplier(provider, plan, today), expected)

    def test_juice_weights_weekly_capacity_by_plan(self) -> None:
        chooser, accounts = selector(
            codex=[[
                account("pro", 50),  # 0.5 * 20
                account("prolite", 100, selection="credits"),  # credits are not plan capacity
                account("plus", 80, usable=False),
                account("plus", None),  # usable with unknown headroom
            ]],
            claude=[[account("max_20x", 25), account("mystery", 100)]],
        )
        cfg = make_config(claude={"binary": "/bin/claude", "model": "claude-fable-5-1"})
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.assertAlmostEqual(chooser.juice(cfg, "codex"), 11.0)
            self.assertAlmostEqual(chooser.juice(cfg, "claude"), 6.0)
            chooser.juice(cfg, "claude")
        self.assertEqual(stderr.getvalue().count("Unknown Claude plan 'mystery'"), 1)
        self.assertEqual(accounts.calls[:2], [("codex", "codex", None), ("claude", "/bin/claude", "claude-fable-5-1")])

    def test_juice_scales_capacity_by_time_until_weekly_reset(self) -> None:
        chooser, _ = selector(
            codex=[[account("pro", 99, resets_in_hours=12)]],
            claude=[[account("max_20x", 100, resets_in_hours=7 * 24)]],
        )
        cfg = make_config()
        # 99% that resets in 12 hours must be used fourteen times as fast as a full week's worth.
        self.assertAlmostEqual(chooser.juice(cfg, "codex"), 0.99 * 20 * 14)
        self.assertAlmostEqual(chooser.juice(cfg, "claude"), 20.0)
        state = SessionState(backend="claude")
        with quiet():
            chooser.prepare(cfg, state, StopController())
        self.assertEqual(state.backend, "codex")
        for resets_in_hours, expected in ((0.05, 168.0), (-2, 168.0), (84, 2.0)):
            with self.subTest(resets_in_hours=resets_in_hours):
                chooser, _ = selector(codex=[[account("plus", 100, resets_in_hours=resets_in_hours)]])
                self.assertAlmostEqual(chooser.juice(cfg, "codex"), expected)

    def test_accounts_that_cannot_use_the_model_count_for_nothing(self) -> None:
        chooser, _ = selector(codex=[[account("pro", 50, name="tenth"), account("plus", 100, name="sixth")]])
        cfg = make_config()
        cfg.codex.model = "gpt-6.1-sol"
        state = SessionState(unusable_accounts={("codex", "tenth", "gpt-6.1-sol"), ("codex", "sixth", "other")})
        self.assertAlmostEqual(chooser.juice(cfg, "codex", state), 1.0)
        self.assertAlmostEqual(chooser.juice(cfg, "codex"), 11.0)
        cfg.codex.exclude_accounts = ["sixth"]
        self.assertAlmostEqual(chooser.juice(cfg, "codex"), 10.0)
        self.assertAlmostEqual(chooser.juice(cfg, "codex", state), 0.0)

    def test_codex_pro_counts_half_after_october_29(self) -> None:
        chooser, _ = selector(today=date(2026, 10, 30), codex=[[account("pro", 50)]])
        self.assertAlmostEqual(chooser.juice(make_config(), "codex"), 5.0)


class SelectorTests(unittest.TestCase):
    def test_prepare_picks_most_juice_and_prefers_session_backend_on_ties(self) -> None:
        for codex_weekly, claude_weekly, backend, expected in (
            (50, 40, "claude", "codex"),
            (40, 50, "codex", "claude"),
            (50, 50, "claude", "claude"),
            (50, 50, "codex", "codex"),
        ):
            with self.subTest(codex=codex_weekly, claude=claude_weekly, backend=backend):
                chooser, _ = selector(
                    codex=[[account("pro", codex_weekly)]], claude=[[account("max_20x", claude_weekly)]]
                )
                state = SessionState(backend=backend)
                with quiet():
                    chooser.prepare(make_config(), state, StopController())
                self.assertEqual((chooser.backend, state.backend), (expected, expected))

    def test_session_limit_switches_to_codex_and_back_when_codex_account_runs_out(self) -> None:
        chooser, _ = selector(
            claude=[[account("max_20x", 90)], [account("max_20x", 80)]],
            codex=[[account("pro", 10)]],
        )
        cfg = make_config()
        state = SessionState(backend="claude", session_id="claude-session")
        with quiet():
            chooser.prepare(cfg, state, StopController())
            self.assertEqual(chooser.backend, "claude")
            chooser.handle_exhausted(
                ProviderExhaustedError("claude", "No Claude account is usable.", depleted=False, session_limited=True),
                cfg,
                state,
                StopController(),
            )
            self.assertEqual((chooser.backend, state.backend, state.session_id), ("codex", "codex", None))
            self.assertTrue(chooser.return_to_claude)
            self.assertTrue(state.consumed_initial_resume)
            self.assertEqual(chooser.prompt("keep going"), HANDOFF_NOTE + "keep going")
            state.session_id = "codex-session"
            chooser.succeeded()
            self.assertEqual(chooser.prompt("keep going"), "keep going")

            # Codex still has capacity, but the account we switched to ran out: go back to Claude.
            chooser.handle_exhausted(
                ProviderExhaustedError("codex", "Codex account a hit its usage limit.", depleted=True),
                cfg,
                state,
                StopController(),
            )
        self.assertEqual((chooser.backend, state.backend, state.session_id), ("claude", "claude", "claude-session"))
        self.assertFalse(chooser.return_to_claude)
        self.assertEqual(chooser.prompt("p"), HANDOFF_NOTE + "p")

    def test_codex_depletion_stays_on_codex_while_claude_is_still_limited(self) -> None:
        chooser, _ = selector(
            claude=[[account("max_20x", 90, usable=False)]], codex=[[account("pro", 50)]]
        )
        chooser.backend, chooser.return_to_claude = "codex", True
        state = SessionState(backend="codex", session_id="codex-session")
        with quiet():
            chooser.handle_exhausted(
                ProviderExhaustedError("codex", "Codex account a hit its usage limit.", depleted=True),
                make_config(),
                state,
                StopController(),
            )
        self.assertEqual((chooser.backend, state.session_id), ("codex", "codex-session"))
        self.assertTrue(chooser.return_to_claude)

    def test_weekly_limit_switch_does_not_return_early(self) -> None:
        chooser, _ = selector(
            claude=[[account("max_20x", 0, usable=False)], [account("max_20x", 40)]],
            codex=[[account("pro", 50)], [account("pro", 45)]],
        )
        chooser.backend = "claude"
        state = SessionState(backend="claude")
        cfg = make_config()
        with quiet():
            chooser.handle_exhausted(
                ProviderExhaustedError("claude", "weekly", depleted=True, session_limited=False),
                cfg,
                state,
                StopController(),
            )
            self.assertEqual(chooser.backend, "codex")
            self.assertFalse(chooser.return_to_claude)
            # Claude 8 against Codex 9: without the return rule, capacity decides.
            chooser.handle_exhausted(
                ProviderExhaustedError("codex", "Codex account a hit its usage limit.", depleted=True),
                cfg,
                state,
                StopController(),
            )
        self.assertEqual(chooser.backend, "codex")

    def test_depleted_account_chooses_provider_by_capacity_alone(self) -> None:
        for claude_weekly, codex_weekly, expected in ((60, 90, "codex"), (90, 60, "claude")):
            with self.subTest(claude=claude_weekly, codex=codex_weekly):
                chooser, _ = selector(
                    claude=[[account("max_20x", claude_weekly)]], codex=[[account("pro", codex_weekly)]]
                )
                for current in ("claude", "codex"):
                    chooser.backend = current
                    state = SessionState(backend=current, session_id="s")
                    with quiet():
                        chooser.handle_exhausted(
                            ProviderExhaustedError(current, "a hit its limit", depleted=True),
                            make_config(),
                            state,
                            StopController(),
                        )
                    self.assertEqual(chooser.backend, expected)
                    self.assertEqual(state.session_id, "s" if current == expected else None)

    def test_session_limit_sets_return_only_when_leaving_claude(self) -> None:
        for codex_weekly, expected, returns in ((90, "codex", True), (10, "claude", False)):
            with self.subTest(codex=codex_weekly):
                chooser, _ = selector(claude=[[account("max_20x", 60)]], codex=[[account("pro", codex_weekly)]])
                chooser.backend = "claude"
                with quiet():
                    chooser.handle_exhausted(
                        ProviderExhaustedError("claude", "a hit its limit", depleted=True, session_limited=True),
                        make_config(),
                        SessionState(backend="claude"),
                        StopController(),
                    )
                self.assertEqual((chooser.backend, chooser.return_to_claude), (expected, returns))

    def test_waits_while_neither_provider_has_capacity(self) -> None:
        empty = [account("pro", 0, usable=False)]
        chooser, _ = selector(claude=[empty, [account("max_20x", 70)]], codex=[empty])
        chooser.backend = "claude"
        state = SessionState(backend="claude")
        with (
            patch("codette.provider_selection._wait_for_capacity_retry") as wait,
            patch("codette.provider_selection.random.uniform", side_effect=lambda low, _high: low),
            patch("codette.provider_selection.time.time", side_effect=[1_000.0, 2_000.0]),
            quiet(),
        ):
            chooser.handle_exhausted(
                ProviderExhaustedError("claude", "none", depleted=False, resets_at=1_010.0),
                make_config(),
                state,
                StopController(),
            )
        # The first wait ends at the known reset (plus margin); later ones back off.
        self.assertEqual([c.args[0] for c in wait.call_args_list], [10 + 30, 60 * 2])
        self.assertEqual(chooser.backend, "claude")


class RunnerTests(unittest.TestCase):
    def test_codex_reports_depleted_then_unavailable_accounts(self) -> None:
        cfg = best_provider_config()
        runner = SubprocessCodexRunner()
        state = SessionState(selected_account_home=Path("/accounts/a"))
        with patch.object(
            runner,
            "_run_once",
            side_effect=[
                _UsageLimitError("out of tokens"),
                _UsageLimitError("out of tokens"),
                NoAvailableAccountError("none"),
                "done",
            ],
        ):
            with self.assertRaises(ProviderExhaustedError) as first:
                runner.run(cfg.codex, Path.cwd(), "p", state, StopController(), False)
            with self.assertRaises(ProviderExhaustedError) as stale:
                runner.run(cfg.codex, Path.cwd(), "p", state, StopController(), False)
            with self.assertRaises(ProviderExhaustedError) as none:
                runner.run(cfg.codex, Path.cwd(), "p", state, StopController(), False)
            self.assertEqual(runner.run(cfg.codex, Path.cwd(), "p", state, StopController(), False), "done")
        self.assertEqual(
            [(e.exception.provider, e.exception.depleted) for e in (first, stale, none)],
            [("codex", True), ("codex", False), ("codex", False)],
        )
        self.assertIn("twice", str(stale.exception))

    def test_codex_best_provider_never_selects_credit_accounts(self) -> None:
        cfg = best_provider_config()
        with patch("codette.codex_runner.resolve_codex_account", side_effect=CodetteError("stop")) as resolve:
            with self.assertRaises(CodetteError):
                SubprocessCodexRunner().run(cfg.codex, Path.cwd(), "p", SessionState(), StopController(), False)
        self.assertTrue(resolve.call_args.kwargs["no_credits"])

    def test_claude_reports_session_limited_accounts(self) -> None:
        limit = {
            "error": "rate_limit",
            "status": 429,
            "text": "You've hit your limit",
            "resets_at": 1_003_600,
            "limit_type": "five_hour",
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            helper = root / "account"
            helper.write_text(FAKE_ACCOUNT_HELPER.format(python=sys.executable))
            helper.chmod(helper.stat().st_mode | stat.S_IEXEC)
            (root / "best.json").write_text(json.dumps(["a"]))
            with (
                FakeClaude(root, [limit, {"text": "ok"}]) as fake,
                patch.dict(os.environ, {"CODETTE_CLAUDE_ACCOUNT_COMMAND": str(helper)}),
                redirect_stdout(io.StringIO()),
                quiet(),
            ):
                claude = best_provider_config(claude={"binary": str(fake.binary), "sticky_session": True}).claude
                runner, state = SubprocessClaudeRunner(), SessionState()
                with self.assertRaises(ProviderExhaustedError) as depleted:
                    runner.run(claude, root, "p", state, StopController(), False)
                # best picks the same account again: Claude has nothing usable.
                with self.assertRaises(ProviderExhaustedError) as unavailable:
                    runner.run(claude, root, "p", state, StopController(), False)
                # Coming back later retries it.
                self.assertEqual(runner.run(claude, root, "p", state, StopController(), False), "ok")
        self.assertEqual(
            (depleted.exception.depleted, depleted.exception.session_limited, depleted.exception.resets_at),
            (True, True, 1_003_600),
        )
        self.assertEqual(
            (unavailable.exception.depleted, unavailable.exception.session_limited, unavailable.exception.resets_at),
            (False, True, 1_003_600),
        )

    def test_claude_session_limit_detection(self) -> None:
        for limit, expected in (
            ({"limit_type": "seven_day", "resets_at": 1, "text": "You've hit your weekly limit"}, False),
            ({"limit_type": "five_hour", "resets_at": 1, "text": "limit"}, True),
            ({"text": "You\u2019ve hit your session limit \u00b7 resets 8pm"}, True),
        ):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                with FakeClaude(root, [{"error": "rate_limit", "status": 429, **limit}]) as fake, quiet():
                    claude = ClaudeConfig(binary=str(fake.binary), usage_limit_retry=False)
                    with self.assertRaises(CodetteError) as caught:
                        run_turn(claude, root, "p", SessionState())
                self.assertEqual(caught.exception.session_limited, expected)

    def test_make_runner_dispatches_by_config(self) -> None:
        cfg = best_provider_config()
        runner = make_runner(cfg)
        self.assertIsInstance(runner, ProviderRunner)
        with (
            patch.object(SubprocessCodexRunner, "run", return_value="codex") as codex,
            patch.object(SubprocessClaudeRunner, "run", return_value="claude") as claude,
        ):
            self.assertEqual(runner.run(cfg.codex, Path.cwd(), "p", SessionState(), StopController(), False), "codex")
            self.assertEqual(runner.run(cfg.claude, Path.cwd(), "p", SessionState(), StopController(), False), "claude")
        codex.assert_called_once()
        claude.assert_called_once()


class ModelCapacityTests(unittest.TestCase):
    def turns(self, models, best, status=None, **claude):
        """Run one turn per model through the fake helper; returns (results or errors, accounts, helper calls)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            helper = root / "account"
            helper.write_text(FAKE_ACCOUNT_HELPER.format(python=sys.executable))
            helper.chmod(helper.stat().st_mode | stat.S_IEXEC)
            (root / "best.json").write_text(json.dumps(best))
            (root / "status.json").write_text(json.dumps(status or {}))
            outcomes = []
            with (
                FakeClaude(root, [{"text": "ok"}]) as fake,
                patch.dict(os.environ, {"CODETTE_CLAUDE_ACCOUNT_COMMAND": str(helper)}),
                redirect_stdout(io.StringIO()),
                quiet(),
            ):
                runner, state = SubprocessClaudeRunner(), SessionState()
                for model in models:
                    config = ClaudeConfig(binary=str(fake.binary), best_account=True, model=model, **claude)
                    try:
                        outcomes.append(runner.run(config, root, "p", state, StopController(), False))
                    except ProviderExhaustedError as exc:
                        outcomes.append(exc)
                accounts = [call["account"] for call in fake.calls()]
            helper_log = root / "helper.jsonl"
            calls = [json.loads(line) for line in helper_log.read_text().splitlines()] if helper_log.exists() else []
        return outcomes, accounts, calls

    def test_keeps_account_while_it_has_capacity_for_the_model(self) -> None:
        outcomes, accounts, calls = self.turns([None, "claude-fable-5-1", "claude-fable-5-1", None], ["a", "b"])
        self.assertEqual(outcomes, ["ok"] * 4)
        self.assertEqual(accounts, ["a"] * 4)
        # One check when the model changes; none for a repeat or for the default model.
        self.assertEqual(calls, [["best"], ["status", "--json", "--model", "claude-fable-5-1", "a"]])

    def test_reselects_for_the_model_when_account_has_none_left(self) -> None:
        outcomes, accounts, calls = self.turns(["claude-opus-5-5", "claude-fable-5-1"], ["a", "b"], {"a": False})
        self.assertEqual((outcomes, accounts), (["ok", "ok"], ["a", "b"]))
        self.assertEqual(
            calls,
            [
                ["best", "--model", "claude-opus-5-5"],
                ["status", "--json", "--model", "claude-fable-5-1", "a"],
                ["best", "--model", "claude-fable-5-1"],
            ],
        )

    def test_unreadable_status_keeps_account(self) -> None:
        outcomes, accounts, _ = self.turns([None, "fable"], ["a", "b"], {"a": "Timed out"})
        self.assertEqual((outcomes, accounts), (["ok", "ok"], ["a", "a"]))

    def test_best_provider_reports_missing_model_capacity_to_the_selector(self) -> None:
        outcomes, accounts, calls = self.turns(
            [None, "fable", "fable"], ["a", "b"], {"a": False}, best_provider=True
        )
        self.assertEqual(outcomes[0], "ok")
        self.assertIsInstance(outcomes[1], ProviderExhaustedError)
        self.assertEqual((outcomes[1].provider, outcomes[1].depleted), ("claude", True))
        self.assertIn("Claude account a has no fable capacity left", str(outcomes[1]))
        self.assertEqual((outcomes[2], accounts), ("ok", ["a", "b"]))
        self.assertEqual(calls[-1], ["best", "--model", "fable"])


class HelperTests(unittest.TestCase):
    def test_account_statuses_runs_status_json_with_model(self) -> None:
        document = json.dumps({"accounts": [account("max_20x", 40)]})
        with (
            patch.dict(os.environ, {"CODETTE_CLAUDE_ACCOUNT_COMMAND": "/tools/claude-account"}),
            patch(
                "codette.account_selection.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "bootstrap {noise}\n" + document, ""),
            ) as run,
        ):
            self.assertEqual(account_statuses("claude", "/opt/claude", "fable"), [account("max_20x", 40)])
        self.assertEqual(run.call_args.args[0], ["/tools/claude-account", "status", "--json", "--model", "fable"])
        self.assertEqual(run.call_args.kwargs["env"]["CLAUDE_BIN"], "/opt/claude")

    def test_account_statuses_rejects_failures_and_bad_documents(self) -> None:
        for completed in (
            subprocess.CompletedProcess([], 2, "", "unknown command"),
            subprocess.CompletedProcess([], 0, "not json", ""),
            subprocess.CompletedProcess([], 0, '{"accounts": [1]}', ""),
        ):
            with self.subTest(completed=completed), patch(
                "codette.account_selection.subprocess.run", return_value=completed
            ):
                with self.assertRaises(CodetteError):
                    account_statuses("codex", "codex")

    def test_codex_no_credit_message_is_retryable(self) -> None:
        from codette.account_selection import resolve_codex_account

        message = "account: error: No managed non-Free Codex account has usable subscription capacity."
        with patch(
            "codette.account_selection.subprocess.run",
            return_value=subprocess.CompletedProcess([], 2, "", message),
        ) as run:
            with self.assertRaises(NoAvailableAccountError):
                resolve_codex_account(account_name=None, best_account=True, codex_binary="codex", no_credits=True)
            self.assertEqual(run.call_args.args[0][1:], ["best", "--no-credits"])
            with self.assertRaises(NoAvailableAccountError):
                resolve_codex_account(account_name=None, best_account=True, codex_binary="codex", exclude=["a", "b"])
            self.assertEqual(run.call_args.args[0][1:], ["best", "--exclude", "a", "--exclude", "b"])

    def test_best_claude_account_passes_model(self) -> None:
        with patch(
            "codette.account_selection.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, "work\n", ""),
        ) as run:
            best_claude_account("claude", account_command=Path("/tools/a"), model="claude-fable-5-1")
            self.assertEqual(run.call_args.args[0], ["/tools/a", "best", "--model", "claude-fable-5-1"])
            best_claude_account("claude", account_command=Path("/tools/a"), exclude=["x"])
            self.assertEqual(run.call_args.args[0], ["/tools/a", "best", "--exclude", "x"])


class ConfigTests(unittest.TestCase):
    def test_exclude_account_flag(self) -> None:
        cfg = make_config()
        apply_cli_overrides(
            cfg, parse_args(["--best-account", "--exclude-account", "sixth", "--exclude-account", "claude:second"])
        )
        self.assertEqual((cfg.codex.exclude_accounts, cfg.claude.exclude_accounts), (["sixth"], ["second"]))
        cfg = make_config(backend="claude")
        apply_cli_overrides(cfg, parse_args(["--exclude-account", "second", "--exclude-account", "codex:tenth"]))
        self.assertEqual((cfg.codex.exclude_accounts, cfg.claude.exclude_accounts), (["tenth"], ["second"]))
        for argv, message in (
            (["--best-provider", "--exclude-account", "sixth"], "name the provider"),
            (["--exclude-account", "gemini:x"], "expected NAME"),
            (["--exclude-account", "codex:"], "expected NAME"),
            (["--account-name", "sixth", "--exclude-account", "sixth"], "both named"),
        ):
            with self.subTest(argv=argv), self.assertRaises(CodetteError) as caught:
                apply_cli_overrides(make_config(), parse_args(argv))
            self.assertIn(message, str(caught.exception))

    def test_exclude_accounts_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "codette.toml"
            prompts = "".join(
                f'{name} = "x"\n'
                for name in ("derive_task_id", "initial", "is_done", "keep_going", "move_to_done", "commit")
            )
            path.write_text(f'[codex]\nexclude_accounts = ["sixth"]\n[claude]\nexclude_accounts = [" a "]\n[prompts]\n{prompts}')
            cfg = load_config(path)
            self.assertEqual((cfg.codex.exclude_accounts, cfg.claude.exclude_accounts), (["sixth"], ["a"]))
            path.write_text(f'[codex]\nexclude_accounts = "sixth"\n[prompts]\n{prompts}')
            with self.assertRaises(CodetteError) as caught:
                load_config(path)
            self.assertIn("codex.exclude_accounts must be a list", str(caught.exception))

    def test_cli_flag_enables_best_accounts_on_both_backends(self) -> None:
        cfg = make_config(backend="claude")
        apply_cli_overrides(cfg, parse_args(["--best-provider", "--fast"]))
        self.assertTrue(cfg.best_provider)
        for agent in (cfg.codex, cfg.claude):
            self.assertEqual((agent.best_account, agent.best_provider, agent.account_name), (True, True, None))
        self.assertIn('service_tier="fast"', cfg.codex.extra_args)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parse_args(["--best-provider", "--best-account"])

    def test_queuetie_override_configures_both_backends(self) -> None:
        cfg = best_provider_config()
        cfg.queuetie.enabled = True
        override = {"provider": "codex", "spec": '{"model":"gpt-6-astra","model_reasoning_effort":"max"}'}
        with patch("codette.queuetie.subprocess.run", return_value=queuetie_reply(override)):
            selected = task_config(cfg, Path.cwd(), "T1")
        self.assertEqual((selected.codex.model, selected.codex.model_reasoning_effort), ("gpt-6-astra", "max"))
        self.assertEqual((selected.claude.model, selected.claude.effort), ("claude-fable-5-1", "max"))


class LoopTests(unittest.TestCase):
    def test_turn_switches_provider_and_hands_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = best_provider_config()
            cfg.provider_selector, _ = selector(
                claude=[[account("max_20x", 90)], [account("max_20x", 90, usable=False)]],
                codex=[[account("pro", 10)], [account("pro", 10)]],
            )
            seen = []
            responses = iter(["T1", "started", "y", "moved", "committed", "no_task"])

            class Runner:
                def run(self, agent, work_dir, prompt, state, stop_controller, verbose):
                    backend = "claude" if isinstance(agent, ClaudeConfig) else "codex"
                    seen.append((backend, prompt.startswith(HANDOFF_NOTE)))
                    if len(seen) == 2:
                        state.session_id = "claude-session"
                        raise ProviderExhaustedError(
                            "claude", "No Claude account is usable.", depleted=False, session_limited=True
                        )
                    return next(responses)

            state = SessionState(backend="claude")
            with redirect_stdout(io.StringIO()), quiet():
                rc = run_loop(
                    cfg,
                    Path(td),
                    state,
                    StopController(),
                    Runner(),
                    max_tasks=1,
                    verbose=False,
                    loop_state=LoopState(),
                    commit_scope_guardrail=False,
                )
        self.assertEqual(rc, 0)
        self.assertEqual(seen[:4], [("claude", False), ("claude", False), ("codex", True), ("codex", False)])
        self.assertEqual(state.backend, "codex")
        self.assertTrue(cfg.provider_selector.return_to_claude)


if __name__ == "__main__":
    unittest.main()
