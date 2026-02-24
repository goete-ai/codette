from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from codette.common import BurnDownError
from codette.tracker import next_todo_task_id, reconcile_task_move


class TrackerModuleTests(unittest.TestCase):
    def test_next_todo_task_id_returns_first_in_file_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            todo = root / "TODO.md"
            done = root / "DONE.md"
            todo.write_text("# TODO\n- [ ] TASK-2: second\n- [ ] TASK-3: third\n")
            done.write_text("# Done\n")
            self.assertEqual(next_todo_task_id(todo, done), "TASK-2")

    def test_next_todo_task_id_detects_duplicate_ids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            todo = root / "TODO.md"
            done = root / "DONE.md"
            todo.write_text("# TODO\n- [ ] TASK-2: a\n- [ ] TASK-2: b\n")
            done.write_text("# Done\n")
            with self.assertRaises(BurnDownError):
                next_todo_task_id(todo, done)

    def test_next_todo_task_id_detects_cross_file_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            todo = root / "TODO.md"
            done = root / "DONE.md"
            todo.write_text("# TODO\n- [ ] TASK-2: a\n")
            done.write_text("# Done\n- TASK-2: done\n")
            with self.assertRaises(BurnDownError):
                next_todo_task_id(todo, done)

    def test_reconcile_task_move_moves_task_when_codex_did_not(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            todo = root / "TODO.md"
            done = root / "DONE.md"
            todo.write_text("# TODO\n- [ ] TASK-2: demo\n")
            done.write_text("# Done\n")
            changed = reconcile_task_move(todo, done, "TASK-2")
            self.assertTrue(changed)
            self.assertNotIn("TASK-2", todo.read_text())
            self.assertIn("- TASK-2: demo", done.read_text())

    def test_reconcile_task_move_is_noop_when_already_moved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            todo = root / "TODO.md"
            done = root / "DONE.md"
            todo.write_text("# TODO\n")
            done.write_text("# Done\n- TASK-2: demo\n")
            changed = reconcile_task_move(todo, done, "TASK-2")
            self.assertFalse(changed)

    def test_reconcile_task_move_removes_todo_duplicate_for_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            todo = root / "TODO.md"
            done = root / "DONE.md"
            todo.write_text("# TODO\n- [ ] TASK-2: demo\n")
            done.write_text("# Done\n- TASK-2: demo\n")
            changed = reconcile_task_move(todo, done, "TASK-2")
            self.assertTrue(changed)
            self.assertNotIn("TASK-2", todo.read_text())
            self.assertEqual(done.read_text().count("TASK-2"), 1)

    def test_reconcile_task_move_raises_when_missing_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            todo = root / "TODO.md"
            done = root / "DONE.md"
            todo.write_text("# TODO\n")
            done.write_text("# Done\n")
            with self.assertRaises(BurnDownError):
                reconcile_task_move(todo, done, "TASK-2")


if __name__ == "__main__":
    unittest.main()
