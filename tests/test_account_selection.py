from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codette.account_selection import (
    NoAvailableAccountError,
    best_claude_account,
    claude_account_command,
    codex_account_command,
    resolve_codex_account,
)
from codette.common import CodetteError


class AccountSelectionTests(unittest.TestCase):
    def test_only_no_usable_accounts_is_retryable(self) -> None:
        for message, retryable in (
            ("account: No managed Codex account is currently usable.", True),
            ("account: No managed Codex accounts found.", False),
            ("account: Invalid arguments", False),
        ):
            with self.subTest(message=message), patch(
                "codette.account_selection.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr=message),
            ):
                with self.assertRaises(CodetteError) as caught:
                    resolve_codex_account(account_name=None, best_account=True, codex_binary="codex")
                self.assertEqual(isinstance(caught.exception, NoAvailableAccountError), retryable)

    def test_claude_best_uses_claude_helper_and_binary(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout="bootstrap\nwork\n", stderr="warning: x: logged out\n")
        with (
            patch.dict(os.environ, {"CODETTE_CLAUDE_ACCOUNT_COMMAND": "/tools/claude-account"}),
            patch("codette.account_selection.subprocess.run", return_value=completed) as run,
        ):
            self.assertEqual(
                best_claude_account("/opt/claude"), ("work", ("bootstrap", "warning: x: logged out"))
            )
        self.assertEqual(run.call_args.args[0], ["/tools/claude-account", "best"])
        self.assertEqual(run.call_args.kwargs["env"]["CLAUDE_BIN"], "/opt/claude")

    def test_claude_best_only_no_usable_accounts_is_retryable(self) -> None:
        for message, retryable in (
            ("claude-account: error: No managed Claude Code account is currently usable.", True),
            ("claude-account: error: No managed Claude Code accounts found.", False),
            ("account: No managed Codex account is currently usable.", False),
        ):
            with self.subTest(message=message), patch(
                "codette.account_selection.subprocess.run",
                return_value=subprocess.CompletedProcess([], 2, stdout="", stderr=message),
            ):
                with self.assertRaisesRegex(CodetteError, "Claude account helper failed") as caught:
                    best_claude_account("claude", account_command=Path("/tools/claude-account"))
                self.assertEqual(isinstance(caught.exception, NoAvailableAccountError), retryable)

    def test_named_account_uses_home_verb_and_configured_codex_binary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            account_home = Path(td).resolve()
            completed = subprocess.CompletedProcess(
                [],
                0,
                stdout=f"{account_home}\n",
                stderr="",
            )
            with patch("codette.account_selection.subprocess.run", return_value=completed) as run:
                resolution = resolve_codex_account(
                    account_name="work",
                    best_account=False,
                    codex_binary="/opt/codex",
                    account_command=Path("/tools/account"),
                )

        self.assertIsNotNone(resolution)
        assert resolution is not None
        self.assertEqual(resolution.codex_home, account_home)
        self.assertEqual(run.call_args.args[0], ["/tools/account", "home", "work"])
        self.assertEqual(run.call_args.kwargs["env"]["CODEX_BIN"], "/opt/codex")

    def test_best_account_resolves_the_live_account_name_to_a_home(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            account_home = Path(td).resolve()
            best_completed = subprocess.CompletedProcess(
                [],
                0,
                stdout="bootstrap detail\nwork\n",
                stderr="warning: one profile was unavailable\n",
            )
            home_completed = subprocess.CompletedProcess(
                [],
                0,
                stdout=f"{account_home}\n",
                stderr="",
            )
            with patch(
                "codette.account_selection.subprocess.run",
                side_effect=[best_completed, home_completed],
            ) as run:
                resolution = resolve_codex_account(
                    account_name=None,
                    best_account=True,
                    codex_binary="codex",
                    account_command=Path("/tools/account"),
                )

        self.assertIsNotNone(resolution)
        assert resolution is not None
        self.assertEqual(resolution.codex_home, account_home)
        self.assertEqual(
            [invocation.args[0] for invocation in run.call_args_list],
            [["/tools/account", "best"], ["/tools/account", "home", "work"]],
        )
        self.assertEqual(
            resolution.diagnostics,
            ("bootstrap detail", "warning: one profile was unavailable"),
        )

    def test_named_account_home_is_cached(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            account_home = Path(td).resolve()
            completed = subprocess.CompletedProcess([], 0, stdout=f"{account_home}\n", stderr="")
            home_cache: dict[tuple[str, str], Path] = {}
            with patch(
                "codette.account_selection.subprocess.run",
                return_value=completed,
            ) as run:
                resolutions = [
                    resolve_codex_account(
                        account_name="work",
                        best_account=False,
                        codex_binary="codex",
                        account_command=Path("/tools/account"),
                        home_cache=home_cache,
                    )
                    for _ in range(2)
                ]

        self.assertEqual([resolution.codex_home for resolution in resolutions if resolution], [account_home] * 2)
        run.assert_called_once()

    def test_best_is_requeried_while_each_account_home_is_cached(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first_home = root / "first"
            second_home = root / "second"
            first_home.mkdir()
            second_home.mkdir()
            first_home = first_home.resolve()
            second_home = second_home.resolve()
            results = [
                subprocess.CompletedProcess([], 0, stdout="first\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout=f"{first_home}\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout="second\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout=f"{second_home}\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout="first\n", stderr=""),
            ]
            home_cache: dict[tuple[str, str], Path] = {}
            with patch("codette.account_selection.subprocess.run", side_effect=results) as run:
                resolutions = [
                    resolve_codex_account(
                        account_name=None,
                        best_account=True,
                        codex_binary="codex",
                        account_command=Path("/tools/account"),
                        home_cache=home_cache,
                    )
                    for _ in range(3)
                ]

        self.assertEqual(
            [resolution.codex_home for resolution in resolutions if resolution],
            [first_home, second_home, first_home],
        )
        self.assertEqual(
            [invocation.args[0] for invocation in run.call_args_list],
            [
                ["/tools/account", "best"],
                ["/tools/account", "home", "first"],
                ["/tools/account", "best"],
                ["/tools/account", "home", "second"],
                ["/tools/account", "best"],
            ],
        )

    def test_no_selection_does_not_invoke_account_helper(self) -> None:
        with patch("codette.account_selection.subprocess.run") as run:
            resolution = resolve_codex_account(
                account_name=None,
                best_account=False,
                codex_binary="codex",
            )

        self.assertIsNone(resolution)
        run.assert_not_called()

    def test_account_commands_default_to_the_bundled_helpers_then_path(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODETTE_ACCOUNT_COMMAND", None)
            os.environ.pop("CODETTE_CLAUDE_ACCOUNT_COMMAND", None)
            helpers = Path(td)
            with patch("codette.account_selection.HELPERS_DIR", helpers):
                self.assertEqual(codex_account_command(), Path("codex-account"))
                self.assertEqual(claude_account_command(), Path("claude-account"))
                for name in ("codex-account", "claude-account"):
                    launcher = helpers / name / "bin" / "account"
                    launcher.parent.mkdir(parents=True)
                    launcher.write_text("#!/bin/sh\n")
                self.assertEqual(codex_account_command(), helpers / "codex-account" / "bin" / "account")
                self.assertEqual(claude_account_command(), helpers / "claude-account" / "bin" / "account")

    def test_the_repository_bundles_both_helpers(self) -> None:
        from codette.account_selection import HELPERS_DIR

        for name in ("codex-account", "claude-account"):
            self.assertTrue((HELPERS_DIR / name / "bin" / "account").is_file(), f"run git submodule update --init ({name})")

    def test_account_command_can_be_overridden_by_environment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            account_home = Path(td).resolve()
            completed = subprocess.CompletedProcess([], 0, stdout=f"{account_home}\n", stderr="")
            with (
                patch.dict(os.environ, {"CODETTE_ACCOUNT_COMMAND": "/custom/account"}),
                patch(
                    "codette.account_selection.subprocess.run",
                    return_value=completed,
                ) as run,
            ):
                resolve_codex_account(
                    account_name="work",
                    best_account=False,
                    codex_binary="codex",
                )

        self.assertEqual(run.call_args.args[0], ["/custom/account", "home", "work"])

    def test_empty_account_name_is_rejected_without_invoking_helper(self) -> None:
        with patch("codette.account_selection.subprocess.run") as run:
            with self.assertRaisesRegex(CodetteError, "cannot be empty"):
                resolve_codex_account(
                    account_name="  ",
                    best_account=False,
                    codex_binary="codex",
                )

        run.assert_not_called()

    def test_helper_failure_is_reported(self) -> None:
        completed = subprocess.CompletedProcess([], 2, stdout="", stderr="account: no usable accounts\n")
        with patch("codette.account_selection.subprocess.run", return_value=completed):
            with self.assertRaisesRegex(CodetteError, "no usable accounts"):
                resolve_codex_account(
                    account_name=None,
                    best_account=True,
                    codex_binary="codex",
                    account_command=Path("/tools/account"),
                )

    def test_helper_must_return_an_existing_absolute_directory(self) -> None:
        for output in ("relative/home\n", "/definitely/missing/codex-home\n", ""):
            with self.subTest(output=output):
                completed = subprocess.CompletedProcess([], 0, stdout=output, stderr="")
                with patch("codette.account_selection.subprocess.run", return_value=completed):
                    with self.assertRaises(CodetteError):
                        resolve_codex_account(
                            account_name="work",
                            best_account=False,
                            codex_binary="codex",
                            account_command=Path("/tools/account"),
                        )


if __name__ == "__main__":
    unittest.main()
