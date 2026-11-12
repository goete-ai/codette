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

from codette.checkpoint import CheckpointStore
from codette.codex_runner import SessionState, build_codex_command
from codette.common import CodetteError, StopAfterTurn, StopController
from codette.config import QueuetieConfig, load_config
from codette.queuetie import task_config, workable_blocker
from codette.task_engine import LoopState, load_loop_state, run_loop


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

    def test_runs_in_the_work_dir_through_a_launcher_that_refuses_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp).resolve()
            launcher = work_dir / "tools" / "queuetie"
            launcher.parent.mkdir()
            launcher.write_text(
                "#!/bin/sh\n"
                'for arg in "$@"; do [ "$arg" = --root ] && { echo "omit --root" >&2; exit 2; }; done\n'
                f'[ "$PWD" = "{work_dir}" ] || {{ echo "wrong directory: $PWD" >&2; exit 3; }}\n'
                """echo '{"schema_version": 1, "ok": true, "data": {"model_override": null}}'\n"""
            )
            launcher.chmod(0o755)
            cfg = self.config()
            cfg.queuetie.binary = "./tools/queuetie"
            self.assertIs(task_config(cfg, work_dir, "T1"), cfg)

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
            ["/tools/queuetie", "status", "--json", "--", "T1"],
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
             ("opus", "max")),
            ("claude", {"provider": "codex", "spec": '{"model":"gpt-6-astra","model_reasoning_effort":"minimal"}'},
             ("fable", "low")),
            ("claude", {"provider": "codex", "spec": '{"model_reasoning_effort":"high"}'}, ("default-claude", "high")),
            ("codex", {"provider": "claude", "spec": '{"model":"claude-opus-5-5","effort":"xhigh"}'},
             ("sol", "xhigh")),
            ("codex", {"provider": "claude", "spec": '{"model":"claude-fable-5-1"}'}, ("astra", "low")),
            ("claude", {"provider": "codex", "spec": '{"model":"astra"}'}, ("fable", "medium")),
            ("codex", {"provider": "claude", "spec": '{"model":"fable"}'}, ("astra", "low")),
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
                cfg.queuetie.switch_to_blockers = False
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


def fake_queuetie(statuses):
    """A queuetie whose status of a task reports the fields in statuses[task] over a ready, unblocked task."""

    def run(command, **kwargs):
        data = {"model_override": None, "complete": False, "blockers": [], "prerequisite_ready": True, "deferred": False}
        data.update(statuses.get(command[-1], {}))
        if data["blockers"]:
            data["prerequisite_ready"] = False
        data["blockers"] = [{"task": task, "kinds": ["requires"]} for task in data["blockers"]]
        return subprocess.CompletedProcess(command, 0, json.dumps({"schema_version": 1, "ok": True, "data": data}), "")

    return run


class BlockerSwitchTests(unittest.TestCase):
    def config(self, **prompts):
        cfg = make_config(
            prompts={"switch_task": "switch {task_id} {blocker_id}", "keep_going": "keep_going {task_id}"} | prompts
        )
        cfg.queuetie = QueuetieConfig(enabled=True, binary="/tools/queuetie")
        return cfg

    def run_loop(self, cfg, statuses, replies, loop=None, store=None, on_prompt=None, filed=None):
        """Run with queuetie reporting statuses; filed is what the agent files during its first initial turn."""
        replies = iter(replies)
        prompts = []

        class Runner:
            def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
                prompts.append(prompt)
                if filed and prompt == "initial T1":
                    statuses.update(filed)
                if on_prompt is not None:
                    on_prompt(prompt)
                reply = next(replies, None)
                if reply is None:
                    raise StopAfterTurn("Out of replies")
                return reply

        with tempfile.TemporaryDirectory() as td, patch(
            "codette.queuetie.subprocess.run", side_effect=fake_queuetie(statuses)
        ) as query, redirect_stdout(io.StringIO()) as output, patch("codette.task_engine.err") as warn:
            rc = run_loop(
                cfg,
                Path(td),
                SessionState(),
                StopController(),
                Runner(),
                max_tasks=0,
                verbose=False,
                loop_state=loop,
                checkpoint_store=store,
                commit_scope_guardrail=False,
            )
        return rc, prompts, query, output.getvalue(), warn

    def test_blocked_task_switches_to_blocker_and_returns(self):
        statuses = {}

        def unblock(prompt):
            if prompt == "commit T2":
                statuses["T1"] = {}
                statuses["T2"] = {"complete": True}

        rc, prompts, _, output, _ = self.run_loop(
            self.config(),
            statuses,
            ["T1", "started", "n", "wip", "started", "y", "moved", "committed", "worked", "y", "moved", "committed", "no_task"],
            on_prompt=unblock,
            filed={"T1": {"blockers": ["T2"]}},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            prompts,
            [
                "derive",
                "initial T1",
                "is_done T1",
                "switch T1 T2",
                "initial T2",
                "is_done T2",
                "move_to_done T2",
                "commit T2",
                "keep_going T1",
                "is_done T1",
                "move_to_done T1",
                "commit T1",
                "derive",
            ],
        )
        self.assertIn("Task T1 is blocked by T2; working on T2 first.", output)
        self.assertIn("Returning to task: T1", output)

    def test_unexpected_answer_switches_to_a_ready_blocker(self):
        statuses = {}
        rc, prompts, _, _, _ = self.run_loop(
            self.config(),
            statuses,
            ["T1", "started", "blocked", "wip", "started", "y", "moved", "committed", "no_task"],
            on_prompt=lambda prompt: prompt == "commit T2" and statuses.update(T1={"complete": True}),
            filed={"T1": {"blockers": ["T2"]}},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts[2:5], ["is_done T1", "switch T1 T2", "initial T2"])

    def test_unexpected_answer_without_a_ready_blocker_still_fails(self):
        for statuses in ({}, {"T1": {"blockers": ["T2"]}, "T2": {"deferred": True}}):
            with self.subTest(statuses=statuses):
                rc, prompts, _, _, _ = self.run_loop(self.config(), statuses, ["T1", "started", "blocked"])
                self.assertEqual(rc, 1)
                self.assertEqual(prompts[-1], "is_done T1")

    def test_selected_task_with_a_ready_blocker_starts_the_blocker(self):
        statuses = {"G1": {"blockers": ["T2"]}}
        rc, prompts, _, output, _ = self.run_loop(
            self.config(),
            statuses,
            ["G1", "started", "y", "moved", "committed", "no_task"],
            on_prompt=lambda prompt: prompt == "commit T2" and statuses.update(G1={"complete": True}),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts, ["derive", "initial T2", "is_done T2", "move_to_done T2", "commit T2", "derive"])
        self.assertIn("Task G1 is blocked by T2; working on T2 first.", output)

    def test_unblocked_task_keeps_going(self):
        rc, prompts, _, _, _ = self.run_loop(
            self.config(), {}, ["T1", "started", "n", "worked", "y", "moved", "committed", "no_task"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts[2:5], ["is_done T1", "keep_going T1", "is_done T1"])

    def test_blocked_task_without_ready_blocker_keeps_going(self):
        statuses = {"T1": {"blockers": ["T2"]}, "T2": {"deferred": True}}
        rc, prompts, _, _, warn = self.run_loop(
            self.config(), statuses, ["T1", "started", "n", "worked", "y", "moved", "committed", "no_task"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts[3], "keep_going T1")
        self.assertIn("none of them can be worked on now", warn.call_args_list[0].args[0])

    def test_query_failure_keeps_going(self):
        calls = []

        def failing(command, **kwargs):
            calls.append(command)
            if len(calls) <= 2:  # the selection's blocker check and model override succeed
                return fake_queuetie({})(command)
            return subprocess.CompletedProcess(command, 2, "", "boom")

        cfg = self.config()
        replies = iter(["T1", "started", "n", "worked", "y", "moved", "committed", "no_task"])
        prompts = []

        class Runner:
            def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
                prompts.append(prompt)
                return next(replies)

        with tempfile.TemporaryDirectory() as td, patch(
            "codette.queuetie.subprocess.run", side_effect=failing
        ), redirect_stdout(io.StringIO()), patch("codette.task_engine.err") as warn:
            rc = run_loop(
                cfg, Path(td), SessionState(), StopController(), Runner(),
                max_tasks=1, verbose=False, commit_scope_guardrail=False,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts[3], "keep_going T1")
        self.assertIn("Could not check queuetie blockers of task T1", warn.call_args_list[0].args[0])

    def test_switching_can_be_disabled(self):
        cfg = self.config()
        cfg.queuetie.switch_to_blockers = False
        rc, prompts, query, _, _ = self.run_loop(
            cfg, {"T1": {"blockers": ["T2"]}}, ["T1", "started", "n", "worked", "y", "moved", "committed", "no_task"]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts[3], "keep_going T1")
        self.assertEqual(query.call_count, 1)

    def test_empty_switch_prompt_skips_the_turn(self):
        rc, prompts, _, _, _ = self.run_loop(
            self.config(switch_task=""),
            statuses := {},
            ["T1", "started", "n", "started", "y", "moved", "committed", "no_task"],
            on_prompt=lambda prompt: prompt == "commit T2" and statuses.update(T1={"complete": True}),
            filed={"T1": {"blockers": ["T2"]}},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts[2:4], ["is_done T1", "initial T2"])

    def test_dependency_cycle_fails_the_task(self):
        rc, prompts, _, _, _ = self.run_loop(
            self.config(),
            {"T1": {"blockers": ["T2"]}},
            ["started", "n"],
            loop=LoopState(phase="initial", current_task_id="T1", suspended_task_ids=["T2"]),
        )
        self.assertEqual(rc, 1)
        self.assertEqual(prompts, ["initial T1", "is_done T1"])

    def test_still_blocked_waiting_task_leaves_selection_to_the_agent_and_is_kept(self):
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td) / "checkpoint.json")
            statuses = {"T1": {"blockers": ["T2"]}, "T2": {"deferred": True}}
            rc, prompts, _, _, _ = self.run_loop(
                self.config(),
                statuses,
                ["no_task"],
                loop=LoopState(completed_tasks=1, suspended_task_ids=["T1"]),
                store=store,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(prompts, ["derive"])
            persisted = store.load()
            assert persisted is not None
            self.assertEqual(persisted.suspended_task_ids, ["T1"])

    def test_waiting_task_moves_on_to_its_next_ready_blocker(self):
        statuses = {"T1": {"blockers": ["T3"]}}
        rc, prompts, _, _, _ = self.run_loop(
            self.config(),
            statuses,
            ["started", "y", "moved", "committed", "no_task"],
            loop=LoopState(completed_tasks=1, suspended_task_ids=["T1"]),
            on_prompt=lambda prompt: prompt == "commit T3" and statuses.update(T3={"complete": True}, T1={"complete": True}),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(prompts[0], "initial T3")

    def test_completed_waiting_task_is_dropped(self):
        rc, prompts, _, _, _ = self.run_loop(
            self.config(),
            {"T1": {"complete": True}},
            ["no_task"],
            loop=LoopState(completed_tasks=1, suspended_task_ids=["T1"]),
        )
        self.assertEqual((rc, prompts), (0, ["derive"]))

    def test_switch_survives_a_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            store = CheckpointStore(Path(td) / "checkpoint.json")
            rc, prompts, _, _, _ = self.run_loop(
                self.config(),
                {},
                ["T1", "started", "n"],
                store=store,
                filed={"T1": {"blockers": ["T2"]}},
            )
            self.assertEqual(rc, 130)  # stopped at the switch turn
            persisted = store.load()
            assert persisted is not None
            loop = load_loop_state(persisted)
            self.assertEqual((loop.phase, loop.current_task_id, loop.switch_task_id), ("switch_task", "T1", "T2"))
            waiting = []
            statuses = {"T1": {"blockers": ["T2"]}}

            def observe(prompt):
                if prompt == "initial T2":
                    persisted = store.load()
                    assert persisted is not None
                    waiting.append(persisted.suspended_task_ids)
                if prompt == "commit T2":
                    statuses.update(T1={"complete": True})

            rc, prompts, _, _, _ = self.run_loop(
                self.config(),
                statuses,
                ["wip", "started", "y", "moved", "committed", "no_task"],
                loop=loop,
                store=store,
                on_prompt=observe,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(prompts[:2], ["switch T1 T2", "initial T2"])
            self.assertEqual(waiting, [["T1"]])

    def test_workable_blocker_searches_nested_blockers(self):
        cfg = self.config()
        statuses = {
            "B1": {"complete": True},
            "B2": {"blockers": ["B4"]},
            "B4": {"deferred": True},
            "B3": {"blockers": ["B5"]},
        }
        with patch("codette.queuetie.subprocess.run", side_effect=fake_queuetie(statuses)):
            self.assertEqual(workable_blocker(cfg, Path.cwd(), ["B1", "B2", "B3"]), "B5")
            self.assertIsNone(workable_blocker(cfg, Path.cwd(), ["B1", "B4"]))

    def test_switch_config(self):
        example = Path(__file__).resolve().parents[1] / "codette.toml.example"
        self.assertTrue(load_config(example).queuetie.switch_to_blockers)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "config.toml"
            path.write_text(example.read_text().replace("switch_to_blockers = true", "switch_to_blockers = false"))
            self.assertFalse(load_config(path).queuetie.switch_to_blockers)
            path.write_text(example.read_text().replace("switch_to_blockers = true", 'switch_to_blockers = "no"'))
            with self.assertRaises(CodetteError):
                load_config(path)
