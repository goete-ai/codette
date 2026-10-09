# Codette Getting Started Guide

This guide gets a first Codette run working in one pass, including a safe dry-run, a real run, and verification steps.

## Prerequisites

- Python 3.11+ available as `python3`.
- Git available on `PATH`.
- Codex CLI available (or a mock responses file for offline/test runs).
- Optional for account selection: `codex-account`, or set `CODETTE_ACCOUNT_COMMAND`.
- Optional for Claude account selection: `claude-account`, or set `CODETTE_CLAUDE_ACCOUNT_COMMAND`.
- `--best-provider` needs both account helpers, with `status --json` support.
- A working directory that contains a `TODO.md` task list.
- Optional for integration testing: `tmux`.

## 10-Minute Quickstart

1. Create local config and make the launcher executable.

```bash
cp codette.toml.example codette.toml
chmod +x run.bash
```

2. Prepare a working directory with tracker files.

```bash
mkdir -p /tmp/codette-work
cat >/tmp/codette-work/TODO.md <<'EOF'
# TODO
- [ ] TASK-1: Replace this with your real task.
EOF
cat >/tmp/codette-work/DONE.md <<'EOF'
# Done
EOF
```

3. Run a preflight audit first (no Codex calls, no file mutations).

```bash
./run.bash --config codette.toml --work-dir /tmp/codette-work --dry-run
```

4. Run one real task turn.

```bash
./run.bash --config codette.toml --work-dir /tmp/codette-work --max-tasks 1
```

5. Review outputs and state files in the work directory.

- `.codette_checkpoint.json` for resumable run state.
- `.codette_events.jsonl` for structured turn/event telemetry.
- `.codette_ui.log` for user-facing transcript output. By default it keeps codette status lines and final assistant messages, not inline diffs or tool chatter.

## Minimal Configuration Checklist

Open `codette.toml` and confirm:

- `codex.binary` points to your Codex CLI executable.
- `prompts.*` match your preferred workflow conventions.
- `behavior.yes_values`, `behavior.no_values`, and `behavior.none_values` align with your prompt outputs.
- Optional: `codex.mock_responses_file` is set when validating flows without live Codex calls.

## Recommended Validation Commands

Use these after setup changes:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
./.venv/bin/python -m codette.quality_gates
docker run --rm -v "$PWD":/work -w /work python:3.11 bash -lc "pip install -e .[dev] >/tmp/pip.log && python -m codette.quality_gates"
```

## Troubleshooting

### `no_task` while TODO still has tasks

- Confirm `TODO.md` task ID format is explicit and consistent (for example `CODETTE-123` or `TASK-1`).
- Use `--tracker-backup` to enable local parser reconciliation safeguards.

### Commit blocked by scope guardrail

- Codette only permits staged files under `--work-dir` for task commits.
- Unstage out-of-scope paths or adjust `--work-dir` to the intended task root.

## Next Documents

- Full option and configuration reference: `README.md`
