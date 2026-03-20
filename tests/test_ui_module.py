from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from codette.config import UiConfig
from codette.ui import ToolOutputCollapser, configure_ui, current_ui, out, resolve_ui_config


class UiModuleTests(unittest.TestCase):
    def test_resolve_ui_config_defaults_transcript_to_work_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            cfg = UiConfig(
                color="auto",
                transcript_enabled=True,
                transcript_file=None,
                fold_tool_output=True,
                tool_output_head_lines=40,
                tool_output_tail_lines=20,
            )
            resolved = resolve_ui_config(cfg, work_dir)
            self.assertEqual(resolved.transcript_file, (work_dir / ".codette_ui.log").resolve())

    def test_color_always_wraps_with_ansi_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="always",
                        transcript_enabled=False,
                        transcript_file=Path(td) / "u.log",
                        fold_tool_output=False,
                        tool_output_head_lines=0,
                        tool_output_tail_lines=0,
                    ),
                    Path(td),
                )
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                out("hello", level="success")
            value = buf.getvalue()
            self.assertIn("\x1b[32m", value)
            self.assertIn("hello", value)

    def test_transcript_file_captures_only_messages_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transcript = Path(td) / "ui.log"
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
                    Path(td),
                )
            )
            with redirect_stdout(io.StringIO()):
                out("first")
                current_ui().emit_tool_line("tool line\n")
            self.assertTrue(transcript.exists())
            text = transcript.read_text()
            self.assertIn("[stdout] [info] first", text)
            self.assertNotIn("[stdout] [tool] tool line", text)

    def test_transcript_full_mode_includes_tool_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transcript = Path(td) / "ui.log"
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=True,
                        transcript_file=transcript,
                        fold_tool_output=False,
                        tool_output_head_lines=0,
                        tool_output_tail_lines=0,
                        transcript_capture_mode="full",
                    ),
                    Path(td),
                )
            )
            with redirect_stdout(io.StringIO()):
                out("first")
                current_ui().emit_tool_line("tool line\n")
            text = transcript.read_text()
            self.assertIn("[stdout] [info] first", text)
            self.assertIn("[stdout] [tool] tool line", text)

    def test_emit_tool_line_preserves_blank_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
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
                    Path(td),
                )
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                current_ui().emit_tool_line("line-1\n")
                current_ui().emit_tool_line("\n")
                current_ui().emit_tool_line("line-2\n")
            self.assertEqual(buf.getvalue(), "line-1\n\nline-2\n")

    def test_emit_tool_line_newlines_are_omitted_from_message_only_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transcript = Path(td) / "ui.log"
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
                    Path(td),
                )
            )
            with redirect_stdout(io.StringIO()):
                current_ui().emit_tool_line("line-1\n")
                current_ui().emit_tool_line("\n")
                current_ui().emit_tool_line("line-2\n")
            self.assertFalse(transcript.exists())

    def test_capture_assistant_message_writes_to_message_only_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transcript = Path(td) / "ui.log"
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
                    Path(td),
                )
            )
            current_ui().capture_assistant_message("assistant final")
            text = transcript.read_text()
            self.assertIn("[stdout] [info] assistant final", text)

    def test_tool_output_fold_notices_are_omitted_from_message_only_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transcript = Path(td) / "ui.log"
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=True,
                        transcript_file=transcript,
                        fold_tool_output=True,
                        tool_output_head_lines=1,
                        tool_output_tail_lines=1,
                    ),
                    Path(td),
                )
            )
            collapser = ToolOutputCollapser(enabled=True, head_lines=1, tail_lines=1)
            with redirect_stdout(io.StringIO()):
                collapser.push("line-1\n")
                collapser.push("line-2\n")
                collapser.push("line-3\n")
                collapser.finish()
            self.assertFalse(transcript.exists())

    def test_resolve_ui_config_keeps_explicit_transcript_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            explicit = Path(td) / "explicit.log"
            resolved = resolve_ui_config(
                UiConfig(
                    color="auto",
                    transcript_enabled=True,
                    transcript_file=explicit,
                    fold_tool_output=True,
                    tool_output_head_lines=2,
                    tool_output_tail_lines=2,
                ),
                Path(td),
            )
            self.assertEqual(resolved.transcript_file, explicit)

    def test_tool_output_collapser_hides_middle_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=True,
                        tool_output_head_lines=2,
                        tool_output_tail_lines=2,
                    ),
                    Path(td),
                )
            )
            lines = [f"line-{i}\n" for i in range(1, 8)]
            buf = io.StringIO()
            collapser = ToolOutputCollapser(enabled=True, head_lines=2, tail_lines=2)
            with redirect_stdout(buf):
                for line in lines:
                    collapser.push(line)
                collapser.finish()
            text = buf.getvalue()
            self.assertIn("line-1", text)
            self.assertIn("line-2", text)
            self.assertIn("line-6", text)
            self.assertIn("line-7", text)
            self.assertNotIn("line-3", text)
            self.assertIn("output folded", text)
            self.assertIn("lines hidden", text)

    def test_tool_output_collapser_with_zero_tail_lines_shows_only_head_and_hidden_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=True,
                        tool_output_head_lines=2,
                        tool_output_tail_lines=0,
                    ),
                    Path(td),
                )
            )
            lines = [f"line-{i}\n" for i in range(1, 8)]
            buf = io.StringIO()
            collapser = ToolOutputCollapser(enabled=True, head_lines=2, tail_lines=0)
            with redirect_stdout(buf):
                for line in lines:
                    collapser.push(line)
                collapser.finish()
            text = buf.getvalue()
            self.assertIn("line-1", text)
            self.assertIn("line-2", text)
            self.assertNotIn("line-3", text)
            self.assertNotIn("line-7", text)
            self.assertIn("showing first 2 lines, last 0 lines", text)
            self.assertIn("5 lines hidden", text)

    def test_tool_output_collapser_disabled_prints_all_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=False,
                        tool_output_head_lines=2,
                        tool_output_tail_lines=2,
                    ),
                    Path(td),
                )
            )
            lines = [f"line-{i}\n" for i in range(1, 5)]
            buf = io.StringIO()
            collapser = ToolOutputCollapser(enabled=False, head_lines=2, tail_lines=2)
            with redirect_stdout(buf):
                for line in lines:
                    collapser.push(line)
                collapser.finish()
            text = buf.getvalue()
            self.assertIn("line-1", text)
            self.assertIn("line-2", text)
            self.assertIn("line-3", text)
            self.assertIn("line-4", text)
            self.assertNotIn("output folded", text)

    def test_tool_output_collapser_disabled_preserves_blank_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            configure_ui(
                resolve_ui_config(
                    UiConfig(
                        color="never",
                        transcript_enabled=False,
                        transcript_file=None,
                        fold_tool_output=False,
                        tool_output_head_lines=2,
                        tool_output_tail_lines=2,
                    ),
                    Path(td),
                )
            )
            lines = ["line-1\n", "\n", "line-2\n"]
            buf = io.StringIO()
            collapser = ToolOutputCollapser(enabled=False, head_lines=2, tail_lines=2)
            with redirect_stdout(buf):
                for line in lines:
                    collapser.push(line)
                collapser.finish()
            self.assertEqual(buf.getvalue(), "line-1\n\nline-2\n")


if __name__ == "__main__":
    unittest.main()
