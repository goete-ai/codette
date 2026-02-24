from __future__ import annotations

import unittest
from pathlib import Path


class GettingStartedDocTests(unittest.TestCase):
    @staticmethod
    def _doc_text() -> str:
        path = Path("docs/getting-started.md")
        if not path.exists():
            raise AssertionError(f"Missing getting started document: {path}")
        return path.read_text(encoding="utf-8")

    def test_doc_exists_and_declares_scope(self) -> None:
        text = self._doc_text()
        self.assertIn("# Codette Getting Started Guide", text)
        self.assertIn("first Codette run", text)

    def test_doc_covers_prerequisites_and_quickstart(self) -> None:
        text = self._doc_text()
        self.assertIn("## Prerequisites", text)
        self.assertIn("Python 3.11+", text)
        self.assertIn("## 10-Minute Quickstart", text)
        self.assertIn("cp codette.toml.example codette.toml", text)
        self.assertIn("chmod +x run.bash", text)
        self.assertIn("--dry-run", text)
        self.assertIn("--max-tasks 1", text)

    def test_doc_covers_validation_commands(self) -> None:
        text = self._doc_text()
        self.assertIn("## Recommended Validation Commands", text)
        self.assertIn("python3 -m unittest discover -s tests -v", text)
        self.assertIn("python -m codette.quality_gates", text)
        self.assertIn("docker run --rm", text)

    def test_doc_covers_common_troubleshooting_cases(self) -> None:
        text = self._doc_text()
        self.assertIn("## Troubleshooting", text)
        self.assertIn("no_task", text)
        self.assertIn("--tracker-backup", text)
        self.assertIn("scope guardrail", text)

    def test_doc_links_next_documents(self) -> None:
        text = self._doc_text()
        self.assertIn("## Next Documents", text)
        self.assertIn("README.md", text)


if __name__ == "__main__":
    unittest.main()
