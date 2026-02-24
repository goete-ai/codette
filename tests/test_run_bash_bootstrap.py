from __future__ import annotations

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


class RunBashBootstrapTests(unittest.TestCase):
    def _prepare_sandbox(self, root: Path) -> tuple[Path, Path]:
        repo_root = Path(__file__).resolve().parents[1]
        run_bash_source = repo_root / "run.bash"
        run_bash_copy = root / "run.bash"
        run_bash_copy.write_text(run_bash_source.read_text(encoding="utf-8"), encoding="utf-8")
        run_bash_copy.chmod(0o755)

        (root / "requirements.txt").write_text("", encoding="utf-8")

        venv_bin = root / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        activate = venv_bin / "activate"
        activate.write_text(
            textwrap.dedent(
                f"""\
                VIRTUAL_ENV="{root / '.venv'}"
                export VIRTUAL_ENV
                PATH="{venv_bin}:$PATH"
                export PATH
                """
            ),
            encoding="utf-8",
        )

        call_log = root / "python-calls.log"
        fake_python = venv_bin / "python"
        fake_python.write_text(
            textwrap.dedent(
                f"""\
                #!/usr/bin/env bash
                printf '%s\\n' "$*" >> "{call_log}"
                if [[ "$1" == "-m" && "$2" == "pip" ]]; then
                  echo "BOOTSTRAP STDOUT $*"
                  echo "BOOTSTRAP STDERR $*" >&2
                  exit 0
                fi
                if [[ "$1" == "-m" && "$2" == "venv" ]]; then
                  exit 0
                fi
                echo "unexpected python invocation: $*" >&2
                exit 1
                """
            ),
            encoding="utf-8",
        )
        fake_python.chmod(0o755)

        fake_codette = venv_bin / "codette"
        fake_codette.write_text(
            textwrap.dedent(
                """\
                #!/usr/bin/env bash
                echo "FAKE CODETTE $*"
                """
            ),
            encoding="utf-8",
        )
        fake_codette.chmod(0o755)
        return run_bash_copy, call_log

    def test_run_bash_quiet_bootstrap_hides_pip_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_bash_path, call_log = self._prepare_sandbox(root)

            proc = subprocess.run(
                ["bash", str(run_bash_path), "--help"],
                cwd=str(root),
                env={**os.environ, "CODETTE_QUIET_BOOTSTRAP": "1"},
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("FAKE CODETTE --help", proc.stdout)
            self.assertNotIn("BOOTSTRAP STDOUT", proc.stdout)
            self.assertNotIn("BOOTSTRAP STDERR", proc.stderr)

            calls = call_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 3)
            self.assertTrue(all(call.startswith("-m pip ") for call in calls))

    def test_run_bash_keeps_bootstrap_output_visible_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run_bash_path, call_log = self._prepare_sandbox(root)

            proc = subprocess.run(
                ["bash", str(run_bash_path), "--help"],
                cwd=str(root),
                text=True,
                capture_output=True,
                check=False,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("FAKE CODETTE --help", proc.stdout)
            self.assertIn("BOOTSTRAP STDOUT", proc.stdout)
            self.assertIn("BOOTSTRAP STDERR", proc.stderr)

            calls = call_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 3)
            self.assertTrue(all(call.startswith("-m pip ") for call in calls))


if __name__ == "__main__":
    unittest.main()
