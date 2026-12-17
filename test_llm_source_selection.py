"""
Regression tests for LLM source/model selection plumbing.

Covers the failure modes where an effort or model selection was accepted by the
config layer but silently dropped or mis-routed before reaching a provider.
"""

from __future__ import annotations

import os
import sys
import unittest

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
MODULES_DIR = os.path.join(CODE_DIR, "modules")

if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)
if MODULES_DIR not in sys.path:
    sys.path.insert(0, MODULES_DIR)

import cursor_model_selection as cms
import llm_fallback


FAKE_CATALOG = {
    "composer-2.5": {
        "id": "composer-2.5",
        "parameters": [
            {"id": "thinking", "values": [{"value": "low"}, {"value": "high"}]},
        ],
    },
    "grok-4.6": {
        "id": "grok-4.6",
        "parameters": [
            {
                "id": "reasoning_effort",
                "values": [{"value": "low"}, {"value": "medium"}, {"value": "high"}],
            }
        ],
    },
}


class CursorEffortTests(unittest.TestCase):
    def setUp(self):
        cms._CURSOR_CATALOG_CACHE = FAKE_CATALOG

    def tearDown(self):
        cms.reset_cursor_model_catalog()

    def test_effort_maps_to_model_specific_param_id(self):
        self.assertEqual(
            cms.resolve_cursor_effort_params("composer-2.5", "high"),
            [{"id": "thinking", "value": "high"}],
        )
        self.assertEqual(
            cms.resolve_cursor_effort_params("grok-4.6", "medium"),
            [{"id": "reasoning_effort", "value": "medium"}],
        )

    def test_effort_not_invented_for_unknown_model_or_level(self):
        self.assertEqual(cms.resolve_cursor_effort_params("not-in-catalog", "high"), [])
        # composer-2.5 declares no "medium"; must not fabricate one.
        self.assertEqual(cms.resolve_cursor_effort_params("composer-2.5", "medium"), [])

    def test_runtime_params_include_effort_and_force_fast_off(self):
        params = cms.apply_cursor_runtime_params("composer-2.5", None, "high")
        self.assertEqual(
            params,
            [{"id": "thinking", "value": "high"}, {"id": "fast", "value": "false"}],
        )

    def test_explicit_param_beats_effort_argument(self):
        params = cms.apply_cursor_runtime_params(
            "composer-2.5", [{"id": "thinking", "value": "low"}], "high"
        )
        self.assertEqual(
            params,
            [{"id": "thinking", "value": "low"}, {"id": "fast", "value": "false"}],
        )

    def test_fast_true_is_still_stripped(self):
        params = cms.apply_cursor_runtime_params(
            "composer-2.5", [{"id": "fast", "value": "true"}], None
        )
        self.assertEqual(params, [{"id": "fast", "value": "false"}])


class CursorParamErrorTests(unittest.TestCase):
    def test_transient_message_containing_fast_is_not_a_param_error(self):
        from call_llm_cursor import _is_cursor_param_error

        # Previously matched the bare "fast" needle and burned every attempt.
        self.assertFalse(
            _is_cursor_param_error(
                RuntimeError("model unavailable due to high demand, try again fast")
            )
        )
        self.assertFalse(_is_cursor_param_error(RuntimeError("429 rate limit exceeded")))

    def test_real_param_rejection_is_detected(self):
        from call_llm_cursor import _is_cursor_param_error

        self.assertTrue(
            _is_cursor_param_error(
                RuntimeError("AI Model Not Found Invalid parameters for registry model")
            )
        )


class FallbackChainTests(unittest.TestCase):
    def tearDown(self):
        cms.reset_cursor_model_catalog()

    def test_chain_skips_models_absent_from_live_catalog(self):
        cms._CURSOR_CATALOG_CACHE = {"composer-2.5": {}, "grok-4.6": {}}
        chain = llm_fallback.build_fallback_chain("cursor", "composer-2.5")
        models = [item["model"] for item in chain]
        self.assertIn("grok-4.6", models)
        self.assertNotIn("grok-4.5", models)
        self.assertEqual(chain[-1]["source"], "opencode")

    def test_unknown_primary_still_tried_first(self):
        cms._CURSOR_CATALOG_CACHE = {"composer-2.5": {}}
        chain = llm_fallback.build_fallback_chain("cursor", "brand-new-model")
        self.assertEqual(chain[0]["model"], "brand-new-model")

    def test_offline_catalog_keeps_static_candidates(self):
        cms._CURSOR_CATALOG_CACHE = {}
        chain = llm_fallback.build_fallback_chain("cursor", "composer-2.5")
        models = [item["model"] for item in chain]
        self.assertIn("grok-4.6", models)
        self.assertIn("grok-4.5", models)


class ParseFallbackSourceTests(unittest.TestCase):
    def test_parse_fallback_keeps_its_configured_source(self):
        import structured_llm_retry as slr

        calls = []

        def tracking(**kwargs):
            calls.append((kwargs.get("source"), kwargs.get("cursor_params")))
            return "still invalid"

        original = slr._fallback_overrides
        slr._fallback_overrides = lambda kind: {
            "source": "cursor",
            "model": "composer-2.5",
            "cursor_params": [{"id": "fast", "value": "true"}],
        }
        try:
            slr.call_llm_role_with_parse_retry(
                role="debug",
                messages=[{"role": "user", "content": "x"}],
                is_valid=lambda raw: False,
                parse_fallback_kind="execution",
                llm_call=tracking,
                source="opencode",
                model="deepseek-v4-flash",
            )
        finally:
            slr._fallback_overrides = original

        # A cursor fallback entry must reach the cursor backend with its params.
        self.assertEqual(calls[-1], ("cursor", [{"id": "fast", "value": "true"}]))
        self.assertEqual(calls[0][0], "opencode")


class ModelConfigRetentionTests(unittest.TestCase):
    def test_cursor_params_survive_a_source_switch(self):
        from model_config import _normalize_role_entry

        entry = _normalize_role_entry(
            {
                "source": "opencode",
                "model": "deepseek-v4-flash",
                "cursor_params": [{"id": "fast", "value": "true"}],
            },
            "main_planner",
        )
        self.assertEqual(entry["cursor_params"], [{"id": "fast", "value": "true"}])


class SubagentModelSourceTests(unittest.TestCase):
    def test_cross_provider_model_inheritance_is_rejected(self):
        import model_config
        import subagent_runner

        original_get_role = subagent_runner.get_role_config
        original_job = subagent_runner.get_job_llm_config
        subagent_runner.get_role_config = lambda role: {
            "source": "cursor",
            "model": "",
            "effort": "m",
            "max_tokens": 4096,
        }
        subagent_runner.get_job_llm_config = lambda: {
            "llm_source": "opencode",
            "model": "deepseek-v4-flash",
        }
        try:
            with self.assertRaises(RuntimeError):
                subagent_runner._resolve_subagent_llm_settings("review")
        finally:
            subagent_runner.get_role_config = original_get_role
            subagent_runner.get_job_llm_config = original_job

    def test_same_source_inheritance_still_works(self):
        import subagent_runner

        original_get_role = subagent_runner.get_role_config
        original_job = subagent_runner.get_job_llm_config
        subagent_runner.get_role_config = lambda role: {
            "source": "opencode",
            "model": "",
            "effort": "m",
            "max_tokens": 4096,
        }
        subagent_runner.get_job_llm_config = lambda: {
            "llm_source": "opencode",
            "model": "deepseek-v4-flash",
        }
        try:
            settings = subagent_runner._resolve_subagent_llm_settings("review")
        finally:
            subagent_runner.get_role_config = original_get_role
            subagent_runner.get_job_llm_config = original_job

        self.assertEqual(settings["model"], "deepseek-v4-flash")
        self.assertEqual(settings["llm_source"], "opencode")


if __name__ == "__main__":
    unittest.main()
