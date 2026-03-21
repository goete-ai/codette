from __future__ import annotations

import difflib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from .common import CodetteError, StopAfterTurn, StopController
from .config import CodexConfig
from .parsing import (
    parse_codex_json_output,
    parse_final_message_from_json_output,
    parse_final_message_from_text_output,
    parse_session_id_from_text_output,
)
from .ui import ToolOutputCollapser, current_ui, err

_SNAPSHOT_MAX_FILE_BYTES = 256 * 1024
_SNAPSHOT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_SNAPSHOT_BINARY_SNIFF_BYTES = 8192
_SNAPSHOT_IGNORED_TOP_LEVEL_DIR_NAMES = {
    ".git",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    "build",
    "dist",
    "runtime",
}
_SNAPSHOT_IGNORED_ANYWHERE_DIR_NAMES = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    "node_modules",
    ".venv",
}


@dataclass
class SessionState:
    session_id: str | None = None
    consumed_initial_resume: bool = False
    mock_responses: list[str] | None = None
    mock_index: int = 0
    live_output_callback: Callable[[str], None] | None = None
    suppress_console_stream: bool = False


class CodexRunner(Protocol):
    def run(
        self,
        codex: CodexConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str: ...


@dataclass(frozen=True)
class WorkDirFileSnapshot:
    size: int
    mtime_ns: int
    content: bytes | None
    content_status: str


def _should_skip_snapshot_dir(parts: tuple[str, ...]) -> bool:
    if not parts:
        return False
    if parts[0].startswith(".codette"):
        return True
    if parts[0] in _SNAPSHOT_IGNORED_TOP_LEVEL_DIR_NAMES:
        return True
    return any(part in _SNAPSHOT_IGNORED_ANYWHERE_DIR_NAMES for part in parts)


def _should_skip_snapshot_file(parts: tuple[str, ...]) -> bool:
    if not parts:
        return False
    if parts[0].startswith(".codette"):
        return True
    return _should_skip_snapshot_dir(parts[:-1])


def _capture_file_snapshot(path: Path, *, remaining_budget: int) -> WorkDirFileSnapshot | None:
    try:
        stat_result = path.stat()
    except OSError:
        return None

    size = int(stat_result.st_size)
    mtime_ns = int(stat_result.st_mtime_ns)
    if size > _SNAPSHOT_MAX_FILE_BYTES:
        return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="too_large")
    if remaining_budget <= 0 or size > remaining_budget:
        return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="budget_exceeded")

    try:
        with path.open("rb") as fh:
            head = fh.read(min(size, _SNAPSHOT_BINARY_SNIFF_BYTES))
            if b"\x00" in head:
                return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="binary")
            tail = fh.read()
    except OSError:
        return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=None, content_status="read_error")

    return WorkDirFileSnapshot(size=size, mtime_ns=mtime_ns, content=head + tail, content_status="captured")


def snapshot_work_dir_files(work_dir: Path) -> dict[str, WorkDirFileSnapshot]:
    snapshot: dict[str, WorkDirFileSnapshot] = {}
    remaining_budget = _SNAPSHOT_MAX_TOTAL_BYTES
    for root, dirnames, filenames in os.walk(work_dir, topdown=True):
        root_path = Path(root)
        try:
            rel_root = root_path.relative_to(work_dir)
        except ValueError:
            continue
        rel_root_parts = () if rel_root == Path(".") else rel_root.parts
        dirnames[:] = [
            name for name in dirnames if not _should_skip_snapshot_dir(rel_root_parts + (name,))
        ]
        for filename in filenames:
            rel_parts = rel_root_parts + (filename,)
            if _should_skip_snapshot_file(rel_parts):
                continue
            rel_path = "/".join(rel_parts)
            file_path = root_path / filename
            captured = _capture_file_snapshot(file_path, remaining_budget=remaining_budget)
            if captured is None:
                continue
            snapshot[rel_path] = captured
            if captured.content is not None:
                remaining_budget = max(remaining_budget - len(captured.content), 0)
    return snapshot


def _is_binary_snapshot(snapshot: WorkDirFileSnapshot | None) -> bool:
    return snapshot is not None and snapshot.content_status == "binary"


def _snapshot_content_diffable(before: WorkDirFileSnapshot | None, after: WorkDirFileSnapshot | None) -> bool:
    return (
        (before is None or (before.content is not None and before.content_status == "captured"))
        and (after is None or (after.content is not None and after.content_status == "captured"))
    )


def _snapshot_changed(before: WorkDirFileSnapshot | None, after: WorkDirFileSnapshot | None) -> bool:
    if before is None or after is None:
        return before != after
    if before.content is not None and after.content is not None:
        return before.content != after.content
    return before.size != after.size or before.mtime_ns != after.mtime_ns


def _format_omitted_diff_reason(before: WorkDirFileSnapshot | None, after: WorkDirFileSnapshot | None) -> str:
    if _is_binary_snapshot(before) or _is_binary_snapshot(after):
        return "Binary files differ"

    statuses = {
        snapshot.content_status
        for snapshot in (before, after)
        if snapshot is not None and snapshot.content_status != "captured"
    }
    if "too_large" in statuses:
        return f"Large file diff omitted (>{_SNAPSHOT_MAX_FILE_BYTES} bytes)"
    if "budget_exceeded" in statuses:
        return "Diff omitted (snapshot capture budget exceeded)"
    if "read_error" in statuses:
        return "Diff omitted (file could not be read)"
    return "Diff omitted"


def build_work_dir_diff(
    before: dict[str, WorkDirFileSnapshot],
    after: dict[str, WorkDirFileSnapshot],
) -> str:
    lines: list[str] = []
    for rel_path in sorted(set(before) | set(after)):
        before_snapshot = before.get(rel_path)
        after_snapshot = after.get(rel_path)
        if not _snapshot_changed(before_snapshot, after_snapshot):
            continue

        from_path = f"a/{rel_path}" if before_snapshot is not None else "/dev/null"
        to_path = f"b/{rel_path}" if after_snapshot is not None else "/dev/null"
        lines.append(f"diff --git a/{rel_path} b/{rel_path}")
        lines.append(f"--- {from_path}")
        lines.append(f"+++ {to_path}")

        before_size = before_snapshot.size if before_snapshot is not None else 0
        after_size = after_snapshot.size if after_snapshot is not None else 0
        if not _snapshot_content_diffable(before_snapshot, after_snapshot):
            reason = _format_omitted_diff_reason(before_snapshot, after_snapshot)
            lines.append(f"{reason} ({before_size} -> {after_size} bytes)")
            lines.append("")
            continue

        before_text = (
            before_snapshot.content.decode("utf-8", errors="replace").splitlines()
            if before_snapshot is not None and before_snapshot.content is not None
            else []
        )
        after_text = (
            after_snapshot.content.decode("utf-8", errors="replace").splitlines()
            if after_snapshot is not None and after_snapshot.content is not None
            else []
        )
        unified = list(
            difflib.unified_diff(
                before_text,
                after_text,
                fromfile=from_path,
                tofile=to_path,
                lineterm="",
            )
        )
        if unified:
            lines.extend(unified[2:])
        lines.append("")
    return "\n".join(lines).strip()


def _diff_line_level(line: str) -> str:
    if line.startswith("diff --git") or line.startswith("--- ") or line.startswith("+++ "):
        return "muted"
    if line.startswith("@@"):
        return "warning"
    if line.startswith("+"):
        return "success"
    if line.startswith("-"):
        return "error"
    return "tool"


def emit_work_dir_diff_inline(diff_text: str) -> None:
    if not diff_text:
        return
    ui = current_ui()
    ui.emit("-- observed file changes --", stream=sys.stdout, level="muted", transcript_role="file_diff")
    for line in diff_text.splitlines():
        ui.emit(line, stream=sys.stdout, level=_diff_line_level(line), transcript_role="file_diff")


def build_codex_command(
    codex: CodexConfig, work_dir: Path, prompt: str, state: SessionState, output_last_message_path: Path
) -> list[str]:
    use_resume = codex.sticky_session and (
        state.session_id is not None
        or (not state.consumed_initial_resume and (codex.initial_session_id is not None or codex.resume_last_session))
    )
    session_selector: str | None = None
    if use_resume:
        if state.session_id:
            session_selector = state.session_id
        elif not state.consumed_initial_resume:
            if codex.initial_session_id:
                session_selector = codex.initial_session_id
            elif codex.resume_last_session:
                session_selector = "--last"

    cmd = [codex.binary, "exec", "--output-last-message", str(output_last_message_path)]
    if use_resume:
        cmd.append("resume")
        if codex.output_mode == "json":
            cmd.append("--json")
    else:
        cmd.extend(["-C", str(work_dir)])
        if codex.output_mode == "json":
            cmd.append("--json")
    if codex.model:
        cmd.extend(["--model", codex.model])
    if codex.model_reasoning_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{codex.model_reasoning_effort}"'])
    if codex.skip_git_repo_check:
        cmd.append("--skip-git-repo-check")
    if codex.ephemeral:
        cmd.append("--ephemeral")
    if codex.dangerously_bypass_approvals_and_sandbox:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    cmd.extend(codex.extra_args)
    if use_resume and session_selector:
        cmd.append(session_selector)
    cmd.append(prompt)
    return cmd


def codex_command_mode(codex: CodexConfig, state: SessionState) -> str:
    if codex.mock_responses_file is not None:
        return "mock"
    use_resume = codex.sticky_session and (
        state.session_id is not None
        or (not state.consumed_initial_resume and (codex.initial_session_id is not None or codex.resume_last_session))
    )
    if use_resume:
        return "resume"
    return "exec"


def load_mock_responses(path: Path) -> list[str]:
    if not path.exists():
        raise CodetteError(f"Mock responses file not found: {path}")
    text = path.read_text()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict):
        raw_responses = parsed.get("responses", [])
        if not isinstance(raw_responses, list):
            raise CodetteError("Mock responses JSON object must contain a list at key 'responses'")
        responses = [str(item) for item in raw_responses]
    elif isinstance(parsed, list):
        responses = [str(item) for item in parsed]
    else:
        responses = [
            line.rstrip("\n")
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    if not responses:
        raise CodetteError(f"Mock responses file is empty: {path}")
    return responses


def _run_codex_mock_once(codex: CodexConfig, prompt: str, state: SessionState, verbose: bool) -> str:
    if codex.mock_responses_file is None:
        raise CodetteError("Internal error: mock mode enabled without codex.mock_responses_file")

    if state.mock_responses is None:
        state.mock_responses = load_mock_responses(codex.mock_responses_file)

    if state.mock_index < len(state.mock_responses):
        response = state.mock_responses[state.mock_index]
        used_index = state.mock_index
        state.mock_index += 1
    else:
        if codex.mock_strict:
            raise CodetteError(
                f"Mock responses exhausted after {state.mock_index} turns "
                f"(file: {codex.mock_responses_file})"
            )
        response = state.mock_responses[-1]
        used_index = state.mock_index
        state.mock_index += 1

    if codex.mock_log_file:
        codex.mock_log_file.parent.mkdir(parents=True, exist_ok=True)
        event = {"mock_index": used_index, "prompt": prompt, "response": response}
        with codex.mock_log_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")

    if verbose:
        err(
            f"$ [mock-codex] responses={codex.mock_responses_file} index={used_index}",
            level="muted",
        )
        err(f"Prompt:\n{prompt}\n", level="muted")
        err(f"Mock response:\n{response}\n", level="muted")

    current_ui().capture_assistant_message(response)
    return response


def run_codex_mock(codex: CodexConfig, prompt: str, state: SessionState, verbose: bool) -> str:
    return _run_codex_mock_once(codex, prompt, state, verbose)


class MockCodexRunner:
    def run(
        self,
        codex: CodexConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        _ = work_dir
        response = _run_codex_mock_once(codex, prompt, state, verbose)
        if stop_controller.requested:
            raise StopAfterTurn("Stop requested by user")
        return response


class SubprocessCodexRunner:
    def run(
        self,
        codex: CodexConfig,
        work_dir: Path,
        prompt: str,
        state: SessionState,
        stop_controller: StopController,
        verbose: bool,
    ) -> str:
        fd, temp_path = tempfile.mkstemp(prefix="codette_last_msg_", suffix=".txt")
        os.close(fd)
        output_path = Path(temp_path)
        cmd = build_codex_command(codex, work_dir, prompt, state, output_path)
        if verbose:
            err(f"$ {' '.join(shlex.quote(c) for c in cmd)}", level="muted")
            err(f"Prompt:\n{prompt}\n", level="muted")

        echo_output = codex.output_mode == "text"
        merged_lines: list[str] = []
        return_code: int
        ui_cfg = current_ui().cfg
        transcript_has_raw_stream = echo_output and ui_cfg.transcript_capture_mode == "full" and not state.suppress_console_stream
        def new_collapser() -> ToolOutputCollapser:
            return ToolOutputCollapser(
                enabled=echo_output and ui_cfg.fold_tool_output,
                head_lines=ui_cfg.tool_output_head_lines,
                tail_lines=ui_cfg.tool_output_tail_lines,
            )

        collapser = new_collapser()
        try:
            with subprocess.Popen(
                cmd,
                cwd=str(work_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            ) as proc:
                assert proc.stdout is not None
                for line in proc.stdout:
                    merged_lines.append(line)
                    if echo_output:
                        if state.live_output_callback is not None:
                            state.live_output_callback(line)
                        if state.suppress_console_stream:
                            continue
                        if line.startswith("[tool-output]"):
                            collapser.push(line)
                        else:
                            collapser.finish()
                            collapser = new_collapser()
                            current_ui().emit(
                                line,
                                stream=sys.stdout,
                                level="info",
                                end="",
                                raw=True,
                                transcript_role="raw_output",
                            )
                return_code = proc.wait()
        except KeyboardInterrupt:
            raise

        if echo_output:
            collapser.finish()

        stdout_text = "".join(merged_lines)
        if return_code != 0:
            output_path.unlink(missing_ok=True)
            err_msg = stdout_text.strip() or "unknown error"
            raise CodetteError(f"codex exec failed ({return_code}): {err_msg}")

        if codex.sticky_session:
            thread_id: str | None = None
            if codex.output_mode == "json":
                thread_id = parse_codex_json_output(stdout_text)
            else:
                thread_id = parse_session_id_from_text_output(stdout_text)
            if thread_id:
                state.session_id = thread_id
            state.consumed_initial_resume = True

        if output_path.exists():
            message = output_path.read_text().strip()
        else:
            if codex.output_mode == "json":
                parsed = parse_final_message_from_json_output(stdout_text)
            else:
                parsed = parse_final_message_from_text_output(stdout_text)
            if not parsed:
                raise CodetteError("Could not read final assistant message from output file or parse command output")
            message = parsed
        output_path.unlink(missing_ok=True)

        if not transcript_has_raw_stream:
            current_ui().capture_assistant_message(message)
        if stop_controller.requested:
            raise StopAfterTurn("Stop requested by user")

        return message


def make_codex_runner(codex: CodexConfig) -> CodexRunner:
    if codex.mock_responses_file is not None:
        return MockCodexRunner()
    return SubprocessCodexRunner()


def run_codex(
    codex: CodexConfig,
    work_dir: Path,
    prompt: str,
    state: SessionState,
    stop_controller: StopController,
    verbose: bool,
) -> str:
    return make_codex_runner(codex).run(codex, work_dir, prompt, state, stop_controller, verbose)
