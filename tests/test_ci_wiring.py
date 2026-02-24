from __future__ import annotations

import unittest
from pathlib import Path


class CIWiringTests(unittest.TestCase):
    def test_ci_workflow_runs_quality_gates(self) -> None:
        root = Path(__file__).resolve().parents[1]
        workflow = root / ".github" / "workflows" / "ci.yml"
        self.assertTrue(workflow.exists(), "Expected CI workflow file at .github/workflows/ci.yml")

        text = workflow.read_text()
        self.assertIn("name: codette-ci", text)
        self.assertIn("pull_request:", text)
        self.assertIn("COVERAGE_MIN", text)
        self.assertIn("python -m codette.quality_gates", text)
        self.assertIn("python -m pip install -r requirements.txt", text)
        self.assertIn("python -m pip install -e .[dev]", text)


if __name__ == "__main__":
    unittest.main()
