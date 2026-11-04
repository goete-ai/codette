from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from .common import CodetteError


@dataclass(frozen=True)
class CommitScopeAudit:
    in_git_repo: bool
    repo_root: Path | None
    staged_paths: list[str]
    out_of_scope_paths: list[str]


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=False,
        start_new_session=True,  # A Ctrl-C meant for Codette must not fail this check.
    )


def _path_within(base: Path, candidate: Path) -> bool:
    base_resolved = base.resolve()
    candidate_resolved = candidate.resolve()
    return candidate_resolved == base_resolved or base_resolved in candidate_resolved.parents


def audit_commit_scope(work_dir: Path) -> CommitScopeAudit:
    repo_cmd = _run_git(["rev-parse", "--show-toplevel"], work_dir)
    if repo_cmd.returncode != 0:
        return CommitScopeAudit(in_git_repo=False, repo_root=None, staged_paths=[], out_of_scope_paths=[])

    repo_root = Path(repo_cmd.stdout.strip()).resolve()

    staged_cmd = _run_git(["diff", "--cached", "--name-only", "-z"], work_dir)
    if staged_cmd.returncode != 0:
        err = staged_cmd.stderr.strip() or staged_cmd.stdout.strip() or "unknown git error"
        raise CodetteError(f"Could not inspect staged files: {err}")

    staged_paths = [item for item in staged_cmd.stdout.split("\0") if item]
    out_of_scope: list[str] = []
    for rel_path in staged_paths:
        candidate = (repo_root / rel_path).resolve()
        if not _path_within(work_dir, candidate):
            out_of_scope.append(rel_path)

    return CommitScopeAudit(
        in_git_repo=True,
        repo_root=repo_root,
        staged_paths=staged_paths,
        out_of_scope_paths=out_of_scope,
    )


def enforce_commit_scope(work_dir: Path) -> CommitScopeAudit:
    audit = audit_commit_scope(work_dir)
    if not audit.in_git_repo:
        return audit
    if audit.out_of_scope_paths:
        listed = ", ".join(sorted(audit.out_of_scope_paths))
        raise CodetteError(
            "Commit scope guardrail failed: staged files outside --work-dir were detected: "
            f"{listed}"
        )
    return audit
