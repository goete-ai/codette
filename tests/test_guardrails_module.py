from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from codette.common import BurnDownError
from codette.guardrails import audit_commit_scope, enforce_commit_scope


def _has_git() -> bool:
    cmd = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
    return cmd.returncode == 0


@unittest.skipUnless(_has_git(), "git is required for guardrail tests")
class GuardrailsModuleTests(unittest.TestCase):
    def test_audit_commit_scope_detects_out_of_scope_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            outside_dir = root / "outside"
            work_dir.mkdir()
            outside_dir.mkdir()

            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)
            (work_dir / "inside.txt").write_text("inside\n")
            (outside_dir / "outside.txt").write_text("outside\n")
            subprocess.run(["git", "add", "work/inside.txt", "outside/outside.txt"], cwd=str(root), check=True)

            audit = audit_commit_scope(work_dir)
            self.assertTrue(audit.in_git_repo)
            self.assertIn("work/inside.txt", audit.staged_paths)
            self.assertIn("outside/outside.txt", audit.staged_paths)
            self.assertIn("outside/outside.txt", audit.out_of_scope_paths)

    def test_enforce_commit_scope_allows_in_scope_files_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            work_dir.mkdir()
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)
            (work_dir / "inside.txt").write_text("inside\n")
            subprocess.run(["git", "add", "work/inside.txt"], cwd=str(root), check=True)

            audit = enforce_commit_scope(work_dir)
            self.assertTrue(audit.in_git_repo)
            self.assertEqual(audit.out_of_scope_paths, [])

    def test_enforce_commit_scope_raises_for_out_of_scope_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            outside_dir = root / "outside"
            work_dir.mkdir()
            outside_dir.mkdir()
            subprocess.run(["git", "init"], cwd=str(root), check=True, capture_output=True, text=True)
            (outside_dir / "outside.txt").write_text("outside\n")
            subprocess.run(["git", "add", "outside/outside.txt"], cwd=str(root), check=True)

            with self.assertRaises(BurnDownError):
                enforce_commit_scope(work_dir)


if __name__ == "__main__":
    unittest.main()
