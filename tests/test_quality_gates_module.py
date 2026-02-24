from __future__ import annotations

import io
import subprocess
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from codette.common import BurnDownError
from codette.quality_gates import (
    QualityGateConfig,
    build_commands,
    main,
    parse_coverage_min,
    run_quality_gates,
)


class QualityGatesModuleTests(unittest.TestCase):
    def test_parse_coverage_min_blank_values_disable_threshold(self) -> None:
        self.assertIsNone(parse_coverage_min(None))
        self.assertIsNone(parse_coverage_min(""))
        self.assertIsNone(parse_coverage_min("   "))

    def test_parse_coverage_min_accepts_valid_numbers(self) -> None:
        self.assertEqual(parse_coverage_min("0"), 0.0)
        self.assertEqual(parse_coverage_min("85"), 85.0)
        self.assertEqual(parse_coverage_min("99.5"), 99.5)

    def test_parse_coverage_min_rejects_invalid_values(self) -> None:
        with self.assertRaises(BurnDownError):
            parse_coverage_min("-1")
        with self.assertRaises(BurnDownError):
            parse_coverage_min("101")
        with self.assertRaises(BurnDownError):
            parse_coverage_min("not-a-number")

    def test_build_commands_without_coverage_uses_unittest(self) -> None:
        cmds = build_commands(QualityGateConfig(), python_bin="python3")
        self.assertEqual(
            cmds,
            [
                ["python3", "-m", "ruff", "check", "src", "tests"],
                ["python3", "-m", "mypy", "src"],
                ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"],
            ],
        )

    def test_build_commands_with_coverage_threshold_uses_coverage_report(self) -> None:
        cmds = build_commands(QualityGateConfig(coverage_min=87.5), python_bin="python3")
        self.assertEqual(
            cmds,
            [
                ["python3", "-m", "ruff", "check", "src", "tests"],
                ["python3", "-m", "mypy", "src"],
                ["python3", "-m", "coverage", "run", "-m", "unittest", "discover", "-s", "tests", "-v"],
                ["python3", "-m", "coverage", "report", "--fail-under", "87.5"],
            ],
        )

    def test_run_quality_gates_stops_after_first_failure(self) -> None:
        seen: list[list[str]] = []

        def fake_runner(command: list[str]) -> int:
            seen.append(command)
            if command[2] == "mypy":
                return 1
            return 0

        rc = run_quality_gates(QualityGateConfig(), python_bin="python3", run_fn=fake_runner)
        self.assertEqual(rc, 1)
        self.assertEqual(
            seen,
            [
                ["python3", "-m", "ruff", "check", "src", "tests"],
                ["python3", "-m", "mypy", "src"],
            ],
        )

    def test_run_quality_gates_returns_zero_when_all_pass(self) -> None:
        rc = run_quality_gates(QualityGateConfig(run_ruff=False, run_mypy=False), python_bin="python3", run_fn=lambda _: 0)
        self.assertEqual(rc, 0)

    def test_main_returns_two_for_invalid_threshold(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = main(["--coverage-min", "oops"])
        self.assertEqual(rc, 2)
        self.assertIn("quality-gates:", stderr.getvalue())

    def test_main_forwards_flags_to_runner(self) -> None:
        captured: dict[str, object] = {}

        def fake_run_quality_gates(cfg: QualityGateConfig, *, python_bin: str, run_fn=None) -> int:
            _ = run_fn
            captured["cfg"] = cfg
            captured["python_bin"] = python_bin
            return 0

        with patch("codette.quality_gates.run_quality_gates", side_effect=fake_run_quality_gates):
            rc = main(["--python-bin", "python-custom", "--skip-ruff", "--coverage-min", "88"])

        self.assertEqual(rc, 0)
        cfg = captured["cfg"]
        assert isinstance(cfg, QualityGateConfig)
        self.assertFalse(cfg.run_ruff)
        self.assertTrue(cfg.run_mypy)
        self.assertEqual(cfg.coverage_min, 88.0)
        self.assertEqual(captured["python_bin"], "python-custom")

    def test_default_runner_returns_subprocess_rc(self) -> None:
        with patch("codette.quality_gates.subprocess.run", return_value=subprocess.CompletedProcess([], 3)):
            rc = run_quality_gates(QualityGateConfig(run_ruff=False, run_mypy=False), python_bin="python3")
        self.assertEqual(rc, 3)


if __name__ == "__main__":
    unittest.main()
