from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codette.tracker import todo_task_line


class TrackerTests(unittest.TestCase):
    def test_todo_task_line_finds_the_task_bullet(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            todo = Path(td) / "TODO.md"
            todo.write_text("# TODO\n- [ ] TASK-1: first\n- [ ] TASK-2: second, no tests\n")
            self.assertEqual(todo_task_line(todo, "TASK-2"), "TASK-2: second, no tests")
            self.assertIsNone(todo_task_line(todo, "TASK-3"))

    def test_todo_task_line_without_todo_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(todo_task_line(Path(td) / "TODO.md", "TASK-1"))


if __name__ == "__main__":
    unittest.main()
