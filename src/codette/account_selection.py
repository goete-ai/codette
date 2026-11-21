from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, MutableMapping, Sequence

from .common import CodetteError

_ACCOUNT_COMMAND_ENV = "CODETTE_ACCOUNT_COMMAND"
_CLAUDE_ACCOUNT_COMMAND_ENV = "CODETTE_CLAUDE_ACCOUNT_COMMAND"

# Errors from `account best` meaning no account is usable right now, as opposed to a setup problem.
_CODEX_NO_USABLE_MESSAGES = (
    "No managed Codex account is currently usable.",
    "No managed non-Free Codex account has usable subscription capacity",
)
_CLAUDE_NO_USABLE_MESSAGES = ("No managed Claude Code account is currently usable",)


class NoAvailableAccountError(CodetteError):
    pass


@dataclass(frozen=True)
class AccountResolution:
    codex_home: Path
    diagnostics: tuple[str, ...] = ()
    name: str | None = None


AccountHomeCache = MutableMapping[tuple[str, str], Path]


# The account helpers are submodules of this repository; a checkout (as run.bash uses) has them here.
HELPERS_DIR = Path(__file__).resolve().parents[2] / "helpers"


def _account_command(environment_variable: str, helper: str) -> Path:
    """The helper named by the environment, else the bundled submodule, else ``helper`` on PATH."""
    configured = os.environ.get(environment_variable)
    if configured:
        return Path(configured).expanduser()
    bundled = HELPERS_DIR / helper / "bin" / "account"
    return bundled if bundled.is_file() else Path(helper)


def codex_account_command() -> Path:
    return _account_command(_ACCOUNT_COMMAND_ENV, "codex-account")


def claude_account_command() -> Path:
    return _account_command(_CLAUDE_ACCOUNT_COMMAND_ENV, "claude-account")


def _error_detail(process: subprocess.CompletedProcess[str]) -> str:
    output = process.stderr.strip() or process.stdout.strip()
    if not output:
        return f"exit status {process.returncode}"
    normalized = " ".join(output.split())
    return normalized if len(normalized) <= 2000 else normalized[:1997] + "..."


def _run_account_helper(
    helper: Path,
    helper_args: list[str],
    *,
    binary: str,
    result_description: str,
    label: str = "Codex",
    binary_env: str = "CODEX_BIN",
    no_usable_messages: tuple[str, ...] = _CODEX_NO_USABLE_MESSAGES,
) -> tuple[str, tuple[str, ...]]:
    command = [str(helper), *helper_args]
    environment = os.environ.copy()
    environment[binary_env] = binary

    try:
        process = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            env=environment,
            start_new_session=True,  # A Ctrl-C meant for Codette must not fail this query.
        )
    except OSError as exc:
        raise CodetteError(f"Could not run {label} account helper {helper}: {exc}") from exc

    if process.returncode != 0:
        output = process.stderr + process.stdout
        if helper_args[0] == "best" and any(message in output for message in no_usable_messages):
            raise NoAvailableAccountError(f"{label} account helper failed: {_error_detail(process)}")
        raise CodetteError(f"{label} account helper failed: {_error_detail(process)}")

    stdout_lines = [line.strip() for line in process.stdout.splitlines() if line.strip()]
    if not stdout_lines:
        raise CodetteError(f"{label} account helper returned no {result_description}")

    # The launcher can print one-time virtualenv bootstrap output before the
    # account implementation prints its single-line result.
    diagnostics = tuple(stdout_lines[:-1]) + tuple(line.strip() for line in process.stderr.splitlines() if line.strip())
    return stdout_lines[-1], diagnostics


def _resolve_account_home(
    helper: Path,
    account_name: str,
    *,
    codex_binary: str,
    home_cache: AccountHomeCache | None,
) -> tuple[Path, tuple[str, ...]]:
    cache_key = (str(helper), account_name)
    if home_cache is not None and cache_key in home_cache:
        return home_cache[cache_key], ()

    home_output, diagnostics = _run_account_helper(
        helper,
        ["home", account_name],
        binary=codex_binary,
        result_description="CODEX_HOME",
    )
    candidate = Path(home_output).expanduser()
    if not candidate.is_absolute():
        raise CodetteError(f"Codex account helper returned a non-absolute CODEX_HOME: {candidate}")
    if not candidate.is_dir():
        raise CodetteError(f"Codex account helper returned a missing CODEX_HOME: {candidate}")

    resolved = candidate.resolve()
    if home_cache is not None:
        home_cache[cache_key] = resolved
    return resolved, diagnostics


def resolve_codex_account(
    *,
    account_name: str | None,
    best_account: bool,
    codex_binary: str,
    account_command: Path | None = None,
    home_cache: AccountHomeCache | None = None,
    no_credits: bool = False,
    exclude: Sequence[str] = (),
) -> AccountResolution | None:
    if account_name is not None and best_account:
        raise CodetteError("--account-name and --best-account cannot be used together")
    if account_name is None and not best_account:
        return None

    normalized_name = account_name.strip() if account_name is not None else None
    if normalized_name == "":
        raise CodetteError("--account-name cannot be empty")

    helper = account_command or codex_account_command()
    diagnostics: tuple[str, ...] = ()
    selected_name = normalized_name
    if best_account:
        selected_name, diagnostics = _run_account_helper(
            helper,
            ["best", *(["--no-credits"] if no_credits else []), *(arg for name in exclude for arg in ("--exclude", name))],
            binary=codex_binary,
            result_description="account name",
        )

    assert selected_name is not None
    codex_home, home_diagnostics = _resolve_account_home(
        helper,
        selected_name,
        codex_binary=codex_binary,
        home_cache=home_cache,
    )
    return AccountResolution(
        codex_home=codex_home,
        diagnostics=diagnostics + home_diagnostics,
        name=selected_name,
    )


def best_claude_account(
    claude_binary: str, account_command: Path | None = None, model: str | None = None, exclude: Sequence[str] = ()
) -> tuple[str, tuple[str, ...]]:
    """Name of the managed Claude Code account with the most usable capacity, plus helper diagnostics.

    With a model, accounts whose weekly window for that model is exhausted are skipped.
    """
    return _run_account_helper(
        account_command or claude_account_command(),
        ["best", *(["--model", model] if model else []), *(arg for name in exclude for arg in ("--exclude", name))],
        binary=claude_binary,
        result_description="account name",
        label="Claude",
        binary_env="CLAUDE_BIN",
        no_usable_messages=_CLAUDE_NO_USABLE_MESSAGES,
    )


def account_statuses(
    provider: str, binary: str, model: str | None = None, name: str | None = None
) -> list[dict[str, Any]]:
    """Per-account records from `account status --json` for "codex" or "claude", or for one named account."""
    if provider == "claude":
        helper, binary_env, label = claude_account_command(), "CLAUDE_BIN", "Claude"
        helper_args = ["status", "--json", *(["--model", model] if model else [])]
    else:
        helper, binary_env, label = codex_account_command(), "CODEX_BIN", "Codex"
        helper_args = ["status", "--json"]
    if name is not None:
        helper_args.append(name)
    environment = os.environ.copy()
    environment[binary_env] = binary
    try:
        process = subprocess.run(
            [str(helper), *helper_args],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
            start_new_session=True,  # A Ctrl-C meant for Codette must not fail this query.
        )
    except OSError as exc:
        raise CodetteError(f"Could not run {label} account helper {helper}: {exc}") from exc
    if process.returncode != 0:
        raise CodetteError(f"{label} account helper status failed: {_error_detail(process)}")
    # The launcher can print one-time bootstrap output before the JSON document.
    start = process.stdout.find("\n{") + 1 if not process.stdout.startswith("{") else 0
    try:
        accounts = json.loads(process.stdout[start:])["accounts"]
    except (ValueError, KeyError, TypeError):
        accounts = None
    if not isinstance(accounts, list) or not all(isinstance(account, dict) for account in accounts):
        raise CodetteError(f"{label} account helper status --json returned an unexpected document")
    return accounts
