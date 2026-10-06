from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.codex_runner import SessionState, build_codex_command
from codette.common import CodetteError, StopController
from codette.config import QueuetieConfig, load_config
from codette.queuetie import task_config
from codette.task_engine import LoopState, run_loop


def reply(override):
    return subprocess.CompletedProcess(
        [],
        0,
        json.dumps(
            {
                "schema_version": 1,
                "ok": True,
                "data": {"model_override": override},
            }
        ),
        "",
    )


class QueuetieTests(unittest.TestCase):
    def config(self):
        cfg = make_config(codex={"model": "default-model", "model_reasoning_effort": "low"})
        cfg.queuetie = QueuetieConfig(enabled=True, binary="/tools/queuetie")
        return cfg

    def test_disabled_never_queries(self):
        cfg = make_config()
        with patch("codette.queuetie.subprocess.run") as query:
            self.assertIs(task_config(cfg, Path.cwd(), "T1"), cfg)
        query.assert_not_called()

    def test_override_and_default_fallback(self):
        cfg = self.config()
        with patch(
            "codette.queuetie.subprocess.run",
            side_effect=[
                reply({"provider": "codex", "spec": '{"model":"gpt-6-astra","model_reasoning_effort":"max"}'}),
                reply(None),
            ],
        ) as query:
            selected = task_config(cfg, Path.cwd(), "T1")
            self.assertIs(task_config(cfg, Path.cwd(), "T2"), cfg)
        self.assertEqual(
            query.call_args_list[0].args[0],
            ["/tools/queuetie", "status", "--root", str(Path.cwd()), "--json", "--", "T1"],
        )
        cmd = build_codex_command(selected.codex, Path.cwd(), "prompt", SessionState(), Path("out"))
        self.assertIn("gpt-6-astra", cmd)
        self.assertIn('model_reasoning_effort="max"', cmd)
        self.assertEqual(cfg.codex.model, "default-model")
        self.assertEqual(cfg.codex.model_reasoning_effort, "low")

    def test_partial_overrides_keep_unspecified_defaults(self):
        for settings, expected in (
            ({"model": "task-model"}, ("task-model", "low")),
            ({"model_reasoning_effort": "max"}, ("default-model", "max")),
        ):
            with (
                self.subTest(settings=settings),
                patch(
                    "codette.queuetie.subprocess.run",
                    return_value=reply({"provider": "codex", "spec": json.dumps(settings)}),
                ),
            ):
                selected = task_config(self.config(), Path.cwd(), "06.121")
                self.assertEqual((selected.codex.model, selected.codex.model_reasoning_effort), expected)

    def test_cross_provider_overrides_are_translated(self):
        for backend, override, expected in (
            ("claude", {"provider": "codex", "spec": '{"model":"gpt-6.1-sol","model_reasoning_effort":"max"}'},
             ("claude-opus-5-5", "max")),
            ("claude", {"provider": "codex", "spec": '{"model":"gpt-6-astra","model_reasoning_effort":"minimal"}'},
             ("claude-fable-5-1", "low")),
            ("claude", {"provider": "codex", "spec": '{"model_reasoning_effort":"high"}'}, ("default-claude", "high")),
            ("codex", {"provider": "claude", "spec": '{"model":"claude-opus-5-5","effort":"xhigh"}'},
             ("gpt-6.1-sol", "xhigh")),
            ("codex", {"provider": "claude", "spec": '{"model":"claude-fable-5-1"}'}, ("gpt-6-astra", "low")),
        ):
            cfg = self.config()
            cfg.backend = backend
            cfg.claude.model, cfg.claude.effort = "default-claude", "medium"
            with self.subTest(backend=backend, override=override), patch(
                "codette.queuetie.subprocess.run", return_value=reply(override)
            ):
                selected = task_config(cfg, Path.cwd(), "T1")
                if backend == "claude":
                    actual = (selected.claude.model, selected.claude.effort)
                    self.assertEqual(selected.codex, cfg.codex)
                else:
                    actual = (selected.codex.model, selected.codex.model_reasoning_effort)
                    self.assertEqual(selected.claude, cfg.claude)
                self.assertEqual(actual, expected)

    def test_cross_provider_unknown_model_fails(self):
        cfg = self.config()
        cfg.backend = "claude"
        override = {"provider": "codex", "spec": '{"model":"gpt-unknown"}'}
        with patch("codette.queuetie.subprocess.run", return_value=reply(override)):
            with self.assertRaisesRegex(CodetteError, "no claude equivalent"):
                task_config(cfg, Path.cwd(), "T1")

    def test_invalid_explicit_overrides_fail(self):
        for override in (
            {"provider": "claude", "spec": "model"},
            {"provider": "gemini", "spec": '{"model":"x"}'},
            {"provider": "claude", "spec": '{"model_reasoning_effort":"max"}'},
            {"provider": "codex", "spec": "model;unknown=x"},
            {"provider": "codex", "spec": ""},
            {"provider": "codex", "spec": '{"model_reasoning_efort":"max"}'},
            {"provider": "codex", "spec": '{"model":null}'},
            {"provider": "codex", "spec": '{"model_reasoning_effort":42}'},
            {"provider": "codex", "spec": "[]"},
        ):
            with (
                self.subTest(override=override),
                patch("codette.queuetie.subprocess.run", return_value=reply(override)),
            ):
                with self.assertRaises(CodetteError):
                    task_config(self.config(), Path.cwd(), "T1")

    def test_query_errors_do_not_silently_fall_back(self):
        for response in (
            subprocess.CompletedProcess([], 2, "", "unknown task"),
            subprocess.CompletedProcess([], 0, "not json", ""),
            subprocess.CompletedProcess([], 0, '{"ok":true,"schema_version":1,"data":{}}', ""),
        ):
            with self.subTest(response=response), patch("codette.queuetie.subprocess.run", return_value=response):
                with self.assertRaises(CodetteError):
                    task_config(self.config(), Path.cwd(), "T1")

    def test_task_scope_and_checkpoint_resume(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed), tempfile.TemporaryDirectory() as td:
                cfg = self.config()
                responses = iter(
                    (["T1"] if not resumed else [])
                    + ["started", "y", "moved", "committed", "T2", "started", "y", "moved", "committed"]
                )
                seen = []

                class Runner:
                    def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
                        seen.append((prompt, codex.model, codex.model_reasoning_effort))
                        return next(responses)

                loop = LoopState(phase="initial", current_task_id="T1") if resumed else None
                with (
                    patch(
                        "codette.queuetie.subprocess.run",
                        side_effect=[
                            reply(
                                {"provider": "codex", "spec": '{"model":"task-model","model_reasoning_effort":"high"}'}
                            ),
                            reply(None),
                        ],
                    ) as query,
                    redirect_stdout(io.StringIO()),
                ):
                    rc = run_loop(
                        cfg,
                        Path(td),
                        SessionState(),
                        StopController(),
                        Runner(),
                        max_tasks=2,
                        verbose=False,
                        loop_state=loop,
                        commit_scope_guardrail=False,
                    )
                self.assertEqual(rc, 0)
                self.assertEqual(query.call_count, 2)
                for prompt, model, effort in seen:
                    expected = ("task-model", "high") if "T1" in prompt else ("default-model", "low")
                    self.assertEqual((model, effort), expected)

    def test_config_default_and_opt_in(self):
        example = Path(__file__).resolve().parents[1] / "codette.toml.example"
        self.assertFalse(load_config(example).queuetie.enabled)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text(example.read_text().replace("[queuetie]\nenabled = false", "[queuetie]\nenabled = true"))
            self.assertTrue(load_config(path).queuetie.enabled)
