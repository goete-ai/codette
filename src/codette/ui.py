from __future__ import annotations

import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from .config import UiConfig


@dataclass(frozen=True)
class ActiveUiConfig:
    color: str
    transcript_enabled: bool
    transcript_file: Path | None
    transcript_capture_mode: str
    fold_tool_output: bool
    tool_output_head_lines: int
    tool_output_tail_lines: int


class ConsoleUi:
    def __init__(self, cfg: ActiveUiConfig) -> None:
        self.cfg = cfg

    def emit(
        self,
        text: str,
        *,
        stream: TextIO,
        level: str = "info",
        end: str = "\n",
        flush: bool = True,
        raw: bool = False,
        transcript_role: str = "message",
    ) -> None:
        rendered = text if raw else self._colorize(text, level, stream)
        print(rendered, file=stream, end=end, flush=flush)
        self._append_transcript(stream=stream, level=level, text=text, end=end, transcript_role=transcript_role)

    def emit_tool_line(self, line: str) -> None:
        # Preserve tool output exactly as received so blank lines remain visible.
        self.emit(line, stream=sys.stdout, level="tool", end="", raw=True, transcript_role="tool_output")

    def capture_assistant_message(self, message: str) -> None:
        if not message.strip():
            return
        self._append_transcript(
            stream=sys.stdout,
            level="info",
            text=message,
            end="\n",
            transcript_role="message",
        )

    def _append_transcript(self, *, stream: TextIO, level: str, text: str, end: str, transcript_role: str) -> None:
        if not self.cfg.transcript_enabled or self.cfg.transcript_file is None:
            return
        if not self._should_capture_transcript_role(transcript_role):
            return
        self.cfg.transcript_file.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        stream_name = "stderr" if stream is sys.stderr else "stdout"
        with self.cfg.transcript_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} [{stream_name}] [{level}] {text}{end}")

    def _should_capture_transcript_role(self, transcript_role: str) -> bool:
        if self.cfg.transcript_capture_mode == "full":
            return True
        return transcript_role == "message"

    def _colorize(self, text: str, level: str, stream: TextIO) -> str:
        if not self._use_color(stream):
            return text
        code = {
            "info": "36",      # cyan
            "success": "32",   # green
            "warning": "33",   # yellow
            "error": "31",     # red
            "muted": "90",     # gray
            "tool": "37",      # white
        }.get(level, "0")
        return f"\x1b[{code}m{text}\x1b[0m"

    def _use_color(self, stream: TextIO) -> bool:
        mode = self.cfg.color
        if mode == "always":
            return True
        if mode == "never":
            return False
        return hasattr(stream, "isatty") and bool(stream.isatty())


class ToolOutputCollapser:
    def __init__(self, *, enabled: bool, head_lines: int, tail_lines: int) -> None:
        self.enabled = enabled
        self.head_lines = head_lines
        self.tail_lines = tail_lines
        self.total = 0
        self._tail: deque[str] = deque(maxlen=max(tail_lines, 1))
        self._notice_printed = False

    def push(self, line: str) -> None:
        ui = current_ui()
        if not self.enabled:
            ui.emit_tool_line(line)
            return
        self.total += 1
        if self.total <= self.head_lines:
            ui.emit_tool_line(line)
            return

        if self.tail_lines > 0:
            self._tail.append(line)
        if not self._notice_printed:
            ui.emit(
                (
                    f"... output folded (showing first {self.head_lines} lines, "
                    f"last {self.tail_lines} lines) ..."
                ),
                stream=sys.stdout,
                level="muted",
                transcript_role="tool_output",
            )
            self._notice_printed = True

    def finish(self) -> None:
        if not self.enabled:
            return
        if self.total <= self.head_lines:
            return
        ui = current_ui()
        hidden = max(self.total - self.head_lines - len(self._tail), 0)
        if hidden > 0:
            ui.emit(
                f"... {hidden} lines hidden ...",
                stream=sys.stdout,
                level="muted",
                transcript_role="tool_output",
            )
        for line in self._tail:
            ui.emit_tool_line(line)


def resolve_ui_config(cfg: UiConfig, work_dir: Path) -> ActiveUiConfig:
    transcript_file = cfg.transcript_file
    if cfg.transcript_enabled and transcript_file is None:
        transcript_file = (work_dir / ".codette_ui.log").resolve()
    return ActiveUiConfig(
        color=cfg.color,
        transcript_enabled=cfg.transcript_enabled,
        transcript_file=transcript_file,
        transcript_capture_mode=cfg.transcript_capture_mode,
        fold_tool_output=cfg.fold_tool_output,
        tool_output_head_lines=cfg.tool_output_head_lines,
        tool_output_tail_lines=cfg.tool_output_tail_lines,
    )


_ACTIVE_UI: ConsoleUi | None = None


def configure_ui(cfg: ActiveUiConfig) -> None:
    global _ACTIVE_UI
    _ACTIVE_UI = ConsoleUi(cfg)


def current_ui() -> ConsoleUi:
    global _ACTIVE_UI
    if _ACTIVE_UI is None:
        _ACTIVE_UI = ConsoleUi(
            ActiveUiConfig(
                color="auto",
                transcript_enabled=False,
                transcript_file=None,
                transcript_capture_mode="messages",
                fold_tool_output=False,
                tool_output_head_lines=0,
                tool_output_tail_lines=0,
            )
        )
    return _ACTIVE_UI


def out(text: str, *, level: str = "info") -> None:
    current_ui().emit(text, stream=sys.stdout, level=level)


def err(text: str, *, level: str = "error") -> None:
    current_ui().emit(text, stream=sys.stderr, level=level)
