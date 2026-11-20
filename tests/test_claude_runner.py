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
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.burn_down import main
from codette.checkpoint import CheckpointStore, PersistedRunState
from codette.claude_runner import (
    SubprocessClaudeRunner,
    parse_usage_reset_time,
    agent_command_mode,
    build_claude_command,
    claude_assistant_text,
    claude_failure_kind,
    make_runner,
)
from codette.cli import apply_cli_overrides, parse_args
from codette.codex_runner import (
    MockCodexRunner,
    ProviderExhaustedError,
    SessionState,
    SubprocessCodexRunner,
    excluded_accounts,
)
from codette.common import CodetteError, StopAfterTurn, StopController
from codette.config import ClaudeConfig, load_config
from codette.queuetie import task_config

# Emits stream-json events modelled on `claude -p --output-format stream-json --verbose`.
# Each scripted reply is {"text": ...} or {"error": code, "status": http_status, "text": ...};
# "resets_at" adds a rejected rate_limit_event with that epoch reset time, and "limit_type" its rateLimitType.
# "refusal" emits that system event (e.g. model_refusal_no_fallback) after the reply; "hang" then sleeps,
# as Claude Code would while a fallback model keeps working.
FAKE_CLAUDE = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys, uuid
    root = os.environ["FAKE_CLAUDE_DIR"]
    replies = json.load(open(os.path.join(root, "replies.json")))
    counter = os.path.join(root, "count")
    index = int(open(counter).read()) if os.path.exists(counter) else 0
    open(counter, "w").write(str(index + 1))
    prompt = sys.stdin.read()
    argv = sys.argv[1:]
    with open(os.path.join(root, "calls.jsonl"), "a") as fh:
        fh.write(json.dumps({{"argv": argv, "prompt": prompt, "cwd": os.getcwd(),
                             "account": os.environ.get("FAKE_ACCOUNT"),
                             "no_refusal_fallback": os.environ.get("CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK")}}) + "\\n")
    reply = replies[min(index, len(replies) - 1)]
    session = argv[argv.index("--resume") + 1] if "--resume" in argv else "sess-" + str(index)
    emit = lambda event: print(json.dumps(event), flush=True)
    print("[claude-code:diagnostic] not json", flush=True)
    emit({{"type": "system", "subtype": "init", "session_id": session}})
    if reply.get("work"):
        emit({{"type": "user", "session_id": session,
              "message": {{"content": [{{"type": "tool_result", "content": "ran"}}]}}}})
    if "resets_at" in reply:
        emit({{"type": "rate_limit_event", "session_id": session,
              "rate_limit_info": {{"status": "rejected", "resetsAt": reply["resets_at"],
                                   "rateLimitType": reply.get("limit_type")}}}})
    assistant = {{"type": "assistant", "session_id": session,
                 "message": {{"content": [{{"type": "thinking", "thinking": ""}},
                                          {{"type": "text", "text": reply.get("text", "")}}]}}}}
    if "error" in reply:
        assistant["error"] = reply["error"]
    emit(assistant)
    if "refusal" in reply:
        emit(dict(reply["refusal"], type="system", session_id=session))
        if reply.get("hang"):
            import time
            time.sleep(60)
    is_error = "error" in reply
    emit({{"type": "result", "subtype": "success", "is_error": is_error, "session_id": session,
          "result": reply.get("text", ""), "api_error_status": reply.get("status")}})
    sys.exit(1 if is_error else 0)
    """
)


# Stands in for `claude-account`: `best` prints the next scripted name from best.json (null means no
# usable account), `status --json ... NAME` reports NAME as usable unless status.json maps it to false
# (or to an error string), and `run NAME -- ARGS` execs $CLAUDE_BIN with FAKE_ACCOUNT=NAME. Every call's
# arguments are appended to helper.jsonl.
FAKE_ACCOUNT_HELPER = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys
    root = os.environ["FAKE_CLAUDE_DIR"]
    if sys.argv[1] != "run":
        with open(os.path.join(root, "helper.jsonl"), "a") as fh:
            fh.write(json.dumps(sys.argv[1:]) + "\\n")
    if sys.argv[1] == "status":
        path = os.path.join(root, "status.json")
        usable = json.load(open(path)) if os.path.exists(path) else {{}}
        name = sys.argv[-1]
        value = usable.get(name, True)
        error = value if isinstance(value, str) else None
        print(json.dumps({{"accounts": [{{"name": name, "usable": value is True, "error": error}}]}}))
        sys.exit(0)
    if sys.argv[1] == "best":
        picks = json.load(open(os.path.join(root, "best.json")))
        counter = os.path.join(root, "best_count")
        index = int(open(counter).read()) if os.path.exists(counter) else 0
        open(counter, "w").write(str(index + 1))
        pick = picks[min(index, len(picks) - 1)]
        if pick is None:
            print("claude-account: error: No managed Claude Code account is currently usable.", file=sys.stderr)
            sys.exit(2)
        print(pick)
        sys.exit(0)
    assert sys.argv[1] == "run" and sys.argv[3] == "--", sys.argv
    os.environ["FAKE_ACCOUNT"] = sys.argv[2]
    binary = os.environ["CLAUDE_BIN"]
    os.execv(binary, [binary, *sys.argv[4:]])
    """
)


class FakeClaude:
    def __init__(self, root: Path, replies: list[dict]) -> None:
        self.root = root
        self.binary = root / "claude"
        self.binary.write_text(FAKE_CLAUDE.format(python=sys.executable))
        self.binary.chmod(self.binary.stat().st_mode | stat.S_IEXEC)
        (root / "replies.json").write_text(json.dumps(replies))
        self._env = patch.dict(os.environ, {"FAKE_CLAUDE_DIR": str(root)})

    def __enter__(self) -> FakeClaude:
        self._env.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._env.stop()

    def calls(self) -> list[dict]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]


def run_turn(claude: ClaudeConfig, work_dir: Path, prompt: str, state: SessionState) -> str:
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        return SubprocessClaudeRunner().run(claude, work_dir, prompt, state, StopController(), False)


class ClaudeCommandTests(unittest.TestCase):
    def test_fresh_command_carries_options_and_no_prompt(self) -> None:
        claude = ClaudeConfig(
            binary="/bin/claude",
            model="opus",
            effort="max",
            permission_mode="acceptEdits",
            dangerously_skip_permissions=True,
            no_session_persistence=True,
            extra_args=["--allowedTools", "Edit"],
        )
        self.assertEqual(
            build_claude_command(claude, SessionState()),
            [
                "/bin/claude", "-p", "--output-format", "stream-json", "--verbose",
                "--model", "opus", "--effort", "max", "--permission-mode", "acceptEdits",
                "--dangerously-skip-permissions", "--no-session-persistence", "--allowedTools", "Edit",
            ],
        )

    def test_session_selection(self) -> None:
        sticky = ClaudeConfig(sticky_session=True, initial_session_id="init")
        state = SessionState()
        self.assertEqual(build_claude_command(sticky, state)[-2:], ["--resume", "init"])
        state.consumed_initial_resume = True
        self.assertNotIn("--resume", build_claude_command(sticky, state))
        state.session_id = "live"
        self.assertEqual(build_claude_command(sticky, state)[-2:], ["--resume", "live"])
        self.assertIn("--continue", build_claude_command(ClaudeConfig(sticky_session=True, resume_last_session=True), SessionState()))
        # Non-sticky sessions never resume, even with a known session id.
        self.assertNotIn("--resume", build_claude_command(ClaudeConfig(), SessionState(session_id="x")))

    def test_command_mode(self) -> None:
        cfg = make_config(backend="claude", claude={"sticky_session": True})
        state = SessionState()
        self.assertEqual(agent_command_mode(cfg, state), "exec")
        state.session_id = "s"
        self.assertEqual(agent_command_mode(cfg, state), "resume")
        cfg.codex.mock_responses_file = Path("mock.json")
        self.assertEqual(agent_command_mode(cfg, state), "mock")

    def test_assistant_text_and_failure_kinds(self) -> None:
        event = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash"}, {"type": "text", "text": "a"}, {"type": "text", "text": "b"},
        ]}}
        self.assertEqual(claude_assistant_text(event), "a\nb")
        self.assertIsNone(claude_assistant_text({"type": "assistant", "message": {"content": [{"type": "text", "text": " "}]}}))
        self.assertIsNone(claude_assistant_text({"type": "result"}))
        self.assertEqual(claude_failure_kind("overloaded", None, ""), "capacity")
        self.assertEqual(claude_failure_kind(None, 529, ""), "capacity")
        self.assertEqual(claude_failure_kind(None, None, "Server is overloaded"), "capacity")
        self.assertEqual(
            claude_failure_kind(None, None, "API Error: Can\u2019t reach the API server \u2014 check your internet or DNS (EAI_AGAIN)"),
            "capacity",
        )
        self.assertEqual(claude_failure_kind(None, None, "fetch failed: ECONNRESET"), "capacity")
        self.assertEqual(claude_failure_kind("rate_limit", 429, ""), "usage")
        self.assertEqual(claude_failure_kind("model_not_found", 404, "no such model"), "other")
        self.assertEqual(claude_failure_kind(None, None, "You\u2019ve hit your session limit"), "usage")
        self.assertEqual(claude_failure_kind("authentication_failed", 401, "Failed to authenticate."), "auth")
        self.assertEqual(claude_failure_kind(None, 401, "OAuth access token is invalid."), "auth")
        expired = (
            "Failed to authenticate: this login reached its time limit and cannot be renewed. Run `claude auth "
            "login` to sign in again, or use `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN for unattended jobs"
        )
        self.assertEqual(claude_failure_kind(None, None, expired), "auth")

    def test_parse_usage_reset_time(self) -> None:
        la = ZoneInfo("America/Los_Angeles")
        now = datetime(2026, 10, 1, 19, 0, tzinfo=la)
        cases = {
            "resets 8:40pm (America/Los_Angeles)": datetime(2026, 10, 1, 20, 40, tzinfo=la),
            "resets 6pm (America/Los_Angeles)": datetime(2026, 10, 2, 18, 0, tzinfo=la),
            "resets 12am (America/Los_Angeles)": datetime(2026, 10, 2, 0, 0, tzinfo=la),
            "resets Oct 3, 8pm (America/Los_Angeles)": datetime(2026, 10, 3, 20, 0, tzinfo=la),
            "resets Jan 2 at 9am (America/Los_Angeles)": datetime(2027, 1, 2, 9, 0, tzinfo=la),
            "resets 8:40pm (UTC)": datetime(2026, 10, 2, 20, 40, tzinfo=ZoneInfo("UTC")),
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                self.assertEqual(parse_usage_reset_time(message, now), expected.timestamp())
        self.assertIsNone(parse_usage_reset_time("limit hit", now))
        self.assertIsNone(parse_usage_reset_time("resets 8:75pm", now))
        self.assertIsNotNone(parse_usage_reset_time("resets 8pm (Not/AZone)", now))

    def test_make_runner_selects_backend(self) -> None:
        self.assertIsInstance(make_runner(make_config()), SubprocessCodexRunner)
        self.assertIsInstance(make_runner(make_config(backend="claude")), SubprocessClaudeRunner)
        self.assertIsInstance(
            make_runner(make_config(backend="claude", codex={"mock_responses_file": Path("m")})), MockCodexRunner
        )

    def test_mock_runner_serves_claude_backend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mock = Path(td) / "mock.json"
            mock.write_text('["first", "second"]')
            cfg = make_config(backend="claude", codex={"mock_responses_file": mock})
            runner = make_runner(cfg)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(
                    runner.run(cfg.agent, Path(td), "p", SessionState(), StopController(), False), "first"
                )


class ClaudeSubprocessTests(unittest.TestCase):
    def test_turn_sends_prompt_on_stdin_and_sticks_to_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with FakeClaude(root, [{"text": "first"}, {"text": "second"}]) as fake:
                claude = ClaudeConfig(binary=str(fake.binary), sticky_session=True, model="sonnet")
                state = SessionState()
                self.assertEqual(run_turn(claude, root, "--looks like a flag", state), "first")
                self.assertEqual(state.session_id, "sess-0")
                self.assertEqual(run_turn(claude, root, "again", state), "second")
                calls = fake.calls()
        self.assertEqual(calls[0]["prompt"], "--looks like a flag")
        self.assertNotIn("--resume", calls[0]["argv"])
        self.assertIn("--model", calls[0]["argv"])
        self.assertEqual(Path(calls[0]["cwd"]).resolve(), root.resolve())
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--resume") + 1], "sess-0")
        self.assertEqual(state.session_id, "sess-0")

    def test_text_output_mode_streams_reply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with FakeClaude(root, [{"text": "streamed reply"}]) as fake:
                claude = ClaudeConfig(binary=str(fake.binary), output_mode="text")
                chunks: list[str] = []
                state = SessionState(live_output_callback=chunks.append, suppress_console_stream=True)
                self.assertEqual(run_turn(claude, root, "p", state), "streamed reply")
        self.assertEqual(chunks, ["streamed reply\n"])

    def test_non_retryable_error_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with FakeClaude(root, [{"error": "model_not_found", "status": 404, "text": "bad model"}]) as fake:
                claude = ClaudeConfig(binary=str(fake.binary))
                with self.assertRaisesRegex(CodetteError, "claude -p failed \\(1\\): bad model"):
                    run_turn(claude, root, "p", SessionState())
                self.assertEqual(len(fake.calls()), 1)

    def test_usage_limit_raises_when_retry_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with FakeClaude(root, [{"error": "rate_limit", "status": 429, "text": "limit hit"}]) as fake:
                claude = ClaudeConfig(binary=str(fake.binary), usage_limit_retry=False)
                with self.assertRaisesRegex(CodetteError, "usage limit"):
                    run_turn(claude, root, "p", SessionState())
                self.assertEqual(len(fake.calls()), 1)

    def usage_retry(self, replies: list[dict], now: float = 1_000_000.0, **claude):
        """Run one turn against scripted replies with time frozen; returns (reply, waits, calls, stderr)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stderr = io.StringIO()
            with (
                FakeClaude(root, replies) as fake,
                patch("codette.claude_runner._wait_for_capacity_retry") as wait,
                patch("codette.claude_runner.time.time", return_value=now),
                redirect_stdout(io.StringIO()),
                redirect_stderr(stderr),
            ):
                config = ClaudeConfig(binary=str(fake.binary), sticky_session=True, **claude)
                reply = SubprocessClaudeRunner().run(config, root, "p", SessionState(), StopController(), False)
                calls = fake.calls()
        return reply, [c.args[0] for c in wait.call_args_list], calls, stderr.getvalue()

    def test_usage_limit_waits_until_reported_reset_then_resumes_session(self) -> None:
        limit = {"error": "rate_limit", "status": 429, "text": "You've hit your session limit", "resets_at": 1_003_600}
        reply, waits, calls, stderr = self.usage_retry([limit, {"text": "ok"}])
        self.assertEqual(reply, "ok")
        self.assertEqual(len(waits), 1)
        self.assertTrue(3600 + 30 <= waits[0] <= 3600 + 90, waits)
        self.assertEqual([c["prompt"] for c in calls], ["p", "p"])
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--resume") + 1], "sess-0")
        self.assertIn("waiting until about", stderr)
        self.assertEqual(stderr.count("usage limit reached"), 1)

    def test_usage_limit_reset_parsed_from_message(self) -> None:
        now = datetime(2026, 10, 1, 19, 0, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()
        limit = {
            "error": "rate_limit",
            "text": "You\u2019ve hit your session limit \u00b7 resets 8:40pm (America/Los_Angeles)",
        }
        _reply, waits, _calls, _stderr = self.usage_retry([limit, {"text": "ok"}], now=now)
        self.assertTrue(100 * 60 + 30 <= waits[0] <= 100 * 60 + 90, waits)

    def test_usage_limit_without_reset_backs_off_exponentially(self) -> None:
        limit = {"text": "You've hit your session limit"}
        limit_error = {"error": "rate_limit", **limit}
        _reply, waits, calls, _stderr = self.usage_retry([limit_error, limit_error, limit_error, {"text": "ok"}])
        self.assertEqual(len(calls), 4)
        self.assertTrue(60 <= waits[0] <= 90 and 120 <= waits[1] <= 180 and 240 <= waits[2] <= 360, waits)

    def test_billing_error_without_reset_is_not_retried(self) -> None:
        with self.assertRaisesRegex(CodetteError, "usage limit reached; claude -p failed \\(1\\): no credits"):
            self.usage_retry([{"error": "billing_error", "status": 400, "text": "no credits"}, {"text": "ok"}])

    def test_usage_wait_honours_stop_request(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            limit = {"error": "rate_limit", "status": 429, "text": "limit", "resets_at": 4_000_000_000}
            with FakeClaude(root, [limit]) as fake, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                stop = StopController()
                with patch("codette.codex_runner.time.sleep", side_effect=lambda _s: stop.handle_sigint(2, None)):
                    with self.assertRaises(StopAfterTurn):
                        SubprocessClaudeRunner().run(
                            ClaudeConfig(binary=str(fake.binary)), root, "p", SessionState(), stop, False
                        )
                self.assertEqual(len(fake.calls()), 1)

    def account_run(
        self, replies: list[dict], best: list[str | None], turns: int = 1, state: SessionState | None = None, **claude
    ):
        """Run turns through a fake account helper with time frozen; returns (replies, waits, calls, bests, stderr)."""
        now = 1_000_000.0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            helper = root / "account"
            helper.write_text(FAKE_ACCOUNT_HELPER.format(python=sys.executable))
            helper.chmod(helper.stat().st_mode | stat.S_IEXEC)
            (root / "best.json").write_text(json.dumps(best))
            stderr = io.StringIO()
            with (
                FakeClaude(root, replies) as fake,
                patch.dict(os.environ, {"CODETTE_CLAUDE_ACCOUNT_COMMAND": str(helper)}),
                patch("codette.claude_runner._wait_for_capacity_retry") as wait,
                patch("codette.claude_runner.time.time", return_value=now),
                redirect_stdout(io.StringIO()),
                redirect_stderr(stderr),
            ):
                config = ClaudeConfig(binary=str(fake.binary), sticky_session=True, **claude)
                runner, state = SubprocessClaudeRunner(), state or SessionState()
                results = [runner.run(config, root, "p", state, StopController(), False) for _ in range(turns)]
                calls = fake.calls()
            best_count = root / "best_count"
            bests = int(best_count.read_text()) if best_count.exists() else 0
        return results, [c.args[0] for c in wait.call_args_list], calls, bests, stderr.getvalue()

    def test_best_account_rotates_on_usage_limit_and_resumes_session(self) -> None:
        limit = {"error": "rate_limit", "status": 429, "text": "You've hit your session limit", "resets_at": 1_003_600}
        results, waits, calls, bests, stderr = self.account_run(
            [limit, {"text": "ok"}, {"text": "again"}], ["a", "b"], turns=2, best_account=True
        )
        self.assertEqual(results, ["ok", "again"])
        self.assertEqual(waits, [])
        self.assertEqual([c["account"] for c in calls], ["a", "b", "b"])
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--resume") + 1], "sess-0")
        self.assertEqual(bests, 2)
        self.assertIn("Claude account a hit its usage limit; re-querying best", stderr)

    def test_no_usable_account_waits_then_requeries_best(self) -> None:
        limit = {"error": "rate_limit", "status": 429, "text": "limit", "resets_at": 1_100_000}
        results, waits, calls, bests, stderr = self.account_run(
            [limit, {"text": "ok"}], ["a", None, "a"], best_account=True
        )
        self.assertEqual(results, ["ok"])
        self.assertEqual(len(waits), 1)
        self.assertTrue(60 <= waits[0] <= 90, waits)
        self.assertEqual([c["account"] for c in calls], ["a", "a"])
        self.assertEqual(bests, 3)
        self.assertIn("No Claude accounts are currently usable", stderr)

    def test_no_usable_account_wait_is_bounded_by_known_reset(self) -> None:
        limit = {"error": "rate_limit", "status": 429, "text": "limit", "resets_at": 1_000_001}
        with patch("codette.claude_runner.random.uniform", side_effect=lambda low, _high: low):
            _results, waits, _calls, _bests, _stderr = self.account_run(
                [limit, {"text": "ok"}], ["a", None, "a"], best_account=True
            )
        self.assertEqual(waits, [1 + 30])

    def test_best_choosing_an_account_that_already_failed_waits_like_no_usable_account(self) -> None:
        # e.g. a per-model weekly limit that `claude-account best` does not rank.
        limit = {"error": "rate_limit", "status": 429, "text": "limit", "resets_at": 1_500_000}
        results, waits, calls, bests, stderr = self.account_run(
            [limit, limit, {"text": "ok"}], ["a"], best_account=True
        )
        self.assertEqual(results, ["ok"])
        self.assertEqual(len(waits), 2)
        self.assertTrue(60 <= waits[0] <= 90 and 120 <= waits[1] <= 180, waits)
        self.assertEqual([c["account"] for c in calls], ["a", "a", "a"])
        self.assertEqual(bests, 5)
        self.assertIn("best chose a, which hit its usage limit during this turn", stderr)

    def test_best_choosing_an_account_with_billing_error_stops(self) -> None:
        billing = {"error": "billing_error", "status": 400, "text": "no credits"}
        with self.assertRaisesRegex(CodetteError, "usage limit reached; claude -p failed \\(1\\): no credits"):
            self.account_run([billing, {"text": "ok"}], ["a"], best_account=True)

    def test_billing_error_rotates_to_another_account(self) -> None:
        billing = {"error": "billing_error", "status": 400, "text": "no credits"}
        results, waits, calls, _bests, _stderr = self.account_run(
            [billing, {"text": "ok"}], ["a", "b"], best_account=True
        )
        self.assertEqual(results, ["ok"])
        self.assertEqual(waits, [])
        self.assertEqual([c["account"] for c in calls], ["a", "b"])

    def test_named_account_runs_through_helper_without_rotation(self) -> None:
        limit = {"error": "rate_limit", "status": 429, "text": "limit", "resets_at": 1_003_600}
        results, waits, calls, bests, _stderr = self.account_run([limit, {"text": "ok"}], ["a"], account_name="w")
        self.assertEqual(results, ["ok"])
        self.assertEqual(len(waits), 1)
        self.assertEqual([c["account"] for c in calls], ["w", "w"])
        self.assertEqual(bests, 0)

    def test_signed_out_account_is_skipped_until_its_retry_time(self) -> None:
        expired = {
            "error": "unknown",
            "text": "Failed to authenticate: this login reached its time limit and cannot be renewed.",
        }
        state = SessionState()
        results, waits, calls, _bests, stderr = self.account_run(
            [expired, {"text": "ok"}], ["a", "b"], state=state, best_account=True
        )
        self.assertEqual(results, ["ok"])
        self.assertEqual(waits, [])
        self.assertEqual([c["account"] for c in calls], ["a", "b"])
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--resume") + 1], "sess-0")
        self.assertEqual(state.signed_out_accounts, {("claude", "a"): 1_000_000.0 + 30 * 60})
        self.assertIn("Claude account a cannot sign in; skipping it for 30m", stderr)
        config = ClaudeConfig(binary="claude", best_account=True)
        with patch("codette.codex_runner.time.time", return_value=1_000_000.0 + 29 * 60):
            self.assertEqual(excluded_accounts(config, state), ["a"])
        with patch("codette.codex_runner.time.time", return_value=1_000_000.0 + 30 * 60):
            self.assertEqual(excluded_accounts(config, state), [])

    def test_signed_out_account_hands_over_to_provider_selection(self) -> None:
        expired = {"error": "authentication_failed", "status": 401, "text": "Failed to authenticate."}
        with self.assertRaisesRegex(ProviderExhaustedError, "Claude account a cannot sign in") as caught:
            self.account_run([expired], ["a"], best_account=True, best_provider=True)
        self.assertTrue(caught.exception.depleted)

    def test_signed_out_without_rotation_waits_and_retries(self) -> None:
        expired = {"error": "authentication_failed", "status": 401, "text": "Failed to authenticate."}
        results, waits, calls, _bests, stderr = self.account_run([expired, expired, {"text": "ok"}], ["a"])
        self.assertEqual(results, ["ok"])
        self.assertEqual(waits, [300.0, 300.0])
        self.assertEqual(len(calls), 3)
        self.assertIn("Claude cannot sign in; sign in again (`claude auth login`). Retrying this turn in 5m", stderr)

    def test_no_usable_account_raises_when_retry_disabled(self) -> None:
        with self.assertRaisesRegex(CodetteError, "currently usable"):
            self.account_run([{"text": "ok"}], [None], best_account=True, usage_limit_retry=False)

    def test_without_account_selection_runs_claude_directly(self) -> None:
        _results, _waits, calls, bests, _stderr = self.account_run([{"text": "ok"}], ["a"])
        self.assertEqual([c["account"] for c in calls], [None])
        self.assertEqual(bests, 0)

    def test_capacity_error_retries_turn_in_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            replies = [{"error": "overloaded", "status": 529, "text": "Overloaded"}, {"text": "ok"}]
            with FakeClaude(root, replies) as fake, patch("codette.claude_runner._wait_for_capacity_retry") as wait:
                claude = ClaudeConfig(binary=str(fake.binary), sticky_session=True)
                state = SessionState()
                self.assertEqual(run_turn(claude, root, "p", state), "ok")
                calls = fake.calls()
        wait.assert_called_once()
        self.assertEqual([c["prompt"] for c in calls], ["p", "p"])
        self.assertEqual(calls[1]["argv"][calls[1]["argv"].index("--resume") + 1], "sess-0")

    def test_network_errors_retry_until_the_turn_succeeds(self) -> None:
        network = {"error": "unknown", "text": "API Error: Can\u2019t reach the API server \u2014 check your internet or DNS (EAI_AGAIN)"}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with (
                FakeClaude(root, [network] * 40 + [{"text": "ok"}]) as fake,
                patch("codette.claude_runner._wait_for_capacity_retry") as wait,
            ):
                claude = ClaudeConfig(binary=str(fake.binary), sticky_session=True)
                self.assertEqual(run_turn(claude, root, "p", SessionState()), "ok")
                self.assertEqual(len(fake.calls()), 41)
        delays = [c.args[0] for c in wait.call_args_list]
        # Far beyond the old 900s window, with each delay capped at 60-120s.
        self.assertGreater(sum(delays), 900)
        self.assertTrue(all(5 <= d <= 120 for d in delays), delays)

    def test_capacity_backoff_restarts_after_an_attempt_that_did_work(self) -> None:
        overloaded = {"error": "overloaded", "status": 529, "text": "Overloaded"}
        replies = [overloaded, overloaded, dict(overloaded, work=True), {"text": "ok"}]
        with (
            tempfile.TemporaryDirectory() as td,
            patch("codette.codex_runner.random.uniform", side_effect=lambda low, _high: low),
            patch("codette.claude_runner._wait_for_capacity_retry") as wait,
        ):
            root = Path(td)
            with FakeClaude(root, replies) as fake:
                self.assertEqual(run_turn(ClaudeConfig(binary=str(fake.binary)), root, "p", SessionState()), "ok")
        self.assertEqual([c.args[0] for c in wait.call_args_list], [5, 10, 5])

    def test_rejects_codex_config(self) -> None:
        with self.assertRaisesRegex(CodetteError, "non-Claude"):
            SubprocessClaudeRunner().run(make_config().codex, Path("."), "p", SessionState(), StopController(), False)


class ClaudeConfigTests(unittest.TestCase):
    def write(self, root: Path, body: str) -> Path:
        path = root / "codette.toml"
        prompts = "\n".join(
            f'{key} = "{key}"' for key in ("derive_task_id", "initial", "is_done", "keep_going", "move_to_done", "commit")
        )
        path.write_text(f"{body}\n[prompts]\n{prompts}\n")
        return path

    def test_loads_backend_and_claude_table(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = load_config(self.write(Path(td), textwrap.dedent(
                """\
                backend = "claude"
                [claude]
                binary = "/opt/claude"
                model = "opus"
                effort = "high"
                dangerously_skip_permissions = true
                sticky_session = true
                output_mode = "text"
                extra_args = ["--add-dir", "../shared"]
                """
            )))
        self.assertEqual(cfg.backend, "claude")
        self.assertIs(cfg.agent, cfg.claude)
        self.assertEqual(
            (cfg.claude.binary, cfg.claude.model, cfg.claude.effort, cfg.claude.output_mode),
            ("/opt/claude", "opus", "high", "text"),
        )
        self.assertTrue(cfg.claude.dangerously_skip_permissions and cfg.claude.sticky_session)
        self.assertEqual(cfg.claude.extra_args, ["--add-dir", "../shared"])

    def test_defaults_to_codex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = load_config(self.write(Path(td), ""))
        self.assertEqual(cfg.backend, "codex")
        self.assertIs(cfg.agent, cfg.codex)
        self.assertEqual(cfg.claude, ClaudeConfig())

    def test_invalid_values(self) -> None:
        cases = {
            'backend = "gemini"': "backend must be one of",
            '[claude]\noutput_mode = "xml"': "claude.output_mode",
            '[claude]\nsticky_session = true\nresume_last_session = true\ninitial_session_id = "x"': "cannot both",
            "[claude]\nresume_last_session = true": "sticky_session must be true",
            "[claude]\nsticky_session = true\nno_session_persistence = true": "no_session_persistence",
            'claude = "x"': "claude must be a TOML table",
        }
        for body, message in cases.items():
            with self.subTest(body=body), tempfile.TemporaryDirectory() as td:
                with self.assertRaisesRegex(CodetteError, message):
                    load_config(self.write(Path(td), body))


class ClaudeCliTests(unittest.TestCase):
    def apply(self, argv: list[str], **config):
        cfg = make_config(**config)
        apply_cli_overrides(cfg, parse_args(argv))
        return cfg

    def test_backend_flag_routes_session_and_effort(self) -> None:
        cfg = self.apply(
            ["--backend", "claude", "--session-id", "abc", "--reasoning-effort", "max"],
            claude={"no_session_persistence": True},
        )
        self.assertEqual(cfg.backend, "claude")
        self.assertEqual(cfg.claude.initial_session_id, "abc")
        self.assertTrue(cfg.claude.sticky_session)
        self.assertFalse(cfg.claude.no_session_persistence)
        self.assertEqual(cfg.claude.effort, "max")
        self.assertIsNone(cfg.codex.initial_session_id)
        self.assertIsNone(cfg.codex.model_reasoning_effort)

    def test_codex_only_flags_rejected_for_claude(self) -> None:
        for flag in (["--fast"], ["--very-fast"]):
            with self.subTest(flag=flag), self.assertRaisesRegex(CodetteError, "only apply to the codex backend"):
                self.apply(flag, backend="claude")
        self.assertTrue(self.apply(["--best-account"]).codex.best_account)

    def test_account_flags_apply_to_active_backend(self) -> None:
        cfg = self.apply(["--best-account"], backend="claude")
        self.assertTrue(cfg.claude.best_account)
        self.assertFalse(cfg.codex.best_account)
        cfg = self.apply(["--account-name", " w "], backend="claude")
        self.assertEqual((cfg.claude.account_name, cfg.claude.best_account), ("w", False))
        self.assertIsNone(cfg.codex.account_name)


class ClaudeQueuetieTests(unittest.TestCase):
    def query(self, cfg, override):
        reply = json.dumps({"schema_version": 1, "ok": True, "data": {"model_override": override}})
        with patch("codette.queuetie.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = reply
            return task_config(cfg, Path.cwd(), "T1")

    def config(self):
        cfg = make_config(backend="claude", claude={"model": "sonnet", "effort": "low"})
        cfg.queuetie.enabled = True
        return cfg

    def test_claude_override(self) -> None:
        cfg = self.config()
        selected = self.query(cfg, {"provider": "claude", "spec": '{"model":"claude-opus-5-5[1m]","effort":"max"}'})
        self.assertEqual((selected.claude.model, selected.claude.effort), ("claude-opus-5-5[1m]", "max"))
        self.assertEqual((cfg.claude.model, cfg.claude.effort), ("sonnet", "low"))
        partial = self.query(cfg, {"provider": "claude", "spec": '{"effort":"high"}'})
        self.assertEqual((partial.claude.model, partial.claude.effort), ("sonnet", "high"))

    def test_provider_spec_validation(self) -> None:
        with self.assertRaisesRegex(CodetteError, "must use provider 'codex' or 'claude'"):
            self.query(self.config(), {"provider": "gemini", "spec": '{"model":"gpt"}'})
        with self.assertRaisesRegex(CodetteError, "no claude equivalent"):
            self.query(self.config(), {"provider": "codex", "spec": '{"model":"gpt"}'})
        with self.assertRaisesRegex(CodetteError, "model and/or effort only"):
            self.query(self.config(), {"provider": "claude", "spec": '{"model_reasoning_effort":"max"}'})


class ClaudeEndToEndTests(unittest.TestCase):
    def test_main_runs_task_loop_through_claude(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            (work / "TODO.md").write_text("# TODO\n\n- [ ] T-1 do it\n")
            (work / "DONE.md").write_text("# Done\n\n")
            fake_dir = root / "fake"
            fake_dir.mkdir()
            replies = [{"text": t} for t in ("T-1", "working", "y", "moved", "committed", "no_task")]
            with FakeClaude(fake_dir, replies) as fake:
                config = root / "codette.toml"
                config.write_text(
                    textwrap.dedent(
                        f"""\
                        backend = "claude"
                        [claude]
                        binary = "{fake.binary}"
                        sticky_session = true
                        [ui]
                        transcript_enabled = false
                        [prompts]
                        derive_task_id = "derive"
                        initial = "initial {{task_id}}"
                        is_done = "is_done {{task_id}}"
                        keep_going = "keep_going {{task_id}}"
                        move_to_done = "move {{task_id}}"
                        commit = "commit {{task_id}}"
                        """
                    )
                )
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = main(["--config", str(config), "--work-dir", str(work), "--max-tasks", "1"])
                calls = fake.calls()
            events = [json.loads(line) for line in (work / ".codette_events.jsonl").read_text().splitlines()]
        self.assertEqual(code, 0)
        self.assertEqual(
            [c["prompt"] for c in calls], ["derive", "initial T-1", "is_done T-1", "move T-1", "commit T-1"]
        )
        self.assertTrue(all(c["argv"][c["argv"].index("--resume") + 1] == "sess-0" for c in calls[1:]))
        self.assertEqual([e["codex_command_mode"] for e in events], ["exec"] + ["resume"] * 4)

    def test_checkpoint_records_backend(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cp.json"
            store = CheckpointStore(path)
            store.save(PersistedRunState(session_id="s", backend="claude"))
            self.assertEqual(store.load().backend, "claude")
            path.write_text('{"version": 1, "session_id": "legacy"}')
            self.assertEqual(store.load().backend, "codex")

    def test_checkpoint_session_from_other_backend_is_not_resumed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            (work / "TODO.md").write_text("# TODO\n")
            (work / "DONE.md").write_text("# Done\n")
            CheckpointStore(work / ".codette_checkpoint.json").save(
                PersistedRunState(session_id="codex-thread", consumed_initial_resume=True)
            )
            fake_dir = root / "fake"
            fake_dir.mkdir()
            with FakeClaude(fake_dir, [{"text": "no_task"}]) as fake:
                config = root / "codette.toml"
                config.write_text(
                    f'backend = "claude"\n[claude]\nbinary = "{fake.binary}"\nsticky_session = true\n'
                    '[ui]\ntranscript_enabled = false\n[prompts]\n'
                    + "\n".join(
                        f'{k} = "{k}"'
                        for k in ("derive_task_id", "initial", "is_done", "keep_going", "move_to_done", "commit")
                    )
                    + "\n"
                )
                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    main(["--config", str(config), "--work-dir", str(work)])
                calls = fake.calls()
        self.assertNotIn("--resume", calls[0]["argv"])
        self.assertIn("belongs to the codex backend", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
