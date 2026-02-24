from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .common import CodetteError

TASK_ID_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]*-\d+)\b")
BULLET_LINE_RE = re.compile(r"^\s*-\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")
TODO_CHECKBOX_RE = re.compile(r"^\s*-\s+\[[ xX]\]\s+(.+?)\s*$")


@dataclass(frozen=True)
class TaskOccurrence:
    task_id: str
    line_no: int
    line_index: int
    line_text: str


@dataclass(frozen=True)
class TrackerSnapshot:
    todo: list[TaskOccurrence]
    done: list[TaskOccurrence]


def _parse_task_occurrences(text: str) -> list[TaskOccurrence]:
    occurrences: list[TaskOccurrence] = []
    for index, line in enumerate(text.splitlines()):
        bullet = BULLET_LINE_RE.match(line)
        if not bullet:
            continue
        match = TASK_ID_RE.search(bullet.group(1))
        if not match:
            continue
        occurrences.append(
            TaskOccurrence(
                task_id=match.group(1),
                line_no=index + 1,
                line_index=index,
                line_text=line,
            )
        )
    return occurrences


def parse_tracker_snapshot(todo_path: Path, done_path: Path) -> TrackerSnapshot:
    todo = _parse_task_occurrences(todo_path.read_text())
    done = _parse_task_occurrences(done_path.read_text())
    return TrackerSnapshot(todo=todo, done=done)


def _duplicate_report(occurrences: list[TaskOccurrence]) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {}
    for occ in occurrences:
        grouped.setdefault(occ.task_id, []).append(occ.line_no)
    return {task_id: lines for task_id, lines in grouped.items() if len(lines) > 1}


def _assert_no_duplicates(snapshot: TrackerSnapshot, *, allow_cross_duplicate_for: str | None = None) -> None:
    todo_dupes = _duplicate_report(snapshot.todo)
    if todo_dupes:
        detail = ", ".join(f"{task_id}@TODO{lines}" for task_id, lines in sorted(todo_dupes.items()))
        raise CodetteError(f"Duplicate task IDs in TODO.md: {detail}")

    done_dupes = _duplicate_report(snapshot.done)
    if done_dupes:
        detail = ", ".join(f"{task_id}@DONE{lines}" for task_id, lines in sorted(done_dupes.items()))
        raise CodetteError(f"Duplicate task IDs in DONE.md: {detail}")

    todo_ids = Counter(occ.task_id for occ in snapshot.todo)
    done_ids = Counter(occ.task_id for occ in snapshot.done)
    overlap = sorted(set(todo_ids) & set(done_ids))
    disallowed = [task_id for task_id in overlap if task_id != allow_cross_duplicate_for]
    if disallowed:
        raise CodetteError(
            "Task IDs appear in both TODO.md and DONE.md: " + ", ".join(disallowed)
        )


def next_todo_task_id(todo_path: Path, done_path: Path) -> str | None:
    snapshot = parse_tracker_snapshot(todo_path, done_path)
    _assert_no_duplicates(snapshot)
    if not snapshot.todo:
        return None
    return snapshot.todo[0].task_id


def _line_for_done(todo_line: str) -> str:
    checked = TODO_CHECKBOX_RE.match(todo_line)
    if checked:
        return f"- {checked.group(1)}"
    return todo_line.strip()


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines).rstrip("\n") + "\n")


def reconcile_task_move(todo_path: Path, done_path: Path, task_id: str) -> bool:
    snapshot = parse_tracker_snapshot(todo_path, done_path)
    _assert_no_duplicates(snapshot, allow_cross_duplicate_for=task_id)

    todo_matches = [occ for occ in snapshot.todo if occ.task_id == task_id]
    done_matches = [occ for occ in snapshot.done if occ.task_id == task_id]

    if not todo_matches and done_matches:
        return False
    if not todo_matches and not done_matches:
        raise CodetteError(f"Task {task_id!r} not found in TODO.md or DONE.md during tracker reconciliation")

    todo_lines = todo_path.read_text().splitlines()
    done_lines = done_path.read_text().splitlines()

    changed = False
    if todo_matches:
        idx = todo_matches[0].line_index
        moved_line = todo_lines[idx]
        del todo_lines[idx]
        changed = True

        if not done_matches:
            done_lines.append(_line_for_done(moved_line))
            changed = True

    if changed:
        _write_lines(todo_path, todo_lines)
        _write_lines(done_path, done_lines)

    return changed
