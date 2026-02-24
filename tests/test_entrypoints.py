from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path


class EntrypointTests(unittest.TestCase):
    def test_module_entrypoint_help(self) -> None:
        env = os.environ.copy()
        root = Path(__file__).resolve().parents[1]
        env["PYTHONPATH"] = f"{root / 'src'}" + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [sys.executable, "-m", "codette", "--help"],
            cwd=str(root),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--work-dir", proc.stdout)

    def test_root_shim_entrypoint_help(self) -> None:
        root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, "burn_down.py", "--help"],
            cwd=str(root),
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--session-id", proc.stdout)

    def test_quality_gates_module_entrypoint_help(self) -> None:
        env = os.environ.copy()
        root = Path(__file__).resolve().parents[1]
        env["PYTHONPATH"] = f"{root / 'src'}" + (f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else "")
        proc = subprocess.run(
            [sys.executable, "-m", "codette.quality_gates", "--help"],
            cwd=str(root),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--coverage-min", proc.stdout)


if __name__ == "__main__":
    unittest.main()
