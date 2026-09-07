from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.account_selection import AccountResolution, NoAvailableAccountError
from codette.codex_runner import (
    SessionState,
    SubprocessCodexRunner,
    WorkDirFileSnapshot,
    _codex_failure_kind,
    build_work_dir_diff,
    snapshot_work_dir_files,
)
from codette.common import CodetteError, StopController
from codette.config import UiConfig
from codette.ui import configure_ui, resolve_ui_config


class _FakePopen:
    def __init__(
        self,
        cmd,
        cwd: str,
        stdout,  # noqa: ARG002
        stderr,  # noqa: ARG002
        text: bool,  # noqa: ARG002
        bufsize: int,  # noqa: ARG002
        env: dict[str, str],
    ) -> None:
        self._cmd = list(cmd)
        self._cwd = Path(cwd)
        self._env = env
        output_arg_idx = self._cmd.index("--output-last-message") + 1
        output_path = Path(self._cmd[output_arg_idx])
        output_path.write_text("assistant final", encoding="utf-8")
        (self._cwd / "tracked.txt").write_text("after\n", encoding="utf-8")
        self.stdout = iter(
            [
                '{"type":"thread.started","thread_id":"thread-1"}\n',
                (
                    '{"type":"item.completed","item":{"type":"command_execution",'
                    '"aggregated_output":"diff --git a/tracked.txt b/tracked.txt\\n-before\\n+after"}}\n'
                ),
                '{"type":"item.completed","item":{"type":"agent_message","text":"assistant final"}}\n',
            ]
        )

    def __enter__(self) -> "_FakePopen":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001,ARG002
        return False

    def wait(self) -> int:
        return 0


class CodexRunnerDiffTests(unittest.TestCase):
    def test_usage_limit_detection_only_reads_error_events(self) -> None:
        for event_type in ("item.completed", "item.started"):
            self.assertIsNone(_codex_failure_kind(json.dumps({
                "type": event_type, "item": {"text": "out of tokens"},
            })))
        self.assertEqual(_codex_failure_kind(json.dumps({
            "type": "turn.failed", "error": {"code": "usage_limit_exceeded", "message": "Quota reached"},
        })), "usage")
        self.assertEqual(_codex_failure_kind(json.dumps({
            "type": "turn.failed", "error": {"message": "429 Too Many Requests"},
        })), "other")

    def test_no_available_account_waits_and_resets_usage_guard(self) -> None:
        from codette.codex_runner import _UsageLimitError

        cfg = make_config(codex={"best_account": True})
        state = SessionState(selected_account_home=Path("/accounts/a"))
        with patch.object(SubprocessCodexRunner, "_run_once", side_effect=[
            _UsageLimitError("out of tokens"),
            NoAvailableAccountError("No managed Codex account is currently usable"),
            _UsageLimitError("out of tokens"),
            "done",
        ]) as attempt, patch("codette.codex_runner._wait_for_capacity_retry") as wait, redirect_stderr(io.StringIO()):
            self.assertEqual(
                SubprocessCodexRunner().run(cfg.codex, Path.cwd(), "prompt", state, StopController(), False), "done"
            )
        self.assertEqual(attempt.call_count, 4)
        self.assertEqual(wait.call_args.args[0], 60)

    def test_unavailable_account_backoff_caps_at_eight_hours(self) -> None:
        cfg = make_config(codex={"best_account": True})
        runner = SubprocessCodexRunner()
        with (
            patch.object(runner, "_run_once", side_effect=[NoAvailableAccountError("unavailable")] * 12 + ["done"]
                         + [NoAvailableAccountError("unavailable"), "done"]),
            patch("codette.codex_runner._wait_for_capacity_retry") as wait,
            redirect_stderr(io.StringIO()),
        ):
            for _ in range(2):
                self.assertEqual(runner.run(
                    cfg.codex, Path.cwd(), "prompt", SessionState(), StopController(), False,
                ), "done")
        self.assertEqual([c.args[0] for c in wait.call_args_list],
                         [min(60 * 2 ** n, 28800) for n in range(12)] + [60])

    def test_named_account_does_not_rotate_on_usage_failure(self) -> None:
        from codette.codex_runner import _UsageLimitError

        cfg = make_config(codex={"account_name": "work"})
        with patch.object(SubprocessCodexRunner, "_run_once", side_effect=_UsageLimitError("out of tokens")) as attempt:
            with self.assertRaisesRegex(CodetteError, "out of tokens"):
                SubprocessCodexRunner().run(cfg.codex, Path.cwd(), "prompt", SessionState(), StopController(), False)
        attempt.assert_called_once()

    def test_usage_limit_retry_and_guard(self) -> None:
        for names, errors, expected_calls, expected_error in (
            (["a", "b"], ["You've hit your usage limit", None], 2, None),
            (["a", "a"], ["out of tokens", "out of tokens"], 2, "twice"),
            (["a", "b", "a"], ["out of tokens"] * 3, 3, "twice"),
            (["a"], ["context window exceeded"], 1, "codex exec failed"),
            (["a"], ["Unauthorized"], 1, "codex exec failed"),
        ):
            with self.subTest(names=names, errors=errors), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                cfg = make_config(codex={"best_account": True, "sticky_session": True})
                state = SessionState()
                processes = []
                for error in errors:
                    process = unittest.mock.MagicMock()
                    process.__enter__.return_value = process
                    process.stdout = iter([
                        '{"type":"thread.started","thread_id":"retry-thread"}\n',
                        json.dumps({"type": "turn.failed", "error": {"message": error}}) + "\n"
                        if error else '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n',
                    ])
                    process.wait.return_value = 1 if error else 0
                    processes.append(process)

                def spawn(cmd, **kwargs):
                    output = Path(cmd[cmd.index("--output-last-message") + 1])
                    output.write_text("done", encoding="utf-8")
                    return processes.pop(0)

                with (
                    patch("codette.codex_runner.resolve_codex_account", side_effect=[
                        AccountResolution(root / name) for name in names
                    ]) as resolve,
                    patch("codette.codex_runner.subprocess.Popen", side_effect=spawn) as popen,
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
                ):
                    runner = SubprocessCodexRunner()
                    if expected_error:
                        with self.assertRaisesRegex(CodetteError, expected_error):
                            runner.run(cfg.codex, root, "original prompt", state, StopController(), False)
                    else:
                        self.assertEqual(
                            runner.run(cfg.codex, root, "original prompt", state, StopController(), False), "done"
                        )
                    self.assertEqual(resolve.call_count, expected_calls)
                    self.assertEqual(popen.call_count, expected_calls)
                    if expected_calls > 1:
                        resumed = popen.call_args_list[1].args[0]
                        self.assertIn("resume", resumed)
                        self.assertIn("retry-thread", resumed)
                        self.assertIn("original prompt", resumed)

    def test_subprocess_runner_reselects_best_account_before_every_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            first_home = root / "account-one"
            second_home = root / "account-two"
            work_dir.mkdir()
            first_home.mkdir()
            second_home.mkdir()
            (work_dir / "tracked.txt").write_text("before\n", encoding="utf-8")
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=False,
                        tool_output_head_lines=0,
                        tool_output_tail_lines=0,
                    ),
                    work_dir,
                )
            )
            cfg = make_config(codex={"output_mode": "text", "best_account": True})
            runner = SubprocessCodexRunner()
            state = SessionState()
            resolutions = [
                AccountResolution(first_home),
                AccountResolution(second_home),
            ]
            stderr = io.StringIO()

            with (
                patch(
                    "codette.codex_runner.resolve_codex_account",
                    side_effect=resolutions,
                ) as resolve,
                patch(
                    "codette.codex_runner.subprocess.Popen",
                    side_effect=_FakePopen,
                ) as popen,
                redirect_stdout(io.StringIO()),
                redirect_stderr(stderr),
            ):
                for prompt in ("first", "second"):
                    runner.run(
                        cfg.codex,
                        work_dir,
                        prompt,
                        state,
                        StopController(),
                        verbose=False,
                    )

        self.assertEqual(resolve.call_count, 2)
        self.assertIs(
            resolve.call_args_list[0].kwargs["home_cache"],
            resolve.call_args_list[1].kwargs["home_cache"],
        )
        self.assertEqual(
            [call.kwargs["env"]["CODEX_HOME"] for call in popen.call_args_list],
            [str(first_home), str(second_home)],
        )
        self.assertIn(f"Using Codex account home: {first_home}", stderr.getvalue())
        self.assertIn(f"Using Codex account home: {second_home}", stderr.getvalue())

    def test_build_work_dir_diff_reports_before_and_after(self) -> None:
        before = {
            "file.txt": WorkDirFileSnapshot(
                size=7,
                mtime_ns=1,
                content=b"before\n",
                content_status="captured",
            )
        }
        after = {
            "file.txt": WorkDirFileSnapshot(
                size=6,
                mtime_ns=2,
                content=b"after\n",
                content_status="captured",
            )
        }

        diff_text = build_work_dir_diff(before, after)

        self.assertIn("diff --git a/file.txt b/file.txt", diff_text)
        self.assertIn("--- a/file.txt", diff_text)
        self.assertIn("+++ b/file.txt", diff_text)
        self.assertIn("-before", diff_text)
        self.assertIn("+after", diff_text)

    def test_build_work_dir_diff_omits_large_file_content(self) -> None:
        before = {
            "archive.tar": WorkDirFileSnapshot(
                size=1024,
                mtime_ns=1,
                content=None,
                content_status="too_large",
            )
        }
        after = {
            "archive.tar": WorkDirFileSnapshot(
                size=2048,
                mtime_ns=2,
                content=None,
                content_status="too_large",
            )
        }

        diff_text = build_work_dir_diff(before, after)

        self.assertIn("diff --git a/archive.tar b/archive.tar", diff_text)
        self.assertIn("Large file diff omitted", diff_text)
        self.assertIn("(1024 -> 2048 bytes)", diff_text)

    def test_build_work_dir_diff_reports_added_text_file(self) -> None:
        before: dict[str, WorkDirFileSnapshot] = {}
        after = {
            "new.txt": WorkDirFileSnapshot(
                size=6,
                mtime_ns=2,
                content=b"hello\n",
                content_status="captured",
            )
        }

        diff_text = build_work_dir_diff(before, after)

        self.assertIn("--- /dev/null", diff_text)
        self.assertIn("+++ b/new.txt", diff_text)
        self.assertIn("+hello", diff_text)

    def test_build_work_dir_diff_ignores_metadata_only_changes_when_content_matches(self) -> None:
        before = {
            "same.txt": WorkDirFileSnapshot(
                size=5,
                mtime_ns=1,
                content=b"same\n",
                content_status="captured",
            )
        }
        after = {
            "same.txt": WorkDirFileSnapshot(
                size=5,
                mtime_ns=2,
                content=b"same\n",
                content_status="captured",
            )
        }

        diff_text = build_work_dir_diff(before, after)

        self.assertEqual(diff_text, "")

    def test_subprocess_runner_does_not_emit_inline_file_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "tracked.txt").write_text("before\n", encoding="utf-8")
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=False,
                        tool_output_head_lines=0,
                        tool_output_tail_lines=0,
                    ),
                    work_dir,
                )
            )
            cfg = make_config(codex={"output_mode": "text"})
            runner = SubprocessCodexRunner()
            stdout = io.StringIO()
            with patch("codette.codex_runner.subprocess.Popen", _FakePopen):
                with redirect_stdout(stdout):
                    response = runner.run(
                        cfg.codex,
                        work_dir,
                        "prompt",
                        SessionState(),
                        StopController(),
                        verbose=False,
                    )

            rendered = stdout.getvalue()
            self.assertEqual(response, "assistant final")
            self.assertEqual(rendered, "assistant final\n")
            self.assertNotIn("-- observed file changes --", rendered)
            self.assertNotIn("diff --git", rendered)
            self.assertNotIn("--- a/tracked.txt", rendered)
            self.assertNotIn("+++ b/tracked.txt", rendered)
            self.assertNotIn("-before", rendered)
            self.assertNotIn("+after", rendered)

    def test_subprocess_runner_suppresses_console_stream_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "tracked.txt").write_text("before\n", encoding="utf-8")
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=False,
                        tool_output_head_lines=0,
                        tool_output_tail_lines=0,
                    ),
                    work_dir,
                )
            )
            cfg = make_config(codex={"output_mode": "text"})
            runner = SubprocessCodexRunner()
            streamed: list[str] = []
            state = SessionState(live_output_callback=streamed.append, suppress_console_stream=True)
            stdout = io.StringIO()
            with patch("codette.codex_runner.subprocess.Popen", _FakePopen):
                with redirect_stdout(stdout):
                    response = runner.run(
                        cfg.codex,
                        work_dir,
                        "prompt",
                        state,
                        StopController(),
                        verbose=False,
                    )

            self.assertEqual(response, "assistant final")
            self.assertEqual(streamed, ["assistant final\n"])
            self.assertEqual(stdout.getvalue(), "")

    def test_subprocess_runner_reads_session_id_from_json_transport(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "tracked.txt").write_text("before\n", encoding="utf-8")
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=False,
                        tool_output_head_lines=0,
                        tool_output_tail_lines=0,
                    ),
                    work_dir,
                )
            )
            cfg = make_config(codex={"output_mode": "text", "sticky_session": True})
            state = SessionState()
            with patch("codette.codex_runner.subprocess.Popen", _FakePopen):
                with redirect_stdout(io.StringIO()):
                    SubprocessCodexRunner().run(
                        cfg.codex,
                        work_dir,
                        "prompt",
                        state,
                        StopController(),
                        verbose=False,
                    )

            self.assertEqual(state.session_id, "thread-1")
            self.assertTrue(state.consumed_initial_resume)

    def test_subprocess_runner_writes_message_only_transcript_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            transcript = work_dir / ".codette_ui.log"
            (work_dir / "tracked.txt").write_text("before\n", encoding="utf-8")
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=True,
                        transcript_file=transcript,
                        fold_tool_output=False,
                        tool_output_head_lines=0,
                        tool_output_tail_lines=0,
                    ),
                    work_dir,
                )
            )
            cfg = make_config(codex={"output_mode": "text"})
            runner = SubprocessCodexRunner()
            stdout = io.StringIO()
            with patch("codette.codex_runner.subprocess.Popen", _FakePopen):
                with redirect_stdout(stdout):
                    response = runner.run(
                        cfg.codex,
                        work_dir,
                        "prompt",
                        SessionState(),
                        StopController(),
                        verbose=False,
                    )

            self.assertEqual(response, "assistant final")
            text = transcript.read_text(encoding="utf-8")
            self.assertIn("[stdout] [info] assistant final", text)
            self.assertNotIn("diff --git", text)
            self.assertNotIn("-- observed file changes --", text)
            self.assertNotIn("--- a/tracked.txt", text)
            self.assertNotIn("+++ b/tracked.txt", text)

    def test_snapshot_work_dir_files_ignores_git_internal_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / ".git").mkdir()
            (work_dir / ".git" / "config").write_text("internal", encoding="utf-8")
            (work_dir / "real.txt").write_text("x", encoding="utf-8")

            snapshot = snapshot_work_dir_files(work_dir)

            self.assertIn("real.txt", snapshot)
            self.assertNotIn(".git/config", snapshot)

    def test_snapshot_work_dir_files_ignores_codette_internal_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / ".codette_checkpoint.json").write_text("checkpoint", encoding="utf-8")
            (work_dir / ".codette_events.jsonl").write_text("event", encoding="utf-8")
            (work_dir / ".codette_ui.log").write_text("ui", encoding="utf-8")
            (work_dir / "real.txt").write_text("x", encoding="utf-8")

            snapshot = snapshot_work_dir_files(work_dir)

            self.assertIn("real.txt", snapshot)
            self.assertNotIn(".codette_checkpoint.json", snapshot)
            self.assertNotIn(".codette_events.jsonl", snapshot)
            self.assertNotIn(".codette_ui.log", snapshot)

    def test_snapshot_work_dir_files_ignores_generated_runtime_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            (work_dir / "runtime").mkdir()
            (work_dir / "runtime" / "huge.tar").write_text("ignored", encoding="utf-8")
            (work_dir / "src").mkdir()
            (work_dir / "src" / "real.txt").write_text("tracked", encoding="utf-8")

            snapshot = snapshot_work_dir_files(work_dir)

            self.assertIn("src/real.txt", snapshot)
            self.assertNotIn("runtime/huge.tar", snapshot)

    def test_snapshot_work_dir_files_omits_large_file_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            large_path = work_dir / "large.txt"
            large_path.write_bytes(b"x" * (300 * 1024))

            snapshot = snapshot_work_dir_files(work_dir)

            entry = snapshot["large.txt"]
            self.assertEqual(entry.size, 300 * 1024)
            self.assertIsNone(entry.content)
            self.assertEqual(entry.content_status, "too_large")


if __name__ == "__main__":
    unittest.main()
