from __future__ import annotations

import os
import secrets
import shlex
import subprocess
import tempfile
import textwrap
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


REPO_ROOT = Path(__file__).resolve().parents[1]


def _has_tmux() -> bool:
    try:
        cmd = subprocess.run(["tmux", "-V"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return False
    return cmd.returncode == 0


def _has_git() -> bool:
    try:
        cmd = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return False
    return cmd.returncode == 0


def _run_tmux(server_name: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["tmux", "-L", server_name, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _tmux_socket_path(server_name: str) -> Path:
    # Where tmux puts -L sockets: $TMUX_TMPDIR or /tmp, not Python's temp dir (/var/folders/... on macOS).
    return Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / server_name


def _tmux_server_in_use(server_name: str) -> bool:
    probe = _run_tmux(server_name, ["has-session"])
    if probe.returncode == 0:
        return True
    return _tmux_socket_path(server_name).exists()


def _pick_unused_tmux_server_name() -> str:
    for _ in range(40):
        name = f"codette-fold-{secrets.token_hex(8)}"
        if not _tmux_server_in_use(name):
            return name
    raise AssertionError("Could not find an unused temporary tmux server name")


@contextmanager
def _temporary_tmux_server() -> Iterator[str]:
    server_name = _pick_unused_tmux_server_name()
    try:
        yield server_name
    finally:
        _run_tmux(server_name, ["kill-server"])
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _tmux_server_in_use(server_name):
            time.sleep(0.05)
        socket_path = _tmux_socket_path(server_name)
        if socket_path.exists():
            socket_path.unlink(missing_ok=True)


def _capture_pane(server_name: str, target: str) -> str:
    captured = _run_tmux(server_name, ["capture-pane", "-p", "-S", "-2000", "-t", target])
    if captured.returncode != 0:
        raise AssertionError(f"tmux capture-pane failed: {captured.stderr.strip()}")
    return captured.stdout


def _wait_for_pane_text(*, server_name: str, target: str, needle: str, timeout_seconds: float = 20.0) -> str:
    deadline = time.monotonic() + timeout_seconds
    latest = ""
    while time.monotonic() < deadline:
        latest = _capture_pane(server_name, target)
        if needle in latest:
            return latest
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for {needle!r}. Last output:\n{latest}")


def _write_fake_codex_binary(
    path: Path,
    state_file: Path,
    *,
    emit_non_tool_sandwich: bool = False,
    initial_delay_seconds: float = 0.0,
    initial_response_large_lines: int = 0,
    is_done_delay_seconds: float = 0.0,
) -> None:
    path.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import json
            import sys
            import time
            from pathlib import Path

            argv = sys.argv
            output_path = Path(argv[argv.index("--output-last-message") + 1])
            prompt = argv[-1]
            state_path = Path({str(state_file)!r})
            if state_path.exists():
                state = json.loads(state_path.read_text(encoding="utf-8"))
            else:
                state = {{"derive_calls": 0}}

            if prompt == "derive":
                state["derive_calls"] += 1
                response = "TASK-1" if state["derive_calls"] == 1 else "no_task"
            elif prompt.startswith("initial ") and {initial_response_large_lines!r} > 0:
                response = "\\n".join(
                    f"resp line {{i:03d}}" for i in range(1, {initial_response_large_lines!r} + 1)
                )
            elif prompt.startswith("is_done "):
                if {is_done_delay_seconds!r} > 0:
                    time.sleep({is_done_delay_seconds!r})
                response = "y"
            else:
                response = "ok"

            def emit_item(item):
                print(json.dumps({{"type": "item.completed", "item": item}}))

            print(json.dumps({{"type": "thread.started", "thread_id": "fake-thread"}}))
            if prompt.startswith("initial "):
                if {initial_delay_seconds!r} > 0:
                    time.sleep({initial_delay_seconds!r})
                if {emit_non_tool_sandwich!r}:
                    emit_item({{"type": "agent_message", "text": "NONTOOL preface line"}})
                tool_output = "\\n".join(
                    f"[tool-output] initial line {{i:03d}}" for i in range(1, 121)
                )
                emit_item({{"type": "command_execution", "aggregated_output": tool_output}})
                if {emit_non_tool_sandwich!r}:
                    emit_item({{"type": "agent_message", "text": "NONTOOL trailer line"}})
            else:
                emit_item(
                    {{"type": "command_execution", "aggregated_output": f"[tool-output] {{prompt}}"}}
                )
            emit_item({{"type": "agent_message", "text": response}})

            state_path.write_text(json.dumps(state), encoding="utf-8")
            output_path.write_text(response, encoding="utf-8")
            """
        ),
        encoding="utf-8",
    )
    path.chmod(0o755)


@unittest.skipUnless(_has_tmux(), "tmux is required for tmux integration tests")
@unittest.skipUnless(_has_git(), "git is required for tmux integration tests")
class TmuxIntegrationTests(unittest.TestCase):
    def test_tool_output_is_not_echoed_in_tmux(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: fold test\n", encoding="utf-8")
            (work_dir / "DONE.md").write_text("# Done\n", encoding="utf-8")
            (work_dir / "in_scope.txt").write_text("staged\n", encoding="utf-8")

            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)
            subprocess.run(["git", "add", "work/in_scope.txt"], cwd=str(root), check=True, capture_output=True, text=True)

            state_file = root / "fake_codex_state.json"
            fake_codex = root / "fake_codex"
            _write_fake_codex_binary(fake_codex, state_file)

            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    f"""\
                    [codex]
                    binary = "{fake_codex}"
                    output_mode = "text"
                    sticky_session = false

                    [behavior]
                    max_keep_going = 3
                    stop_on_task_error = true
                    wip_commit_every_n_turns = 0
                    yes_values = ["y", "yes"]
                    no_values = ["n", "no"]
                    none_values = ["", "none", "null", "no_task"]

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {{task_id}}"
                    is_done = "is_done {{task_id}}"
                    keep_going = "keep_going {{task_id}}"
                    move_to_done = "move_to_done {{task_id}}"
                    commit = "commit {{task_id}}"
                    wip_commit = "wip {{task_id}} {{turn_count}}"

                    [ui]
                    color = "never"
                    transcript_enabled = false
                    fold_tool_output = true
                    tool_output_head_lines = 2
                    tool_output_tail_lines = 0
                    """
                ),
                encoding="utf-8",
            )

            with _temporary_tmux_server() as server_name:
                session_name = f"s-{secrets.token_hex(4)}"
                created = _run_tmux(server_name, ["new-session", "-d", "-s", session_name])
                self.assertEqual(created.returncode, 0, created.stderr)

                target = f"{session_name}:0.0"
                command = " ".join(
                    [
                        "cd",
                        shlex.quote(str(REPO_ROOT)),
                        "&&",
                        "PYTHONPATH=src",
                        shlex.quote("python3"),
                        "-m",
                        "codette",
                        "--config",
                        shlex.quote(str(config_path)),
                        "--work-dir",
                        shlex.quote(str(work_dir)),
                        "--max-tasks",
                        "1",
                        "--no-checkpoint",
                        "--no-event-log",
                    ]
                )
                sent = _run_tmux(server_name, ["send-keys", "-t", target, command, "C-m"])
                self.assertEqual(sent.returncode, 0, sent.stderr)

                pane = _wait_for_pane_text(
                    server_name=server_name,
                    target=target,
                    needle="Codette run finished. Tasks completed: 1",
                    timeout_seconds=30.0,
                )

                self.assertNotIn("output folded", pane)
                self.assertNotIn("[tool-output]", pane)

    def test_tool_output_suppression_keeps_agent_messages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            (work_dir / "TODO.md").write_text("# TODO\n- [ ] TASK-1: fold scope test\n", encoding="utf-8")
            (work_dir / "DONE.md").write_text("# Done\n", encoding="utf-8")
            (work_dir / "in_scope.txt").write_text("staged\n", encoding="utf-8")

            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)
            subprocess.run(["git", "add", "work/in_scope.txt"], cwd=str(root), check=True, capture_output=True, text=True)

            state_file = root / "fake_codex_state.json"
            fake_codex = root / "fake_codex"
            _write_fake_codex_binary(fake_codex, state_file, emit_non_tool_sandwich=True)

            config_path = root / "burn_down.toml"
            config_path.write_text(
                textwrap.dedent(
                    f"""\
                    [codex]
                    binary = "{fake_codex}"
                    output_mode = "text"
                    sticky_session = false

                    [behavior]
                    max_keep_going = 3
                    stop_on_task_error = true
                    wip_commit_every_n_turns = 0
                    yes_values = ["y", "yes"]
                    no_values = ["n", "no"]
                    none_values = ["", "none", "null", "no_task"]

                    [prompts]
                    derive_task_id = "derive"
                    initial = "initial {{task_id}}"
                    is_done = "is_done {{task_id}}"
                    keep_going = "keep_going {{task_id}}"
                    move_to_done = "move_to_done {{task_id}}"
                    commit = "commit {{task_id}}"
                    wip_commit = "wip {{task_id}} {{turn_count}}"

                    [ui]
                    color = "never"
                    transcript_enabled = false
                    fold_tool_output = true
                    tool_output_head_lines = 2
                    tool_output_tail_lines = 0
                    """
                ),
                encoding="utf-8",
            )

            with _temporary_tmux_server() as server_name:
                session_name = f"s-{secrets.token_hex(4)}"
                created = _run_tmux(server_name, ["new-session", "-d", "-s", session_name])
                self.assertEqual(created.returncode, 0, created.stderr)

                target = f"{session_name}:0.0"
                command = " ".join(
                    [
                        "cd",
                        shlex.quote(str(REPO_ROOT)),
                        "&&",
                        "PYTHONPATH=src",
                        shlex.quote("python3"),
                        "-m",
                        "codette",
                        "--config",
                        shlex.quote(str(config_path)),
                        "--work-dir",
                        shlex.quote(str(work_dir)),
                        "--max-tasks",
                        "1",
                        "--no-checkpoint",
                        "--no-event-log",
                    ]
                )
                sent = _run_tmux(server_name, ["send-keys", "-t", target, command, "C-m"])
                self.assertEqual(sent.returncode, 0, sent.stderr)

                pane = _wait_for_pane_text(
                    server_name=server_name,
                    target=target,
                    needle="Codette run finished. Tasks completed: 1",
                    timeout_seconds=30.0,
                )

                self.assertNotIn("output folded", pane)
                self.assertNotIn("[tool-output]", pane)
                self.assertIn("NONTOOL preface line", pane)
                self.assertIn("NONTOOL trailer line", pane)


if __name__ == "__main__":
    unittest.main()
