from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable

from .common import CodetteError


@dataclass(frozen=True)
class QualityGateConfig:
    run_ruff: bool = True
    run_mypy: bool = True
    coverage_min: float | None = None


def parse_coverage_min(raw: str | None) -> float | None:
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None

    try:
        threshold = float(value)
    except ValueError as exc:  # pragma: no cover - handled by tests through exception path
        raise CodetteError(f"Invalid coverage threshold {raw!r}; expected a number in [0, 100]") from exc

    if threshold < 0 or threshold > 100:
        raise CodetteError(f"Invalid coverage threshold {raw!r}; expected a number in [0, 100]")
    return threshold


def _format_threshold(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return f"{value:.2f}".rstrip("0").rstrip(".")


def build_commands(cfg: QualityGateConfig, *, python_bin: str) -> list[list[str]]:
    commands: list[list[str]] = []
    if cfg.run_ruff:
        commands.append([python_bin, "-m", "ruff", "check", "src", "tests"])
    if cfg.run_mypy:
        commands.append([python_bin, "-m", "mypy", "src"])

    if cfg.coverage_min is None:
        commands.append([python_bin, "-m", "unittest", "discover", "-s", "tests", "-v"])
    else:
        commands.append([python_bin, "-m", "coverage", "run", "-m", "unittest", "discover", "-s", "tests", "-v"])
        commands.append([python_bin, "-m", "coverage", "report", "--fail-under", _format_threshold(cfg.coverage_min)])
    return commands


RunFn = Callable[[list[str]], int]


def _default_run(command: list[str]) -> int:
    proc = subprocess.run(command, check=False)
    return int(proc.returncode)


def run_quality_gates(cfg: QualityGateConfig, *, python_bin: str, run_fn: RunFn | None = None) -> int:
    runner = run_fn or _default_run
    for command in build_commands(cfg, python_bin=python_bin):
        print(f"$ {' '.join(shlex.quote(part) for part in command)}")
        rc = runner(command)
        if rc != 0:
            return rc
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run codette static quality gates (ruff, mypy, tests, optional coverage threshold)."
    )
    parser.add_argument(
        "--python-bin",
        default=sys.executable,
        help="Python interpreter used to run tooling commands (default: current interpreter)",
    )
    parser.add_argument(
        "--coverage-min",
        default=os.getenv("COVERAGE_MIN", ""),
        help="Optional minimum test coverage percentage (0-100). Empty disables coverage threshold.",
    )
    parser.add_argument("--skip-ruff", action="store_true", help="Skip ruff lint checks")
    parser.add_argument("--skip-mypy", action="store_true", help="Skip mypy type checks")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        coverage_min = parse_coverage_min(args.coverage_min)
    except CodetteError as exc:
        print(f"quality-gates: {exc}", file=sys.stderr)
        return 2

    cfg = QualityGateConfig(
        run_ruff=not args.skip_ruff,
        run_mypy=not args.skip_mypy,
        coverage_min=coverage_min,
    )
    return run_quality_gates(cfg, python_bin=args.python_bin)


if __name__ == "__main__":
    raise SystemExit(main())
