from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.codex_runner import SessionState, SubprocessCodexRunner, build_work_dir_diff, snapshot_work_dir_files
from codette.common import StopController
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
    ) -> None:
        self._cmd = list(cmd)
        self._cwd = Path(cwd)
        output_arg_idx = self._cmd.index("--output-last-message") + 1
        output_path = Path(self._cmd[output_arg_idx])
        output_path.write_text("assistant final", encoding="utf-8")
        (self._cwd / "tracked.txt").write_text("after\n", encoding="utf-8")
        self.stdout = iter(["codex output line\n"])

    def __enter__(self) -> "_FakePopen":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001,ARG002
        return False

    def wait(self) -> int:
        return 0


class CodexRunnerDiffTests(unittest.TestCase):
    def test_build_work_dir_diff_reports_before_and_after(self) -> None:
        before = {"file.txt": b"before\n"}
        after = {"file.txt": b"after\n"}

        diff_text = build_work_dir_diff(before, after)

        self.assertIn("diff --git a/file.txt b/file.txt", diff_text)
        self.assertIn("--- a/file.txt", diff_text)
        self.assertIn("+++ b/file.txt", diff_text)
        self.assertIn("-before", diff_text)
        self.assertIn("+after", diff_text)

    def test_subprocess_runner_emits_inline_file_diff_in_text_mode(self) -> None:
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
            self.assertIn("codex output line", rendered)
            self.assertIn("-- observed file changes --", rendered)
            self.assertIn("--- a/tracked.txt", rendered)
            self.assertIn("+++ b/tracked.txt", rendered)
            self.assertIn("-before", rendered)
            self.assertIn("+after", rendered)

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
            self.assertEqual(streamed, ["codex output line\n"])
            self.assertEqual(stdout.getvalue(), "")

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
            self.assertNotIn("codex output line", text)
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


if __name__ == "__main__":
    unittest.main()
