from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette.codex_runner import SessionState
from codette.common import CodetteError, StopAfterTurn, StopController
from codette.config import QueuetieConfig, load_config
from codette.model_availability import UnavailableRequest, selection_note, unavailable_requests
from codette.queuetie import ModelRequest
from codette.task_engine import run_loop

ASTRA_SPEC = '{"model":"gpt-6-astra","model_reasoning_effort":"max"}'
ASTRA = {"provider": "codex", "spec": ASTRA_SPEC}
SOL = {"provider": "codex", "spec": '{"model":"gpt-6.1-sol"}'}
EFFORT_ONLY = {"provider": "codex", "spec": '{"model_reasoning_effort":"low"}'}
FABLE = "claude-fable-5-1"
RESET = 1793811599


class FakeQueuetie:
    """Answers each queuetie query Codette makes, and records them."""

    def __init__(self, requests=(ASTRA,), plan="T2", excluded=1, statuses=None, refuse_filter=False):
        self.requests = requests
        self.plan = plan
        self.excluded = excluded
        self.statuses = statuses or {}
        self.refuse_filter = refuse_filter
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        code = 0
        if command[1] == "plan":
            if self.refuse_filter:
                return subprocess.CompletedProcess(command, 2, "", "unrecognized arguments: --exclude-model")
            forecast = [{"tasks": [self.plan]}] if self.plan else []
            data = {"forecast": forecast, "model_exclusions": {"pending_units": self.excluded}}
            code = 0 if self.plan else 3
        elif "--has-model" in command:
            data = {"items": [{"model_override": request} for request in self.requests]}
        else:
            data = {"model_override": None, "complete": False, "blockers": [], "prerequisite_ready": True}
            data.update(self.statuses.get(command[-1], {}))
        return subprocess.CompletedProcess(command, code, json.dumps({"schema_version": 1, "ok": True, "data": data}), "")


def statuses(*usable_for, reset=RESET, error=None):
    """An account helper where one account can run the models in usable_for."""

    def run(provider, binary, model=None, name=None):
        return [{"name": name or "one", "usable": model in usable_for, "weekly_resets_at": reset, "error": error}]

    return run


def config(**claude):
    cfg = make_config()
    cfg.backend = "claude"
    cfg.claude.best_account = True
    for key, value in claude.items():
        setattr(cfg.claude, key, value)
    cfg.queuetie = QueuetieConfig(enabled=True, binary="/tools/queuetie")
    return cfg


class UnavailableRequestsTests(unittest.TestCase):
    def query(self, cfg, helper, requests=(ASTRA,)):
        with patch("codette.queuetie.subprocess.run", side_effect=FakeQueuetie(requests)) as query, patch(
            "codette.model_availability.account_statuses", side_effect=helper
        ) as accounts:
            return unavailable_requests(cfg, Path.cwd()), query, accounts

    def test_a_request_resolves_to_the_model_it_would_run_on(self):
        unavailable, _, accounts = self.query(config(), statuses("claude-opus-5-5"))
        self.assertEqual(
            unavailable, [UnavailableRequest(ModelRequest("codex", ASTRA_SPEC), FABLE, float(RESET))]
        )
        self.assertEqual(accounts.call_args.args[2], FABLE)

    def test_a_model_with_capacity_is_available(self):
        self.assertEqual(self.query(config(), statuses(FABLE))[0], [])

    def test_each_model_is_checked_once(self):
        other_effort = {"provider": "codex", "spec": '{"model":"gpt-6-astra","model_reasoning_effort":"low"}'}
        unavailable, _, accounts = self.query(config(), statuses(), requests=(ASTRA, other_effort))
        self.assertEqual(len(unavailable), 2)
        self.assertEqual(accounts.call_count, 1)

    def test_only_requests_naming_a_known_model_can_be_unavailable(self):
        unknown = {"provider": "codex", "spec": '{"model":"gpt-unknown"}'}
        opaque = {"provider": "codex", "spec": "not json"}
        self.assertEqual(self.query(config(), statuses(), requests=(EFFORT_ONLY, unknown, opaque))[0], [])

    def test_an_unreadable_account_counts_as_able(self):
        self.assertEqual(self.query(config(), statuses(error="timeout"))[0], [])

    def test_excluded_accounts_do_not_count(self):
        self.assertEqual(self.query(config(exclude_accounts=[]), statuses(FABLE))[0], [])
        unavailable = self.query(config(exclude_accounts=["one"]), statuses(FABLE))[0]
        self.assertEqual(len(unavailable), 1)
        self.assertIsNone(unavailable[0].resets_at)

    def test_a_named_account_is_the_only_one_consulted(self):
        _, _, accounts = self.query(config(best_account=False, account_name="two"), statuses())
        self.assertEqual(accounts.call_args.kwargs["name"], "two")

    def test_without_managed_accounts_nothing_is_consulted(self):
        unavailable, query, accounts = self.query(config(best_account=False), statuses())
        self.assertEqual(unavailable, [])
        query.assert_not_called()
        accounts.assert_not_called()

    def test_best_provider_needs_both_providers_out(self):
        cfg = config()
        cfg.best_provider = True
        cfg.codex.best_account = True

        def codex_able(provider, binary, model=None, name=None):
            return [{"name": "one", "usable": provider == "codex", "error": None}]

        self.assertEqual(self.query(cfg, codex_able)[0], [])
        self.assertEqual(len(self.query(cfg, statuses())[0]), 1)

    def test_the_listing_covers_planned_unfinished_tasks(self):
        _, query, _ = self.query(config(), statuses())
        self.assertEqual(
            query.call_args.args[0],
            ["/tools/queuetie", "status", "--json", "--has-model", "--state", "pending", "--disposition", "planned"],
        )


class SelectionNoteTests(unittest.TestCase):
    ROW = UnavailableRequest(ModelRequest("codex", ASTRA_SPEC), FABLE, float(RESET))

    def test_gives_the_model_its_return_and_pasteable_arguments(self):
        note = selection_note([self.ROW])
        self.assertIn(f"{FABLE}, expected back around 2026-11-04 16:59 UTC", note)
        self.assertIn(f"--exclude-model codex '{ASTRA_SPEC}'", note)

    def test_names_a_model_once_and_explains_a_rejection(self):
        note = selection_note([self.ROW, self.ROW], "T1")
        self.assertEqual(note.count(FABLE), 1)
        self.assertIn("Your previous answer, T1, cannot be used", note)
        self.assertIn("ready work that can run remains", selection_note([self.ROW], "no_task"))


class SelectionTests(unittest.TestCase):
    def run_loop(self, cfg, fake, replies, helper=None):
        replies = iter(replies)
        prompts = []

        class Runner:
            def run(self, codex, work_dir, prompt, state, stop_controller, verbose):
                prompts.append(prompt)
                reply = next(replies, None)
                if reply is None:
                    raise StopAfterTurn("Out of replies")
                return reply

        with tempfile.TemporaryDirectory() as td, patch(
            "codette.queuetie.subprocess.run", side_effect=fake
        ), patch(
            "codette.model_availability.account_statuses", side_effect=helper or statuses("claude-opus-5-5")
        ), redirect_stdout(io.StringIO()) as output, patch("codette.task_engine.err") as warn, patch(
            "codette.task_engine._wait_for_capacity_retry"
        ) as wait:
            (Path(td) / "TODO.md").write_text("# Remaining work\n")
            (Path(td) / "DONE.md").write_text("# Completed work\n")
            rc = run_loop(
                cfg,
                Path(td),
                SessionState(),
                StopController(),
                Runner(),
                max_tasks=0,
                verbose=False,
                commit_scope_guardrail=False,
            )
        return rc, prompts, output.getvalue(), warn, wait

    def test_the_prompt_is_unchanged_when_every_model_can_run(self):
        fake = FakeQueuetie()
        _, prompts, *_ = self.run_loop(config(), fake, ["T2"], helper=statuses(FABLE))
        self.assertEqual(prompts[0], make_config().prompts.derive_task_id)
        self.assertFalse([command for command in fake.commands if command[1] == "plan"])

    def test_the_prompt_carries_the_filter_when_a_model_is_out(self):
        fake = FakeQueuetie()
        _, prompts, output, *_ = self.run_loop(config(), fake, ["T2"])
        self.assertIn(f"--exclude-model codex '{ASTRA_SPEC}'", prompts[0])
        self.assertIn("Processing task: T2", output)
        plan = next(command for command in fake.commands if command[1] == "plan")
        self.assertEqual(plan[2:], ["--json", "--id", "--exclude-model", "codex", ASTRA_SPEC])

    def test_waits_without_asking_when_only_excluded_work_remains(self):
        fake = FakeQueuetie(plan=None)
        calls = []

        def stop_after_two(delay, stop_controller, **kwargs):
            calls.append(delay)
            if len(calls) == 2:
                raise StopAfterTurn("Stop requested by user")

        with patch("codette.task_engine.time.time", return_value=RESET - 600):
            cfg = config()
            with tempfile.TemporaryDirectory() as td, patch(
                "codette.queuetie.subprocess.run", side_effect=fake
            ), patch("codette.model_availability.account_statuses", side_effect=statuses()), patch(
                "codette.task_engine._wait_for_capacity_retry", side_effect=stop_after_two
            ), patch("codette.task_engine.err") as warn, redirect_stdout(io.StringIO()):
                runner = unittest.mock.Mock()
                run_loop(
                    cfg,
                    Path(td),
                    SessionState(),
                    StopController(),
                    runner,
                    max_tasks=0,
                    verbose=False,
                    commit_scope_guardrail=False,
                )
        runner.run.assert_not_called()
        self.assertEqual(calls, [660.0, 660.0])
        self.assertIn(f"All remaining ready work needs {FABLE}", warn.call_args_list[0].args[0])

    def test_a_far_reset_is_still_rechecked_regularly(self):
        fake = FakeQueuetie(plan=None)
        replies = []

        def stop(delay, stop_controller, **kwargs):
            replies.append(delay)
            raise StopAfterTurn("Stop requested by user")

        with patch("codette.task_engine.time.time", return_value=RESET - 86400), tempfile.TemporaryDirectory() as td, patch(
            "codette.queuetie.subprocess.run", side_effect=fake
        ), patch("codette.model_availability.account_statuses", side_effect=statuses()), patch(
            "codette.task_engine._wait_for_capacity_retry", side_effect=stop
        ), patch("codette.task_engine.err"), redirect_stdout(io.StringIO()):
            run_loop(
                config(),
                Path(td),
                SessionState(),
                StopController(),
                unittest.mock.Mock(),
                max_tasks=0,
                verbose=False,
                commit_scope_guardrail=False,
            )
        self.assertEqual(replies, [1800.0])

    def test_nothing_ready_without_exclusions_leaves_selection_alone(self):
        fake = FakeQueuetie(plan=None, excluded=0)
        rc, prompts, *_ = self.run_loop(config(), fake, ["no_task"])
        self.assertEqual(rc, 0)
        self.assertEqual(prompts, [make_config().prompts.derive_task_id])

    def test_a_task_needing_the_model_is_rejected_once_then_starts(self):
        fake = FakeQueuetie(statuses={"T1": {"model_override": ASTRA}})
        _, prompts, output, warn, _ = self.run_loop(config(), fake, ["T1", "T1"])
        self.assertNotIn("Your previous answer", prompts[0])
        self.assertIn("Your previous answer, T1, cannot be used", prompts[1])
        self.assertIn("Processing task: T1", output)
        self.assertIn("will wait for capacity", warn.call_args_list[1].args[0])

    def test_a_better_second_answer_is_used(self):
        fake = FakeQueuetie(statuses={"T1": {"model_override": ASTRA}})
        _, prompts, output, *_ = self.run_loop(config(), fake, ["T1", "T2"])
        self.assertIn("Processing task: T2", output)
        self.assertNotIn("Processing task: T1", output)
        self.assertEqual(len(prompts), 3)
        self.assertEqual(prompts[2], make_config().prompts.initial.format(task_id="T2"))

    def test_an_unfinished_joint_member_counts(self):
        members = {"members": [{"task": "T1", "complete": False, "model_override": ASTRA}]}
        finished = {"members": [{"task": "T1", "complete": True, "model_override": ASTRA}]}
        fake = FakeQueuetie(statuses={"T3": {"unit_model": members}, "T4": {"unit_model": finished}})
        _, prompts, output, *_ = self.run_loop(config(), fake, ["T3", "T4"])
        self.assertIn("Your previous answer, T3", prompts[1])
        self.assertIn("Processing task: T4", output)

    def test_no_task_is_rejected_and_a_second_one_stops_the_run(self):
        fake = FakeQueuetie()
        rc, prompts, *_ = self.run_loop(config(), fake, ["no_task", "no_task"])
        self.assertIn("Your previous answer, no_task", prompts[1])
        self.assertEqual(rc, 1)

    def test_a_reply_that_is_not_an_id_still_stops_the_run(self):
        rc, prompts, *_ = self.run_loop(config(), FakeQueuetie(), ["I could not choose."])
        self.assertEqual((rc, len(prompts)), (1, 1))

    def test_a_queuetie_without_the_filter_leaves_selection_alone(self):
        fake = FakeQueuetie(refuse_filter=True)
        _, prompts, _, warn, _ = self.run_loop(config(), fake, ["T2"])
        self.assertEqual(prompts[0], make_config().prompts.derive_task_id)
        self.assertIn("Could not check model availability", warn.call_args_list[0].args[0])

    def test_an_account_helper_failure_leaves_selection_alone(self):
        def broken(*args, **kwargs):
            raise CodetteError("helper failed")

        _, prompts, _, warn, _ = self.run_loop(config(), FakeQueuetie(), ["T2"], helper=broken)
        self.assertEqual(prompts[0], make_config().prompts.derive_task_id)
        self.assertIn("helper failed", warn.call_args_list[0].args[0])

    def test_the_setting_turns_it_off(self):
        cfg = config()
        cfg.queuetie.exclude_unavailable_models = False
        fake = FakeQueuetie()
        _, prompts, *_ = self.run_loop(cfg, fake, ["T2"])
        self.assertEqual(prompts[0], make_config().prompts.derive_task_id)
        self.assertFalse([command for command in fake.commands if "--has-model" in command])


class ConfigTests(unittest.TestCase):
    def load(self, setting):
        example = (Path(__file__).parents[1] / "codette.toml.example").read_text()
        self.assertIn("exclude_unavailable_models = true", example)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "codette.toml"
            path.write_text(example.replace("exclude_unavailable_models = true", setting))
            return load_config(path)

    def test_defaults_on_and_parses(self):
        self.assertTrue(self.load("").queuetie.exclude_unavailable_models)
        self.assertFalse(self.load("exclude_unavailable_models = false").queuetie.exclude_unavailable_models)

    def test_must_be_a_boolean(self):
        with self.assertRaisesRegex(CodetteError, "exclude_unavailable_models must be a boolean"):
            self.load('exclude_unavailable_models = "yes"')
