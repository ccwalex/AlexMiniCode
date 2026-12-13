"""Tests for llm_memory drop tombstones and memory_inspection API gating."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
MODULES = ROOT / "modules"
if str(MODULES) not in sys.path:
    sys.path.insert(0, str(MODULES))


class LlmMemoryHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mem_dir = Path(self.tmp.name) / "agent_memory" / "reasoning"
        self.mem_dir.mkdir(parents=True)
        self.mem_path = self.mem_dir / "llm_memory.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _patch_cfg(self):
        import cfg

        return mock.patch.object(cfg.CFG, "PROJECT_ROOT", self.tmp.name)

    def test_drop_stable_indices_and_format(self):
        data = [
            {"issue": "a", "solution": "sa", "confidence": "high", "created_at": "t0"},
            {"issue": "b", "solution": "sb", "confidence": "low", "created_at": "t1"},
        ]
        self.mem_path.write_text(json.dumps(data), encoding="utf-8")

        with self._patch_cfg():
            from llm_memory import drop_llm_memory, format_llm_memory_list, load_llm_memory

            res = drop_llm_memory([0])
            self.assertTrue(res["success"])
            stored = load_llm_memory()
            self.assertTrue(stored[0].get("dropped"))
            self.assertFalse(stored[1].get("dropped"))

            fmt = format_llm_memory_list(stored)
            self.assertIn("[1] issue: b", fmt)
            self.assertNotIn("[0] issue: a", fmt)
            self.assertNotIn("confidence:", fmt)
            self.assertNotIn("created_at:", fmt)

            bad = drop_llm_memory([0])
            self.assertFalse(bad["success"])

    def test_strip_legacy_lines_embedded_in_fields(self):
        data = [
            {
                "issue": "topic",
                "solution": "do thing\n    confidence: high\n    created_at: 2020-01-01",
                "check": "ok\n    created_at: junk",
            }
        ]
        self.mem_path.write_text(json.dumps(data), encoding="utf-8")
        with self._patch_cfg():
            from llm_memory import format_llm_memory_list, strip_legacy_memory_prompt_lines

            self.assertEqual(strip_legacy_memory_prompt_lines("a\n confidence: x\n"), "a")
            fmt = format_llm_memory_list()
            self.assertIn("do thing", fmt)
            self.assertNotIn("confidence:", fmt)
            self.assertNotIn("created_at:", fmt)

    def test_drop_out_of_range(self):
        self.mem_path.write_text("[]", encoding="utf-8")
        with self._patch_cfg():
            from llm_memory import drop_llm_memory

            res = drop_llm_memory([0])
            self.assertFalse(res["success"])


class ParseDropMemoryTests(unittest.TestCase):
    def test_parse_drop_memory(self):
        from parse_api_plan import parse_api_plan

        ok = parse_api_plan([{"url": "/drop_memory", "payload": {"indices": [1, 2]}}])
        self.assertTrue(ok["success"])
        self.assertEqual(ok["calls"][0]["payload"]["indices"], [1, 2])

        coerced = parse_api_plan(
            [{"url": "/drop_memory", "payload": {"indices": ["1", 2.0]}}]
        )
        self.assertTrue(coerced["success"])
        self.assertEqual(coerced["calls"][0]["payload"]["indices"], [1, 2])

        bad = parse_api_plan([{"url": "/drop_memory", "payload": {"indices": []}}])
        self.assertFalse(bad["success"])

    def test_inspection_accepts_bare_index_list(self):
        from parse_api_plan import parse_api_plan

        with mock.patch.dict(os.environ, {"GEN2_JOB_MODE": "memory_inspection"}):
            ok = parse_api_plan("[0, 3, 7]\ncorrect list")
            self.assertTrue(ok["success"], ok)
            self.assertEqual(ok["calls"][0]["url"], "/drop_memory")
            self.assertEqual(ok["calls"][0]["payload"]["indices"], [0, 3, 7])

            wrapped = parse_api_plan({"plan": [1, 2]})
            self.assertTrue(wrapped["success"], wrapped)
            self.assertEqual(wrapped["calls"][0]["payload"]["indices"], [1, 2])

            indices_obj = parse_api_plan({"indices": [4, 5]})
            self.assertTrue(indices_obj["success"], indices_obj)
            self.assertEqual(indices_obj["calls"][0]["payload"]["indices"], [4, 5])

    def test_bare_index_list_rejected_outside_inspection(self):
        from parse_api_plan import parse_api_plan

        with mock.patch.dict(os.environ, {"GEN2_JOB_MODE": "execution"}):
            bad = parse_api_plan([0, 3, 7])
            self.assertFalse(bad["success"])

    def test_path_alias_and_flat_payload(self):
        from parse_api_plan import parse_api_plan

        raw = [
            {"path": "/drop_memory", "indices": [75, 76, 77]},
            {
                "path": "/write_llm_memory",
                "issue": "Bare python dies with chrt",
                "solution": "Use /usr/bin/python3",
                "check": "chrt: failed",
            },
        ]
        ok = parse_api_plan(raw)
        self.assertTrue(ok["success"], ok)
        self.assertEqual(ok["calls"][0]["url"], "/drop_memory")
        self.assertEqual(ok["calls"][0]["payload"]["indices"], [75, 76, 77])
        self.assertEqual(ok["calls"][1]["url"], "/write_llm_memory")
        self.assertEqual(ok["calls"][1]["payload"]["issue"], "Bare python dies with chrt")
        self.assertNotIn("path", ok["calls"][0]["payload"])

        content_wrapped = {
            "content": (
                '[{"path": "/drop_memory", "indices": [1, 2]},'
                ' {"path": "/done", "summary": "ok"}]'
            )
        }
        wrapped = parse_api_plan(content_wrapped)
        self.assertTrue(wrapped["success"], wrapped)
        self.assertEqual(wrapped["calls"][0]["url"], "/drop_memory")
        self.assertEqual(wrapped["calls"][1]["url"], "/done")


class ExecuteInspectionEndpointGatingTests(unittest.TestCase):
    def test_write_rejected_in_inspection(self):
        from execute_api_call import execute_api_call

        with mock.patch.dict(
            os.environ, {"GEN2_JOB_MODE": "memory_inspection", "AGENT_SUBAGENT_DEPTH": "0"}
        ):
            res = execute_api_call(
                {"url": "/write", "payload": {"path": "x.py", "content": "y"}}
            )
        self.assertFalse(res["success"])
        self.assertIn("memory_inspection", res["error"] or "")

    def test_implement_subagent_rejected_in_inspection(self):
        from execute_api_call import execute_api_call

        with mock.patch.dict(
            os.environ, {"GEN2_JOB_MODE": "memory_inspection", "AGENT_SUBAGENT_DEPTH": "0"}
        ):
            res = execute_api_call(
                {
                    "url": "/subagent",
                    "payload": {"task": "t", "role": "implement", "files": []},
                }
            )
        self.assertFalse(res["success"])
        self.assertIn("implement", res["error"] or "")


class ExecuteDropMemoryGatingTests(unittest.TestCase):
    def test_drop_memory_rejected_outside_inspection(self):
        from execute_api_call import execute_api_call

        with mock.patch.dict(os.environ, {"GEN2_JOB_MODE": "execution", "AGENT_SUBAGENT_DEPTH": "0"}):
            res = execute_api_call({"url": "/drop_memory", "payload": {"indices": [0]}})
        self.assertFalse(res["success"])
        self.assertIn("memory_inspection", res["error"] or "")

    def test_drop_memory_rejected_for_subagents(self):
        from execute_api_call import execute_api_call

        with mock.patch.dict(
            os.environ, {"GEN2_JOB_MODE": "memory_inspection", "AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"}
        ):
            res = execute_api_call({"url": "/drop_memory", "payload": {"indices": [0]}})
        self.assertFalse(res["success"])


class PerIterationReloadTests(unittest.TestCase):
    def test_format_for_prompt_reflects_drop_then_append(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mem_dir = Path(self.tmp.name) / "agent_memory" / "reasoning"
        mem_dir.mkdir(parents=True)
        mem_path = mem_dir / "llm_memory.json"
        mem_path.write_text(
            json.dumps(
                [
                    {"issue": "old", "solution": "x", "created_at": "t"},
                    {"issue": "keep", "solution": "y", "created_at": "t"},
                ]
            ),
            encoding="utf-8",
        )
        import cfg

        with mock.patch.object(cfg.CFG, "PROJECT_ROOT", self.tmp.name):
            from llm_memory import (
                append_llm_memory_item,
                drop_llm_memory,
                format_llm_memory_list_for_prompt,
            )

            drop_llm_memory([0])
            fmt_after_drop = format_llm_memory_list_for_prompt()
            self.assertIn("[1] issue: keep", fmt_after_drop)
            self.assertNotIn("old", fmt_after_drop)

            append_llm_memory_item("new", "z")
            fmt_after_add = format_llm_memory_list_for_prompt()
            self.assertIn("[2] issue: new", fmt_after_add)


class PromptFormatTests(unittest.TestCase):
    def test_build_prompt_omits_dropped(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mem_dir = Path(self.tmp.name) / "agent_memory" / "reasoning"
        mem_dir.mkdir(parents=True)
        mem_path = mem_dir / "llm_memory.json"
        mem_path.write_text(
            json.dumps(
                [
                    {"issue": "gone", "solution": "x", "created_at": "t", "dropped": True},
                    {"issue": "stay", "solution": "y", "created_at": "t"},
                ]
            ),
            encoding="utf-8",
        )
        import cfg

        with mock.patch.object(cfg.CFG, "PROJECT_ROOT", self.tmp.name):
            from build_prompt_v2 import build_prompt_v2

            _, user = build_prompt_v2("task")
            self.assertIn("[1] issue: stay", user)
            self.assertNotIn("gone", user)

    def test_inspection_prompt_omits_write_edit_and_is_compact(self):
        import cfg

        from memory_inspection_mode import build_memory_inspection_prompts

        system, user = build_memory_inspection_prompts("inspect")
        self.assertIn("/drop_memory", system)
        self.assertIn("/write_llm_memory", system)
        self.assertIn('"url": "/drop_memory"', system)
        self.assertIn('"url": "/read"', system)
        self.assertIn('"url": "/write_llm_memory"', system)
        self.assertIn('use "url" (not "path")', system)
        self.assertNotIn('/read — {"path"', system)
        self.assertNotIn("Use for new files", system)
        self.assertNotIn("structured modify-in-place", system)
        self.assertIn("review-only", system)
        self.assertLess(len(system), 4200)
        self.assertNotIn('"path": "/drop_memory"', user)
        self.assertNotIn('"path": "/write_llm_memory"', user)

    def test_inspection_prompt_lists_memory(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mem_dir = Path(self.tmp.name) / "agent_memory" / "reasoning"
        mem_dir.mkdir(parents=True)
        (mem_dir / "llm_memory.json").write_text(
            json.dumps([{"issue": "i", "solution": "s", "created_at": "t"}]),
            encoding="utf-8",
        )
        import cfg

        with mock.patch.object(cfg.CFG, "PROJECT_ROOT", self.tmp.name):
            from memory_inspection_mode import build_memory_inspection_prompts

            system, user = build_memory_inspection_prompts("inspect")
            self.assertIn("/drop_memory", system)
            self.assertIn("<llm_memory_list", user)
            self.assertIn("[0] issue: i", user)


class SubagentBlockedTests(unittest.TestCase):
    def test_drop_memory_blocked_for_review(self):
        from subagent_capabilities import is_allowed

        self.assertFalse(is_allowed("review", "/drop_memory"))


if __name__ == "__main__":
    unittest.main()