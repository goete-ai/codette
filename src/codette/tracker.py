from __future__ import annotations

import re
from pathlib import Path

TASK_ID_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]*-\d+)\b")
BULLET_LINE_RE = re.compile(r"^\s*-\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")


def todo_task_line(todo_path: Path, task_id: str) -> str | None:
    """The text of the first TODO.md bullet naming ``task_id``, or None."""
    if not todo_path.exists():
        return None
    for line in todo_path.read_text().splitlines():
        bullet = BULLET_LINE_RE.match(line)
        if not bullet:
            continue
        match = TASK_ID_RE.search(bullet.group(1))
        if match and match.group(1) == task_id:
            return bullet.group(1)
    return None
