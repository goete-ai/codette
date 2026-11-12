from __future__ import annotations

import io
import json
import subprocess
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_support import make_config

from codette import model_families
from codette.codex_runner import SessionState, _server_session_params, build_codex_command
from codette.common import CodetteError
from codette.model_families import equivalent, family, resolve_codex_model, same_model
from codette.refusal_fallback import _models_after

MODELS = [
    {"slug": "gpt-6.1-sol", "visibility": "list"},
    {"slug": "gpt-6-astra", "visibility": "list"},
    {"slug": "gpt-6.10-astra", "visibility": "list"},
    {"slug": "gpt-6.2-astra", "visibility": "list"},
    {"slug": "gpt-7-astra", "visibility": "hide"},
    {"slug": "gpt-5.6-sol", "visibility": "list"},
    {"slug": "codex-auto-review", "visibility": "hide"},
]


def listing(models=MODELS, code=0):
    return subprocess.CompletedProcess([], code, json.dumps({"models": models}), "boom")


class FamilyTests(unittest.TestCase):
    def test_names_and_versions_map_to_families(self):
        for provider, model, expected in (
            ("codex", "astra", "astra"),
            ("codex", "gpt-6-astra", "astra"),
            ("codex", "gpt-6.1-sol", "sol"),
            ("codex", "gpt-reserve", None),
            ("codex", "codex-auto-review", None),
            ("claude", "fable", "fable"),
            ("claude", "claude-fable-5-2", "fable"),
            ("claude", "claude-opus-4-8", "opus"),
            ("claude", "opus[1m]", "opus"),
            ("claude", "claude-mythos-5-2", None),
        ):
            with self.subTest(model=model):
                self.assertEqual(family(provider, model), expected)

    def test_the_other_provider_gets_the_equivalent_family_latest(self):
        self.assertEqual(equivalent("codex", "gpt-6-astra", "claude"), "fable")
        self.assertEqual(equivalent("codex", "luna", "claude"), "haiku")
        self.assertEqual(equivalent("claude", "claude-sonnet-5-5", "codex"), "terra")
        self.assertIsNone(equivalent("codex", "gpt-reserve", "claude"))

    def test_the_same_provider_keeps_the_exact_request(self):
        self.assertEqual(equivalent("codex", "gpt-6-astra", "codex"), "gpt-6-astra")
        self.assertEqual(equivalent("claude", "claude-fable-5-1", "claude"), "claude-fable-5-1")

    def test_an_alias_matches_its_versions_but_versions_do_not_match_each_other(self):
        self.assertTrue(same_model("claude", "fable", "claude-fable-5-2"))
        self.assertTrue(same_model("claude", "claude-fable-5-2[1m]", "claude-fable-5-2"))
        self.assertFalse(same_model("claude", "claude-fable-5-1", "claude-fable-5-2"))
        self.assertFalse(same_model("claude", "fable", "claude-opus-5-5"))


class CodexResolutionTests(unittest.TestCase):
    def setUp(self):
        model_families._codex_models.clear()
        self.addCleanup(model_families._codex_models.clear)

    def test_a_family_resolves_to_its_newest_listed_model(self):
        with patch("codette.model_families.subprocess.run", return_value=listing()) as run:
            self.assertEqual(resolve_codex_model("codex", "astra"), "gpt-6.10-astra")
            self.assertEqual(resolve_codex_model("codex", "sol"), "gpt-6.1-sol")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["codex", "debug", "models"])

    def test_other_names_are_unchanged_without_listing(self):
        with patch("codette.model_families.subprocess.run") as run:
            for model in ("gpt-6-astra", "custom", None):
                self.assertEqual(resolve_codex_model("codex", model), model)
        run.assert_not_called()

    def test_a_family_with_no_listed_model_or_no_listing_is_an_error(self):
        with patch("codette.model_families.subprocess.run", return_value=listing()):
            with self.assertRaisesRegex(CodetteError, "no luna model"):
                resolve_codex_model("codex", "luna")
        model_families._codex_models.clear()
        with patch("codette.model_families.subprocess.run", return_value=listing(code=1)):
            with self.assertRaisesRegex(CodetteError, "Could not list Codex models"):
                resolve_codex_model("codex", "astra")

    def test_commands_use_the_resolved_model_and_say_so(self):
        cfg = make_config(codex={"model": "astra"})
        state = SessionState()
        with patch("codette.model_families.subprocess.run", return_value=listing()), redirect_stdout(io.StringIO()) as out:
            cmd = build_codex_command(cfg.codex, Path.cwd(), "go", state, Path("/tmp/last"))
            build_codex_command(cfg.codex, Path.cwd(), "go", state, Path("/tmp/last"))
            params, _ = _server_session_params(cfg.codex, Path.cwd())
        self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-6.10-astra")
        self.assertEqual(out.getvalue().count("Codex model: gpt-6.10-astra"), 1)
        self.assertEqual(params.get("model"), "gpt-6.10-astra")


class RefusalLadderTests(unittest.TestCase):
    def test_an_alias_in_the_ladder_matches_the_version_refused(self):
        ladder = ["fable", "opus", "claude-sonnet-5-5"]
        self.assertEqual(_models_after(ladder, "claude-fable-5-2"), ["opus", "claude-sonnet-5-5"])
        self.assertEqual(_models_after(ladder, "claude-opus-5-5"), ["claude-sonnet-5-5"])
        self.assertEqual(_models_after(["claude-fable-5-1", "opus"], "claude-fable-5-2"), ["claude-fable-5-1", "opus"])
