from __future__ import annotations

import io
import shutil
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from fake_app_server import FakeAppServer, RpcError, completing_turn, fake_codex_home, thread_result
from test_support import make_config

from codette import codex_app_server
from codette.account_selection import AccountResolution
from codette.cli import apply_cli_overrides, parse_args
from codette.codex_runner import (
    ProviderExhaustedError,
    SessionState,
    SubprocessCodexRunner,
    _codex_failure_kind,
    _ModelCapacityError,
    _ModelUnavailableError,
    _server_session_params,
    _UsageLimitError,
)
from codette.common import CodetteError, StopController


def server_config(**codex: Any):
    cfg = make_config(codex={"transport": "server", "sticky_session": True, **codex})
    return cfg.codex


class ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = fake_codex_home()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        env = patch.dict("os.environ", {"CODEX_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        # Never start a real daemon from a test.
        no_daemon = patch(
            "codette.codex_app_server.subprocess.run", side_effect=AssertionError("tried to start a real daemon")
        )
        no_daemon.start()
        self.addCleanup(no_daemon.stop)
        self.stderr = io.StringIO()

    def serve(self, handlers, home: Path | None = None) -> FakeAppServer:
        server = FakeAppServer(home or self.home, handlers)
        self.addCleanup(server.close)
        return server

    def run_turn(self, codex, state: SessionState, runner: SubprocessCodexRunner | None = None, prompt: str = "p"):
        with redirect_stderr(self.stderr), redirect_stdout(io.StringIO()):
            return (runner or SubprocessCodexRunner()).run(codex, Path("/work"), prompt, state, StopController(), False)


class ServerTurnTests(ServerCase):
    def test_new_session_turn(self) -> None:
        server = self.serve(
            {"thread/start": lambda *_: thread_result("t1"), "turn/start": completing_turn("hello", items=["commandExecution"])}
        )
        codex = server_config(
            model="gpt-6.1-sol",
            model_reasoning_effort="high",
            dangerously_bypass_approvals_and_sandbox=True,
            extra_args=["-c", 'service_tier="fast"', "-c", "foo.bar=3", "--enable", "x"],
        )
        state = SessionState()
        self.assertEqual(self.run_turn(codex, state, prompt="do it"), "hello")
        self.assertEqual(state.session_id, "t1")
        self.assertEqual(server.methods(), ["thread/start", "turn/start"])
        self.assertEqual(
            server.params("thread/start"),
            {
                "cwd": "/work",
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
                "model": "gpt-6.1-sol",
                "config": {"foo.bar": 3, "features.x": True},
                "serviceTier": "fast",
            },
        )
        turn = server.params("turn/start")
        self.assertEqual(
            (turn["threadId"], turn["input"][0]["text"], turn["model"], turn["effort"]),
            ("t1", "do it", "gpt-6.1-sol", "high"),
        )

    def test_sticky_session_resumes(self) -> None:
        server = self.serve({"thread/resume": lambda *_: thread_result("t1"), "turn/start": completing_turn("again")})
        state = SessionState(session_id="t1", consumed_initial_resume=True)
        self.assertEqual(self.run_turn(server_config(), state), "again")
        self.assertEqual(server.params("thread/resume")["threadId"], "t1")
        self.assertTrue(server.params("thread/resume")["excludeTurns"])

    def test_waits_for_a_turn_already_running(self) -> None:
        running = threading.Event()

        def resume(server, connection, params):
            def finish():
                connection.notify("turn/completed", {"threadId": "t1", "turn": {"id": "theirs", "status": "completed"}})
                running.clear()

            running.set()
            threading.Timer(0.3, finish).start()
            return thread_result("t1", "active")

        def turn(server, connection, params):
            self.assertFalse(running.is_set(), "turn started while another was running")
            return completing_turn("mine")(server, connection, params)

        self.serve({"thread/resume": resume, "turn/start": turn})
        state = SessionState(session_id="t1", consumed_initial_resume=True)
        self.assertEqual(self.run_turn(server_config(), state), "mine")
        self.assertIn("already has a turn running", self.stderr.getvalue())

    def test_usage_limit_and_capacity_errors_are_classified(self) -> None:
        for info, expected in (
            ("usageLimitExceeded", _UsageLimitError),
            ("serverOverloaded", _ModelCapacityError),
            ({"responseStreamDisconnected": {"httpStatusCode": None}}, _ModelCapacityError),
            ("badRequest", CodetteError),
        ):
            with self.subTest(info=info):
                home = fake_codex_home()
                self.addCleanup(shutil.rmtree, home, ignore_errors=True)
                error = {"message": f"failed: {info}", "codexErrorInfo": info}
                self.serve(
                    {"thread/start": lambda *_: thread_result("t1"), "turn/start": completing_turn(status="failed", error=error)},
                    home,
                )
                with (
                    patch.dict("os.environ", {"CODEX_HOME": str(home)}),
                    patch("codette.codex_runner.save_failure_output", return_value=""),
                    redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(CodetteError) as caught:
                        SubprocessCodexRunner()._run_once(
                            server_config(), Path("/work"), "p", SessionState(), StopController(), False
                        )
                self.assertIs(type(caught.exception), expected)
                self.assertIn(f"failed: {info}", str(caught.exception))

    def test_capacity_error_retries_the_turn(self) -> None:
        attempts = []

        def turn(server, connection, params):
            attempts.append(1)
            if len(attempts) == 1:
                return completing_turn(status="failed", error={"message": "busy", "codexErrorInfo": "serverOverloaded"})(
                    server, connection, params
                )
            return completing_turn("ok")(server, connection, params)

        self.serve({"thread/start": lambda *_: thread_result("t1"), "thread/resume": lambda *_: thread_result("t1"), "turn/start": turn})
        with patch("codette.codex_runner._wait_for_capacity_retry"):
            self.assertEqual(self.run_turn(server_config(), SessionState()), "ok")
        self.assertEqual(len(attempts), 2)

    def test_interrupted_elsewhere_stops(self) -> None:
        self.serve({"thread/start": lambda *_: thread_result("t1"), "turn/start": completing_turn(status="interrupted")})
        with self.assertRaises(CodetteError) as caught:
            self.run_turn(server_config(), SessionState())
        self.assertIn("interrupted outside Codette", str(caught.exception))

    def test_keyboard_interrupt_interrupts_the_daemon_turn(self) -> None:
        server = self.serve(
            {
                "thread/start": lambda *_: thread_result("t1"),
                "turn/start": lambda *_: {"turn": {"id": "turn-1", "status": "inProgress"}},
                "turn/interrupt": lambda *_: {},
            }
        )
        original = codex_app_server.AppServerConnection.messages
        calls = []

        def messages(connection, timeout):
            calls.append(1)
            if len(calls) > 1:
                raise KeyboardInterrupt
            return original(connection, timeout)

        with patch.object(codex_app_server.AppServerConnection, "messages", messages):
            with self.assertRaises(KeyboardInterrupt):
                self.run_turn(server_config(), SessionState())
        self.assertEqual(server.params("turn/interrupt"), {"threadId": "t1", "turnId": "turn-1"})

    def test_unexpected_server_requests_are_declined(self) -> None:
        def turn(server, connection, params):
            connection.send({"id": 99, "method": "item/commandExecution/requestApproval", "params": {"threadId": "t1"}})
            return completing_turn("ok")(server, connection, params)

        self.serve({"thread/start": lambda *_: thread_result("t1"), "turn/start": turn})
        self.assertEqual(self.run_turn(server_config(), SessionState()), "ok")
        self.assertIn("Declined an unexpected Codex app-server request", self.stderr.getvalue())

    def test_rotating_accounts_releases_the_session_from_the_previous_daemon(self) -> None:
        other = fake_codex_home()
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        first = self.serve(
            {
                "thread/start": lambda *_: thread_result("t1"),
                "turn/start": completing_turn("one"),
                "thread/read": lambda *_: thread_result("t1", "idle"),
                "thread/archive": lambda *_: {},
                "thread/unarchive": lambda *_: thread_result("t1", "notLoaded"),
            }
        )
        second = self.serve({"thread/resume": lambda *_: thread_result("t1"), "turn/start": completing_turn("two")}, other)
        codex = server_config(best_account=True)
        runner, state = SubprocessCodexRunner(), SessionState()
        homes = iter([AccountResolution(self.home, name="a"), AccountResolution(other, name="b")])
        with patch("codette.codex_runner.resolve_codex_account", side_effect=lambda **_: next(homes)):
            self.assertEqual(self.run_turn(codex, state, runner), "one")
            runner._best_account = None  # as after a usage limit
            self.assertEqual(self.run_turn(codex, state, runner), "two")
        self.assertEqual(first.methods(), ["thread/start", "turn/start", "thread/read", "thread/archive", "thread/unarchive"])
        self.assertEqual(second.methods(), ["thread/resume", "turn/start"])

    def test_daemon_is_started_when_not_running(self) -> None:
        started = []

        def start(cmd, **kwargs):
            started.append((cmd, kwargs["env"]["CODEX_HOME"]))
            self.serve({"thread/start": lambda *_: thread_result("t1"), "turn/start": completing_turn("ok")})
            return MagicMock(returncode=0)

        with patch("codette.codex_app_server.subprocess.run", side_effect=start):
            self.assertEqual(self.run_turn(server_config(binary="/bin/codex"), SessionState()), "ok")
        self.assertEqual(started, [(["/bin/codex", "app-server", "daemon", "start"], str(self.home))])

    def test_resume_last_session_is_rejected(self) -> None:
        codex = server_config(resume_last_session=True)
        with self.assertRaises(CodetteError) as caught:
            self.run_turn(codex, SessionState())
        self.assertIn("resume_last_session is not supported", str(caught.exception))

    def test_unsupported_extra_args_are_rejected(self) -> None:
        with self.assertRaises(CodetteError) as caught:
            _server_session_params(server_config(extra_args=["--search"]), Path("/work"))
        self.assertIn("'--search' is not supported", str(caught.exception))

    def test_open_failure_is_reported(self) -> None:
        def resume(*_):
            raise RpcError("no rollout found for thread id t9")

        self.serve({"thread/resume": resume})
        with self.assertRaises(CodetteError) as caught:
            self.run_turn(server_config(), SessionState(session_id="t9", consumed_initial_resume=True))
        self.assertIn("could not open the session: thread/resume: no rollout found", str(caught.exception))


ACTIVE_WRITER = (
    "Error: thread/resume: thread/resume failed: thread t1 already has an active writer (code -32600)"
)


UNSUPPORTED_MODEL = {
    "message": (
        '{"type":"error","status":400,"error":{"type":"invalid_request_error","message":"The \'gpt-6.1-sol\' '
        'model is not supported when using Codex with a ChatGPT account."}}'
    ),
    "codexErrorInfo": "other",
}


class UnavailableModelTests(ServerCase):
    def test_unsupported_model_is_classified(self) -> None:
        line = '{"type":"error","message":"The \'gpt-6.1-sol\' model is not supported when using Codex with a ChatGPT account."}'
        self.assertEqual(_codex_failure_kind(line), "model")

    def rejecting_then_working(self, other: Path):
        first = self.serve(
            {
                "thread/start": lambda *_: thread_result("t1"),
                "turn/start": completing_turn(status="failed", error=UNSUPPORTED_MODEL),
                "thread/read": lambda *_: thread_result("t1", "systemError"),
                "thread/archive": lambda *_: {},
                "thread/unarchive": lambda *_: thread_result("t1", "notLoaded"),
            }
        )
        second = self.serve({"thread/resume": lambda *_: thread_result("t1"), "turn/start": completing_turn("two")}, other)
        return first, second

    def test_rotating_accounts_skip_an_account_that_cannot_use_the_model(self) -> None:
        other = fake_codex_home()
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        _, second = self.rejecting_then_working(other)
        codex = server_config(best_account=True, model="gpt-6.1-sol")
        state = SessionState()
        homes = {(): AccountResolution(self.home, name="a"), ("a",): AccountResolution(other, name="b")}
        excludes = []

        def resolve(**kwargs):
            excludes.append(tuple(kwargs["exclude"]))
            return homes[tuple(kwargs["exclude"])]

        with patch("codette.codex_runner.resolve_codex_account", side_effect=resolve):
            self.assertEqual(self.run_turn(codex, state), "two")
        self.assertEqual(excludes, [(), ("a",)])
        self.assertEqual(state.unusable_accounts, {("codex", "a", "gpt-6.1-sol")})
        self.assertEqual((state.session_id, state.account), ("t1", "b"))
        self.assertEqual(second.methods(), ["thread/resume", "turn/start"])
        self.assertIn("Codex account a cannot use gpt-6.1-sol", self.stderr.getvalue())

    def test_best_provider_reports_the_account_to_the_selector(self) -> None:
        self.rejecting_then_working(fake_codex_home())
        codex = server_config(best_account=True, best_provider=True, model="gpt-6.1-sol")
        state = SessionState()
        with (
            patch("codette.codex_runner.resolve_codex_account", return_value=AccountResolution(self.home, name="a")),
            self.assertRaises(ProviderExhaustedError) as caught,
        ):
            self.run_turn(codex, state)
        self.assertTrue(caught.exception.depleted)
        self.assertEqual(state.unusable_accounts, {("codex", "a", "gpt-6.1-sol")})

    def test_without_rotation_the_turn_fails(self) -> None:
        self.rejecting_then_working(fake_codex_home())
        with self.assertRaises(_ModelUnavailableError) as caught:
            self.run_turn(server_config(model="gpt-6.1-sol"), SessionState())
        self.assertIn("is not supported when using Codex with a ChatGPT account", str(caught.exception))


class ExecActiveWriterTests(ServerCase):
    def run_exec(self, outputs: list[list[str]], handlers=None, turns: int = 1, **codex_over: Any):
        server = self.serve(handlers) if handlers is not None else None
        calls = []

        def spawn(cmd, **kwargs):
            lines = outputs[min(len(calls), len(outputs) - 1)]
            calls.append(cmd)
            process = MagicMock()
            process.__enter__.return_value = process
            failed = any("active writer" in line for line in lines)
            process.wait.return_value = 1 if failed else 0
            if not failed:
                Path(cmd[cmd.index("--output-last-message") + 1]).write_text("done")
            process.stdout = iter(line + "\n" for line in lines)
            return process

        codex = make_config(codex={"sticky_session": True, **codex_over}).codex
        state = SessionState(session_id="t1", consumed_initial_resume=True)
        ok = ['{"type":"thread.started","thread_id":"t1"}', '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}']
        outputs = [lines if lines != ["ok"] else ok for lines in outputs]
        runner = SubprocessCodexRunner()
        results: list[Any] = []
        with (
            patch("codette.codex_runner.subprocess.Popen", side_effect=spawn),
            patch("codette.codex_runner.save_failure_output", return_value=""),
            patch("codette.codex_runner._wait_for_capacity_retry"),
        ):
            for _ in range(turns):
                try:
                    results.append(self.run_turn(codex, state, runner))
                except CodetteError as exc:
                    results.append(exc)
        return (results[0] if turns == 1 else results), len(calls), server

    def test_joins_a_session_held_by_the_daemon_and_stays_on_the_server(self) -> None:
        result, attempts, server = self.run_exec(
            [[ACTIVE_WRITER]],
            {
                "thread/read": lambda *_: thread_result("t1", "idle"),
                "thread/resume": lambda *_: thread_result("t1"),
                "turn/start": completing_turn("joined"),
            },
            turns=2,
        )
        self.assertEqual((result, attempts), (["joined", "joined"], 1))
        assert server is not None
        self.assertEqual(server.methods(), ["thread/read", "thread/resume", "turn/start", "thread/resume", "turn/start"])
        self.assertIn("running this and later turns through it", self.stderr.getvalue())

    def test_joining_waits_for_a_running_turn(self) -> None:
        def resume(server, connection, params):
            finish = {"threadId": "t1", "turn": {"id": "theirs", "status": "completed"}}
            threading.Timer(0.2, lambda: connection.notify("turn/completed", finish)).start()
            return thread_result("t1", "active")

        result, _, _ = self.run_exec(
            [[ACTIVE_WRITER]],
            {
                "thread/read": lambda *_: thread_result("t1", "active"),
                "thread/resume": resume,
                "turn/start": completing_turn("after"),
            },
        )
        self.assertEqual(result, "after")
        self.assertIn("already has a turn running", self.stderr.getvalue())

    def test_releases_when_the_config_cannot_run_through_the_daemon(self) -> None:
        reads = iter(["active", "idle"])
        result, attempts, server = self.run_exec(
            [[ACTIVE_WRITER], ["ok"]],
            {
                "thread/read": lambda *_: thread_result("t1", next(reads)),
                "thread/archive": lambda *_: {},
                "thread/unarchive": lambda *_: thread_result("t1", "notLoaded"),
            },
            extra_args=["--search"],
        )
        self.assertEqual((result, attempts), ("done", 2))
        assert server is not None
        self.assertEqual(server.methods(), ["thread/read", "thread/read", "thread/archive", "thread/unarchive"])
        self.assertEqual(server.params("thread/archive"), {"threadId": "t1"})
        self.assertIn("Cannot join Codex session t1", self.stderr.getvalue())
        self.assertIn("waiting for it to finish", self.stderr.getvalue())
        self.assertIn("releasing it and retrying", self.stderr.getvalue())

    def test_no_daemon_means_another_writer_and_fails(self) -> None:
        result, attempts, _ = self.run_exec([[ACTIVE_WRITER]])
        self.assertIsInstance(result, CodetteError)
        self.assertIn("already has an active writer", str(result))
        self.assertEqual(attempts, 1)

    def test_thread_not_loaded_in_daemon_is_left_alone(self) -> None:
        result, attempts, server = self.run_exec(
            [[ACTIVE_WRITER]], {"thread/read": lambda *_: thread_result("t1", "notLoaded")}
        )
        self.assertIsInstance(result, CodetteError)
        assert server is not None
        self.assertEqual(server.methods(), ["thread/read"])

    def test_recovery_failure_reports_the_original_error(self) -> None:
        def read(*_):
            raise RpcError("unhandled method thread/read", -32601)

        result, attempts, _ = self.run_exec([[ACTIVE_WRITER]], {"thread/read": read})
        self.assertIn("already has an active writer", str(result))
        self.assertEqual(attempts, 1)
        self.assertIn("Could not recover Codex session t1", self.stderr.getvalue())

    def test_releases_only_once_per_turn(self) -> None:
        result, attempts, server = self.run_exec(
            [[ACTIVE_WRITER]],
            {
                "thread/read": lambda *_: thread_result("t1", "idle"),
                "thread/archive": lambda *_: {},
                "thread/unarchive": lambda *_: thread_result("t1", "notLoaded"),
            },
            extra_args=["--search"],
        )
        self.assertIsInstance(result, CodetteError)
        self.assertEqual(attempts, 2)


class ConfigTests(unittest.TestCase):
    def test_cli_flag_sets_transport(self) -> None:
        cfg = make_config()
        apply_cli_overrides(cfg, parse_args(["--codex-transport", "server"]))
        self.assertEqual(cfg.codex.transport, "server")


if __name__ == "__main__":
    unittest.main()
