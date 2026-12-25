import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
MODULES = ROOT / "modules"
for path in (str(ROOT), str(MODULES)):
    if path not in sys.path:
        sys.path.insert(0, path)

import modules.build_prompt_v2 as prompt_module
import modules.execute_api_call as api_module
import opencode_registry
import modules.run_task_v2 as task_module
import modules.subagent_runner as runner
from modules.model_config import get_role_config, job_llm_config_scope, role_override_scope
from modules.parse_api_plan import parse_api_plan
from modules.build_feedback_context import subagent_feedback_from_execution_result


class SubagentDelegationTests(unittest.TestCase):
    def test_parser_accepts_normalized_final_subagent(self):
        parsed = parse_api_plan(
            [
                {
                    "url": "/subagent",
                    "payload": {
                        "task": "Inspect the parser",
                        "role": "review",
                        "files": ["agent/modules/parse_api_plan.py"],
                    },
                }
            ]
        )
        self.assertTrue(parsed["success"], parsed)
        payload = parsed["calls"][0]["payload"]
        self.assertEqual(payload["role"], "review")
        self.assertEqual(payload["files"], ["agent/modules/parse_api_plan.py"])
        # The planner never sets a deadline; Model Config owns it per role.
        self.assertNotIn("timeout_seconds", payload)

    def test_parser_drops_planner_supplied_timeout(self):
        parsed = parse_api_plan(
            [
                {
                    "url": "/subagent",
                    "payload": {
                        "task": "Inspect the parser",
                        "role": "review",
                        "timeout_seconds": 30,
                    },
                }
            ]
        )
        self.assertTrue(parsed["success"], parsed)
        self.assertNotIn("timeout_seconds", parsed["calls"][0]["payload"])

    def test_parser_ignores_role_timeout_for_implement(self):
        parsed = parse_api_plan(
            [
                {
                    "url": "/subagent",
                    "payload": {
                        "task": "Apply the patch checklist",
                        "role": "implement",
                        "files": ["agent/modules/foo.py"],
                    },
                }
            ]
        )
        self.assertTrue(parsed["success"], parsed)
        payload = parsed["calls"][0]["payload"]
        self.assertEqual(payload["role"], "implement")
        self.assertNotIn("timeout_seconds", payload)

    def test_parser_aliases_explore_to_review(self):
        parsed = parse_api_plan(
            [{"url": "/subagent", "payload": {"task": "inspect", "role": "explore"}}]
        )
        self.assertTrue(parsed["success"], parsed)
        self.assertEqual(parsed["calls"][0]["payload"]["role"], "review")

    def test_parser_rejects_nonfinal_or_legacy_mode(self):
        nonfinal = parse_api_plan(
            [
                {"url": "/subagent", "payload": {"task": "inspect"}},
                {"url": "/done", "payload": {}},
            ]
        )
        self.assertFalse(nonfinal["success"])
        self.assertIn("/subagent cannot be followed", nonfinal["error"])

        legacy_mode = parse_api_plan(
            [
                {
                    "url": "/subagent",
                    "payload": {
                        "task": "change a file",
                        "role": "implement",
                        "mode": "readonly",
                    },
                }
            ]
        )
        self.assertFalse(legacy_mode["success"])
        self.assertIn("mode is no longer supported", legacy_mode["error"])

    def test_api_surfaces_child_failure_without_entering_debug_failure(self):
        child = {
            "success": False,
            "status": "failed",
            "role": "review",
            "mode": "process",
            "summary": "Could not complete review",
            "artifacts": ["agent/changed.py"],
            "error": "child task failed",
        }
        with patch.object(api_module, "run_subagent", return_value=child), patch.object(
            api_module, "queue_dependency_cascade"
        ) as queue_cascade:
            read_cache = {"agent/changed.py": "stale", "agent/other.py": "keep"}
            result = api_module.execute_api_call(
                {
                    "url": "/subagent",
                    "payload": {"task": "Review this", "role": "review"},
                },
                read_cache=read_cache,
            )
        self.assertTrue(result["success"])
        self.assertTrue(result["request_feedback"])
        self.assertEqual(result["output"]["subagent_result"], child)
        self.assertEqual(read_cache["agent/changed.py"], "stale")
        queue_cascade.assert_not_called()

    def test_implement_subagent_queues_dependency_cascade_for_artifacts(self):
        child = {
            "success": True,
            "status": "completed",
            "role": "implement",
            "mode": "process",
            "summary": "Patched file",
            "artifacts": ["agent/changed.py"],
        }
        with patch.object(api_module, "run_subagent", return_value=child), patch.object(
            api_module, "read_file", return_value=(True, "new")
        ), patch.object(
            api_module, "refresh_after_file_change"
        ), patch.object(
            api_module, "queue_dependency_cascade"
        ) as queue_cascade:
            read_cache = {"agent/changed.py": "stale"}
            result = api_module.execute_api_call(
                {
                    "url": "/subagent",
                    "payload": {"task": "Implement fix", "role": "implement"},
                },
                read_cache=read_cache,
            )
        self.assertTrue(result["success"])
        queue_cascade.assert_called_once()

    def test_parent_feedback_is_summary_only_and_bounded(self):
        execution = {
            "results": [
                {
                    "url": "/subagent",
                    "output": {
                        "subagent_result": {
                            "success": True,
                            "status": "completed",
                            "role": "review",
                            "mode": "process",
                            "summary": "x" * 10000,
                            "artifacts": ["agent/a.py"],
                            "run_id": "subagent_1",
                            "run_state": {"secret": "must not cross"},
                            "read_cache": {"agent/a.py": "must not cross"},
                        }
                    },
                }
            ]
        }
        feedback = subagent_feedback_from_execution_result(execution, max_chars=1200)
        self.assertIn('<subagent role="review"', feedback)
        self.assertIn("[TRUNCATED]", feedback)
        self.assertNotIn("run_state", feedback)
        self.assertNotIn("read_cache", feedback)
        self.assertLessEqual(len(feedback), 1240)

    def test_review_child_blocks_write_at_runtime(self):
        with patch.dict(os.environ, {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"}):
            result = api_module.execute_api_call(
                {"url": "/write", "payload": {"path": "a.py", "content": "x"}},
            )
        self.assertFalse(result["success"])
        self.assertIn("not available to review subagents", result["error"])

    def test_process_mode_launches_isolated_worker_and_filters_result(self):
        class FakeProcess:
            pid = 12345

            def __init__(self, command):
                self.command = command
                self.task_text = ""

            def wait(self, timeout=None):
                config_path = Path(self.command[self.command.index("--config") + 1])
                config = json.loads(config_path.read_text(encoding="utf-8"))
                self.task_text = str(config.get("task") or "")
                result_path = Path(self.command[self.command.index("--result") + 1])
                result_path.write_text(
                    json.dumps(
                        {
                            "success": True,
                            "status": "done",
                            "summary": "Implemented safely",
                            "read_cache": {"secret.py": "hidden"},
                            "run_state": {
                                "writes": [{"path": "agent/new.py", "success": True}],
                                "edits": [{"path": "agent/old.py", "success": True}],
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                return 0

        captured = {}

        def fake_popen(command, **kwargs):
            process = FakeProcess(command)
            captured["process"] = process
            captured.update(kwargs)
            return process

        with patch.dict(os.environ, {"GEN2_JOB_DIR": "/tmp/parent-job"}), patch.object(
            runner.subprocess, "Popen", side_effect=fake_popen
        ):
            result = runner.run_subagent(
                "Implement one change",
                role="implement",
                files=[],
            )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["summary"], "Implemented safely")
        self.assertEqual(result["artifacts"], ["agent/new.py", "agent/old.py"])
        self.assertNotIn("run_state", result)
        self.assertNotIn("read_cache", result)
        self.assertEqual(captured["env"]["AGENT_SUBAGENT_DEPTH"], "1")
        self.assertEqual(captured["env"]["AGENT_SUBAGENT_ROLE"], "implement")
        self.assertTrue(captured["env"].get("AGENT_SUBAGENT_RUN_ID", "").startswith("subagent_"))
        self.assertNotIn("GEN2_JOB_DIR", captured["env"])
        self.assertTrue(captured["start_new_session"])
        self.assertIn("/done", captured["process"].task_text)
        self.assertNotIn("You are an executor, not a planner", captured["process"].task_text)
        self.assertNotIn("ambiguous or incomplete", captured["process"].task_text)
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "implement"},
        ):
            implement_system, _ = prompt_module.build_prompt_v2("task")
        self.assertIn("do not redesign or plan beyond it", implement_system)
        self.assertIn("exactly what is missing", implement_system)

    def test_role_timeout_comes_from_model_config(self):
        with patch.object(
            runner,
            "get_role_config",
            side_effect=lambda role: {
                "source": "opencode",
                "model": "m",
                "effort": "m",
                "max_tokens": 8192,
                "timeout_seconds": {"subagent_review": 420, "subagent_implement": 900}.get(role, 0),
            },
        ):
            self.assertEqual(runner.default_subagent_timeout_seconds("review"), 420)
            self.assertEqual(runner.default_subagent_timeout_seconds("implement"), 900)
            self.assertEqual(runner.normalize_subagent_timeout(None, "review"), 420)

    def test_zero_role_timeout_means_no_deadline(self):
        with patch.object(
            runner,
            "get_role_config",
            return_value={
                "source": "opencode",
                "model": "m",
                "effort": "m",
                "max_tokens": 8192,
                "timeout_seconds": 0,
            },
        ):
            self.assertIsNone(runner.default_subagent_timeout_seconds("review"))
            self.assertIsNone(runner.normalize_subagent_timeout(None, "review"))

            class NeverTimesOut:
                pid = 7777

                def __init__(self, command):
                    self.command = command

                def wait(self, timeout=None):
                    # No deadline must reach the process call as None, not a constant.
                    assert timeout is None, f"unexpected timeout {timeout}"
                    result_path = Path(self.command[self.command.index("--result") + 1])
                    result_path.write_text(
                        json.dumps({"success": True, "status": "done", "summary": "ok"}),
                        encoding="utf-8",
                    )
                    return 0

            with patch.object(
                runner.subprocess,
                "Popen",
                side_effect=lambda command, **kwargs: NeverTimesOut(command),
            ):
                result = runner.run_subagent("Review", role="review")
        self.assertTrue(result["success"], result)

    def test_process_timeout_terminates_child_process_group(self):
        class HangingProcess:
            pid = 4321

            def __init__(self):
                self.waits = 0

            def wait(self, timeout=None):
                self.waits += 1
                if self.waits == 1:
                    raise runner.subprocess.TimeoutExpired("worker", timeout)
                return -15

        signals = []
        with patch.object(runner.subprocess, "Popen", return_value=HangingProcess()), patch.object(
            runner.os, "killpg", side_effect=lambda pid, sig: signals.append((pid, sig))
        ):
            result = runner.run_subagent(
                "Slow task",
                role="review",
                timeout_seconds=1,
            )
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(signals, [(4321, runner.signal.SIGTERM)])

    def test_successful_process_requires_nonempty_done_summary(self):
        class EmptySummaryProcess:
            pid = 5432

            def __init__(self, command):
                self.command = command

            def wait(self, timeout=None):
                result_path = Path(self.command[self.command.index("--result") + 1])
                result_path.write_text(
                    json.dumps({"success": True, "status": "done", "summary": ""}),
                    encoding="utf-8",
                )
                return 0

        with patch.object(runner, "_max_subagent_repair_loops", return_value=1), patch.object(
            runner.subprocess,
            "Popen",
            side_effect=lambda command, **kwargs: EmptySummaryProcess(command),
        ):
            result = runner.run_subagent(
                "Task missing summary",
                role="implement",
            )
        self.assertFalse(result["success"])
        self.assertIn("empty /done summary", result["error"])

    def test_nested_process_delegation_is_rejected_before_spawn(self):
        with patch.dict(os.environ, {"AGENT_SUBAGENT_DEPTH": "1"}), patch.object(
            runner.subprocess, "Popen"
        ) as popen:
            result = runner.run_subagent("Nested task", role="review")
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "rejected")
        popen.assert_not_called()

    def test_peer_repair_retries_after_failure_then_succeeds(self):
        fail_result = {
            "success": False,
            "role": "review",
            "status": "failed",
            "summary": "Could not complete review",
            "artifacts": [],
            "error": "shell command failed",
        }
        success_result = {
            "success": True,
            "role": "review",
            "status": "done",
            "summary": "Found the call site",
            "artifacts": [],
        }
        calls = []

        def fake_run_process(task, role, files, timeout_seconds):
            calls.append({"task": task, "role": role})
            if len(calls) == 1:
                return fail_result
            return success_result

        with patch.object(runner, "_run_process", side_effect=fake_run_process):
            result = runner.run_subagent("Inspect parser", role="review")

        self.assertTrue(result["success"], result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["role"], "review")
        self.assertEqual(calls[1]["role"], "review")
        self.assertEqual(calls[0]["task"], "Inspect parser")
        self.assertIn("<prior_subagent_failure>", calls[1]["task"])
        self.assertIn("shell command failed", calls[1]["task"])

    def test_peer_repair_stops_at_max_loops(self):
        fail_result = {
            "success": False,
            "role": "implement",
            "status": "failed",
            "summary": "still broken",
            "artifacts": [],
            "error": "write failed",
        }
        with patch.object(runner, "_max_subagent_repair_loops", return_value=10), patch.object(
            runner, "_run_process", return_value=fail_result
        ) as run_process:
            result = runner.run_subagent("Implement fix", role="implement")

        self.assertFalse(result["success"])
        self.assertEqual(run_process.call_count, 10)
        self.assertEqual(result["error"], "write failed")

    def test_peer_repair_does_not_retry_on_timeout(self):
        timeout_result = {
            "success": False,
            "role": "review",
            "status": "timed_out",
            "summary": "",
            "artifacts": [],
            "error": "subagent timed out after 1s",
        }
        with patch.object(runner, "_run_process", return_value=timeout_result) as run_process:
            result = runner.run_subagent("Slow task", role="review", timeout_seconds=1)

        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "timed_out")
        run_process.assert_called_once()

    def test_peer_repair_does_not_retry_on_rejected(self):
        with patch.object(runner, "_run_process") as run_process:
            result = runner.run_subagent("", role="review")
        self.assertEqual(result["status"], "rejected")
        run_process.assert_not_called()

    def test_subagent_roles_exist_and_child_prompt_hides_delegation(self):
        for role in ("subagent_review", "subagent_implement"):
            self.assertTrue(get_role_config(role)["model"])

        with patch.dict(os.environ, {"AGENT_SUBAGENT_DEPTH": "0"}):
            parent_prompt, _ = prompt_module.build_prompt_v2("task")
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"},
        ):
            child_prompt, _ = prompt_module.build_prompt_v2("task")
        self.assertIn("5. /subagent", parent_prompt)
        self.assertNotIn("5. /subagent", child_prompt)

    def test_review_child_prompt_omits_blocked_endpoints(self):
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"},
        ):
            review_prompt, _ = prompt_module.build_prompt_v2("task")
        endpoints = review_prompt.split("<ep>")[1].split("</ep>")[0]
        self.assertIn("1. /read", endpoints)
        self.assertNotIn(". /write", endpoints)
        self.assertNotIn(". /edit", endpoints)
        self.assertNotIn("/write_llm_memory", endpoints)
        self.assertNotIn("/conflict", endpoints)
        self.assertNotIn("/subagent", review_prompt)
        self.assertNotIn("meta_writer", review_prompt)
        self.assertNotIn("parent /read", review_prompt)
        self.assertIn("sub:review", review_prompt)

    def test_implement_child_prompt_includes_write_edit(self):
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "implement"},
        ):
            implement_prompt, _ = prompt_module.build_prompt_v2("task")
        self.assertIn("/write", implement_prompt)
        self.assertIn("/edit", implement_prompt)
        self.assertNotIn("5. /subagent", implement_prompt)

    def test_parent_prompt_describes_subagent_context_isolation(self):
        with patch.dict(os.environ, {"AGENT_SUBAGENT_DEPTH": "0"}):
            parent_prompt, _ = prompt_module.build_prompt_v2("task")
        self.assertIn("Subagent gets ONLY task", parent_prompt)
        self.assertIn("never parent read_cache/scratchpad/shell output", parent_prompt)
        self.assertIn("Never paste prior_* blocks", parent_prompt)
        self.assertIn("<prior_task>", parent_prompt)
        self.assertIn('<scratchpad loop="main">', parent_prompt)
        self.assertIn("role=review:", parent_prompt)
        self.assertIn("role=implement:", parent_prompt)
        self.assertIn("avoid review /subagent unless isolation or parallelism clearly helps", parent_prompt)
        self.assertIn("LAST RESORT executor", parent_prompt)
        self.assertIn("closed checklist", parent_prompt)
        self.assertIn("zero reasoning", parent_prompt)
        self.assertNotIn("modify less than 3 files", parent_prompt)

    def test_implement_child_prompt_frames_executor_not_planner(self):
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "implement"},
        ):
            implement_prompt, _ = prompt_module.build_prompt_v2("task")
        self.assertIn("do not redesign or plan beyond it", implement_prompt)
        self.assertIn("exactly what is missing", implement_prompt)
        self.assertNotIn("5. /subagent", implement_prompt)

    def test_per_job_role_overrides_apply_to_subagent_roles(self):
        with role_override_scope(
            {
                "subagent_review": {
                    "source": "cursor",
                    "model": "job-review",
                    "effort": "h",
                    "max_tokens": 1111,
                }
            }
        ):
            cfg = get_role_config("subagent_review")
            planner = get_role_config("main_planner")
        self.assertEqual(cfg["model"], "job-review")
        self.assertEqual(cfg["source"], "cursor")
        self.assertEqual(cfg["effort"], "h")
        self.assertEqual(cfg["max_tokens"], 1111)
        self.assertNotEqual(planner.get("model"), "job-review")
        self.assertNotEqual(get_role_config("subagent_review")["model"], "job-review")

    def test_subagent_llm_settings_prefer_role_source_over_job_source(self):
        with job_llm_config_scope(llm_source="cursor", model="composer-2.5"), role_override_scope(
            {
                "subagent_review": {
                    "source": "opencode",
                    "model": "deepseek-v4-flash",
                    "effort": "m",
                    "max_tokens": 8192,
                }
            }
        ):
            settings = runner._resolve_subagent_llm_settings("review")
        self.assertEqual(settings["llm_source"], "opencode")
        self.assertEqual(settings["model"], "deepseek-v4-flash")
        self.assertIsNone(settings["cursor_params"])

    def test_subagent_llm_settings_keep_role_source_when_matching_global_defaults(self):
        with job_llm_config_scope(llm_source="cursor", model="composer-2.5"), role_override_scope(
            {
                "subagent_review": {
                    "source": "opencode",
                    "model": "deepseek-v4-flash",
                    "effort": "m",
                    "max_tokens": 8192,
                }
            }
        ):
            settings = runner._resolve_subagent_llm_settings("review")
        self.assertEqual(settings["llm_source"], "opencode")
        self.assertNotEqual(settings["llm_source"], "cursor")

    def test_subagent_worker_role_overrides_pin_planner_roles(self):
        llm_settings = {
            "llm_source": "opencode",
            "model": "glm-5.3-flash",
            "effort": "m",
            "max_tokens": 8192,
        }
        overrides = runner._build_subagent_worker_role_overrides(
            llm_settings,
            {
                "subagent_review": {
                    "source": "opencode",
                    "model": "glm-5.3-flash",
                    "effort": "m",
                    "max_tokens": 8192,
                }
            },
        )
        self.assertEqual(overrides["main_planner"]["model"], "glm-5.3-flash")
        self.assertEqual(overrides["context_rewriter"]["source"], "opencode")
        self.assertEqual(overrides["debug"]["model"], "glm-5.3-flash")

    def test_subagent_worker_config_skips_rewrite_and_carries_job_id(self):
        llm_settings = {
            "llm_source": "opencode",
            "model": "qwen3.8-flash",
            "effort": "m",
            "max_tokens": 8192,
        }
        config = runner.build_subagent_worker_config(
            task="delegated task",
            role="review",
            llm_settings=llm_settings,
            parent_job_id="job_20260101_abcd1234",
        )
        self.assertTrue(config.get("skip_task_rewrite"))
        self.assertEqual(config.get("job_id"), "job_20260101_abcd1234")
        self.assertEqual(config["role_overrides"]["main_planner"]["model"], "qwen3.8-flash")
        self.assertEqual(config["role_overrides"]["context_rewriter"]["source"], "opencode")

    def test_implement_subagent_worker_gets_more_planner_loops(self):
        llm_settings = {
            "llm_source": "opencode",
            "model": "deepseek-v4-flash",
            "effort": "m",
            "max_tokens": 8192,
        }
        review_cfg = runner.build_subagent_worker_config(
            task="review task",
            role="review",
            llm_settings=llm_settings,
        )
        implement_cfg = runner.build_subagent_worker_config(
            task="implement task",
            role="implement",
            llm_settings=llm_settings,
        )
        self.assertEqual(review_cfg["max_iterations"], 10)
        self.assertEqual(implement_cfg["max_iterations"], 20)
        self.assertEqual(runner._max_subagent_repair_loops("review"), 10)
        self.assertEqual(runner._max_subagent_repair_loops("implement"), 20)

    def test_worker_roles_inherit_no_limit_timeout(self):
        """A subagent set to "no limit" must not hand its inner calls 240s."""
        overrides = runner._build_subagent_worker_role_overrides(
            {
                "llm_source": "opencode",
                "model": "m",
                "effort": "m",
                "max_tokens": 8192,
                "timeout_seconds": None,
                "role_timeout_seconds": 0,
            }
        )
        for role_name in ("main_planner", "context_rewriter", "debug"):
            self.assertEqual(overrides[role_name]["timeout_seconds"], 0, role_name)

    def test_worker_roles_inherit_finite_timeout(self):
        overrides = runner._build_subagent_worker_role_overrides(
            {
                "llm_source": "opencode",
                "model": "m",
                "effort": "m",
                "max_tokens": 8192,
                "timeout_seconds": 900,
                "role_timeout_seconds": 900,
            }
        )
        for role_name in ("main_planner", "context_rewriter", "debug"):
            self.assertEqual(overrides[role_name]["timeout_seconds"], 900, role_name)

    def test_subagent_skips_debug_and_returns_failure_feedback(self):
        failed_call = {"url": "/write", "payload": {"path": "a.py", "content": "x"}}
        failed_result = {
            "success": False,
            "url": "/write",
            "error": "write verifier rejected content",
            "output": None,
        }

        with patch.dict(os.environ, {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"}), patch.object(
            task_module,
            "rewrite_task",
            return_value={"success": True, "rewritten_task": "delegated task"},
        ), patch.object(
            task_module, "build_prompt_v2", return_value=("system", "user")
        ), patch.object(
            task_module, "_call_planner_llm", return_value=[]
        ), patch.object(
            task_module,
            "parse_api_plan",
            return_value={"success": True, "calls": [failed_call]},
        ), patch.object(
            task_module,
            "execute_api_plan",
            return_value={
                "success": False,
                "status": "failed",
                "run_state": None,
                "read_cache": {},
                "results": [failed_result],
                "failed_call": failed_call,
                "failed_result": failed_result,
                "error": "write verifier rejected content",
            },
        ), patch.object(
            task_module, "execute_debug_v2"
        ) as debug:
            result = task_module.run_task_v2(
                "delegated task",
                max_iterations=3,
                max_retries=2,
            )

        self.assertFalse(result["success"], result)
        self.assertEqual(result["status"], "failed")
        self.assertIn("write verifier rejected content", result["reason"])
        self.assertIn("write verifier rejected content", result["summary"])
        debug.assert_not_called()

    def test_main_loop_replans_with_only_subagent_summary(self):
        prompts = []
        executions = {"count": 0}

        def fake_build(task, context="", scratchpad_content="", iteration=None, **kwargs):
            prompts.append(kwargs.get("execution_notes", ""))
            return "system", "user"

        def fake_execute(calls, run_state=None, read_cache=None, **kwargs):
            executions["count"] += 1
            if executions["count"] == 1:
                return {
                    "success": True,
                    "status": "request_feedback",
                    "run_state": run_state,
                    "read_cache": read_cache,
                    "results": [
                        {
                            "url": "/subagent",
                            "output": {
                                "subagent_result": {
                                    "success": True,
                                    "status": "completed",
                                    "role": "review",
                                    "mode": "process",
                                    "summary": "Found the relevant call site",
                                    "artifacts": [],
                                    "run_state": {"hidden": True},
                                    "read_cache": {"hidden.py": "secret"},
                                }
                            },
                        }
                    ],
                    "done": False,
                    "error": None,
                }
            return {
                "success": True,
                "status": "done",
                "run_state": run_state,
                "read_cache": read_cache,
                "results": [{"url": "/done", "output": "finished"}],
                "done": True,
                "error": None,
            }

        with patch.object(
            task_module,
            "rewrite_task",
            return_value={"success": True, "rewritten_task": "task"},
        ), patch.object(task_module, "ensure_memory_files"), patch.object(
            opencode_registry, "maybe_preflight_opencode_role_models", return_value=None
        ), patch.object(task_module, "build_prompt_v2", side_effect=fake_build), patch.object(
            task_module, "_call_planner_llm", return_value=[]
        ), patch.object(
            task_module,
            "parse_api_plan",
            return_value={"success": True, "calls": [{"url": "/done", "payload": {}}]},
        ), patch.object(
            task_module, "execute_api_plan", side_effect=fake_execute
        ):
            result = task_module.run_task_v2(
                "task",
                max_iterations=3,
                max_feedback_loops=1,
            )

        self.assertTrue(result["success"], result)
        self.assertEqual(result["summary"], "finished")
        self.assertEqual(len(prompts), 2)
        self.assertIn("Found the relevant call site", prompts[1])
        self.assertNotIn("read_cache", prompts[1])
        self.assertNotIn("run_state", prompts[1])

    def test_parser_accepts_trailing_review_batch(self):
        parsed = parse_api_plan(
            [
                {"url": "/subagent", "payload": {"task": "one", "role": "review"}},
                {"url": "/subagent", "payload": {"task": "two", "role": "review"}},
            ]
        )
        self.assertTrue(parsed["success"], parsed)
        self.assertEqual(len(parsed["calls"]), 2)

    def test_parser_rejects_noncontiguous_or_oversized_subagent_batch(self):
        split = parse_api_plan(
            [
                {"url": "/subagent", "payload": {"task": "one"}},
                {"url": "/read", "payload": {"path": "a.py"}},
                {"url": "/subagent", "payload": {"task": "two"}},
            ]
        )
        self.assertFalse(split["success"])
        too_many = parse_api_plan(
            [{"url": "/subagent", "payload": {"task": f"t{i}"}} for i in range(9)]
        )
        self.assertFalse(too_many["success"])
        self.assertIn("at most", too_many["error"])

    def test_parallel_review_subagents_do_not_reenter_same_context(self):
        specs = [
            {"task": f"task-{index}", "timeout_seconds": 5}
            for index in range(4)
        ]
        with patch.object(
            runner,
            "run_subagent",
            side_effect=lambda **kwargs: {
                "success": True,
                "status": "completed",
                "role": "review",
                "mode": "process",
                "summary": kwargs.get("task", ""),
                "artifacts": [],
            },
        ) as run_subagent:
            results = runner.run_review_subagents_parallel(specs)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(item.get("success") for item in results))
        self.assertEqual(run_subagent.call_count, 4)
        self.assertNotIn(
            "already entered",
            " ".join(str(item.get("error") or "") for item in results),
        )

    def test_execute_plan_runs_review_batch_in_parallel_helper(self):
        import modules.execute_api_plan as plan_module

        calls = [
            {"url": "/subagent", "payload": {"task": "one", "role": "review"}},
            {"url": "/subagent", "payload": {"task": "two", "role": "review"}},
        ]
        child = {
            "success": True,
            "status": "completed",
            "role": "review",
            "mode": "process",
            "summary": "ok",
            "artifacts": [],
        }
        with patch.object(
            plan_module, "run_review_subagents_parallel", return_value=[child, dict(child)]
        ) as parallel, patch.object(plan_module, "execute_api_call") as sequential:
            result = plan_module.execute_api_plan(calls)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "request_feedback")
        self.assertEqual(len(result["results"]), 2)
        parallel.assert_called_once()
        sequential.assert_not_called()

    def test_execute_plan_runs_mixed_batch_review_parallel_then_implement(self):
        import modules.execute_api_plan as plan_module

        calls = [
            {"url": "/subagent", "payload": {"task": "impl", "role": "implement"}},
            {"url": "/subagent", "payload": {"task": "rev", "role": "review"}},
        ]
        seen = []

        def fake_execute(call, **kwargs):
            seen.append(call["payload"]["task"])
            return {
                "success": True,
                "url": "/subagent",
                "payload": call["payload"],
                "output": {"subagent_result": {"success": True, "summary": call["payload"]["task"]}},
                "request_feedback": True,
                "done": False,
                "conflict": False,
                "error": None,
            }

        with patch.object(
            plan_module,
            "run_review_subagents_parallel",
            return_value=[{"success": True, "summary": "rev"}],
        ) as parallel, patch.object(
            plan_module, "execute_api_call", side_effect=fake_execute
        ) as sequential:
            result = plan_module.execute_api_plan(calls)
        self.assertTrue(result["success"], result)
        parallel.assert_called_once()
        sequential.assert_called_once()
        self.assertEqual(seen, ["impl"])
        self.assertEqual(len(result["results"]), 2)

    def test_execute_plan_continues_from_read_into_trailing_subagent(self):
        import modules.execute_api_plan as plan_module

        calls = [
            {"url": "/read", "payload": {"path": "a.py"}},
            {"url": "/subagent", "payload": {"task": "review a.py", "role": "review"}},
        ]
        seen = []

        def fake_execute(call, **kwargs):
            seen.append(call["url"])
            return {
                "success": True,
                "url": "/read",
                "payload": call["payload"],
                "output": {"content": "abc"},
                "error": None,
                "done": False,
                "conflict": False,
                "request_feedback": True,
            }

        with patch.object(plan_module, "execute_api_call", side_effect=fake_execute), patch.object(
            plan_module,
            "run_review_subagents_parallel",
            return_value=[{"success": True, "summary": "reviewed"}],
        ) as parallel:
            result = plan_module.execute_api_plan(calls)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "request_feedback")
        self.assertEqual(seen, ["/read"])
        self.assertEqual([item["url"] for item in result["results"]], ["/read", "/subagent"])
        parallel.assert_called_once()
        feedback = subagent_feedback_from_execution_result(result)
        self.assertIn("<subagent ", feedback)
        self.assertIn("reviewed", feedback)

    def test_execute_plan_continues_through_write_when_subagent_remains(self):
        import modules.execute_api_plan as plan_module

        calls = [
            {"url": "/read", "payload": {"path": "a.py"}},
            {"url": "/write", "payload": {"path": "b.py", "content": "x"}},
            {"url": "/subagent", "payload": {"task": "review", "role": "review"}},
        ]
        seen = []

        def fake_execute(call, **kwargs):
            seen.append(call["url"])
            return {
                "success": True,
                "url": call["url"],
                "payload": call["payload"],
                "output": {"ok": True},
                "error": None,
                "done": False,
                "conflict": False,
                "request_feedback": call["url"] == "/read",
            }

        with patch.object(plan_module, "execute_api_call", side_effect=fake_execute), patch.object(
            plan_module,
            "run_review_subagents_parallel",
            return_value=[{"success": True, "summary": "ok"}],
        ):
            result = plan_module.execute_api_plan(calls)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["status"], "request_feedback")
        self.assertEqual(seen, ["/read", "/write"])

    def test_review_file_context_omits_code_table(self):
        with patch.object(runner, "read_file", return_value=(True, "print(1)\n")):
            rendered, _ = runner._load_file_context(["a.py"], role="review")
        self.assertIn("<file_context>", rendered)
        self.assertNotIn("<code_table>", rendered)

    def test_implement_file_context_includes_code_table(self):
        with patch.object(runner, "read_file", return_value=(True, "print(1)\n")):
            rendered, _ = runner._load_file_context(["a.py"], role="implement")
        self.assertIn("<code_table>", rendered)

    def test_scratchpad_reaches_repair_task_not_parent_result(self):
        fail = {
            "success": False,
            "role": "review",
            "status": "failed",
            "summary": "failed",
            "artifacts": [],
            "error": "x",
            "_child_scratchpad": "prior finding line",
        }
        success = {
            "success": True,
            "role": "review",
            "status": "done",
            "summary": "ok",
            "artifacts": [],
        }
        calls = []

        def fake_run_process(task, role, files, timeout_seconds):
            calls.append(task)
            return dict(fail if len(calls) == 1 else success)

        with patch.object(runner, "_run_process", side_effect=fake_run_process):
            result = runner.run_subagent("Review", role="review")
        self.assertTrue(result["success"])
        self.assertIn("<prior_subagent_scratchpad>", calls[1])
        self.assertIn("prior finding line", calls[1])
        self.assertNotIn("_child_scratchpad", result)

    def test_subagent_child_planner_session_id_differs_from_parent(self):
        import modules.run_task_v2 as task_module

        job_id = "job-peer-test"
        with task_module.opencode_job_scope(job_id):
            os.environ.pop("AGENT_SUBAGENT_DEPTH", None)
            os.environ.pop("AGENT_SUBAGENT_ROLE", None)
            os.environ.pop("AGENT_SUBAGENT_RUN_ID", None)
            parent = task_module._planner_session_id()
            with patch.dict(
                os.environ,
                {
                    "AGENT_SUBAGENT_DEPTH": "1",
                    "AGENT_SUBAGENT_ROLE": "review",
                    "AGENT_SUBAGENT_RUN_ID": "subagent_abc",
                },
            ):
                child = task_module._planner_session_id()
        self.assertIn("planner", parent)
        self.assertIn("subagent", child)
        self.assertIn("subagent_abc", child)
        self.assertNotEqual(parent, child)

    def test_implement_executor_rules_appear_once_in_system_prompt(self):
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "implement"},
        ):
            system_prompt, _ = prompt_module.build_prompt_v2("task")
        self.assertEqual(system_prompt.count("do not redesign or plan beyond it"), 1)
        self.assertEqual(system_prompt.count('never hide failures with "|| true"'), 1)

    def test_child_user_prompt_omits_standing_memory(self):
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"},
        ):
            _, child_user = prompt_module.build_prompt_v2(
                "delegated body",
                scratchpad_content="child working note",
                iteration=2,
            )
        self.assertNotIn("<current_task>", child_user)
        self.assertIn("delegated body", child_user)
        self.assertIn('<scratchpad loop="subagent">', child_user)
        self.assertIn("child working note", child_user)
        self.assertNotIn("<principles>", child_user)
        self.assertNotIn("<memory>", child_user)
        self.assertNotIn("<standing_context>", child_user)

    def test_child_user_prompt_single_file_context_at_depth_one(self):
        from modules.extract_task_context import task_without_file_context

        embedded_context = (
            '<file_context>\n'
            '<file_1 path="agent/modules/foo.py">\n'
            "<content>\nprint(1)\n</content>\n"
            "</file_1>\n"
            "</file_context>"
        )
        delegated_task = (
            "<delegated_task>Inspect foo</delegated_task>\n"
            "<delegation_rules>read-only</delegation_rules>\n"
            f"{embedded_context}"
        )
        merged_context = embedded_context
        stripped_task = task_without_file_context(delegated_task)
        self.assertNotIn("<file_context>", stripped_task)

        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"},
        ):
            _, child_user = prompt_module.build_prompt_v2(
                stripped_task,
                iteration=2,
                file_context=merged_context,
            )
        self.assertNotIn("<current_task>", child_user)
        self.assertIn("<delegated_task>Inspect foo</delegated_task>", child_user)
        self.assertEqual(child_user.count("<file_context>"), 1)
        self.assertEqual(child_user.count('<file_1 path="agent/modules/foo.py">'), 1)

    def test_child_scratchpad_uses_subagent_loop_not_main(self):
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"},
        ):
            _, child_user = prompt_module.build_prompt_v2(
                "<delegated_task>x</delegated_task>",
                scratchpad_content="child note",
                iteration=2,
            )
        self.assertIn('<scratchpad loop="subagent">', child_user)
        self.assertNotIn('<scratchpad loop="main">', child_user)

    def test_sanitize_subagent_task_strips_parent_blocks(self):
        from modules.parse_api_plan import sanitize_subagent_task_parent_context

        raw = (
            "<prior_scratchpad>\nsecret\n</prior_scratchpad>\n"
            '<scratchpad loop="main">\nmain pad\n</scratchpad>\n'
            "Inspect foo.py."
        )
        cleaned = sanitize_subagent_task_parent_context(raw)
        self.assertNotIn("secret", cleaned)
        self.assertNotIn("main pad", cleaned)
        self.assertIn("Inspect foo.py", cleaned)

    def test_child_prompts_preserve_essential_semantics(self):
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "review"},
        ):
            review_system, _ = prompt_module.build_prompt_v2("task")
        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "implement"},
        ):
            implement_system, _ = prompt_module.build_prompt_v2("task")

        for prompt in (review_system, implement_system):
            self.assertIn('JSON list of tool calls: [{"url"', prompt)
            self.assertIn("No markdown, no prose, no code fences", prompt)
            self.assertIn("dropped after the next turn", prompt)
            self.assertIn("persist anything you still need via /scratchpad", prompt)
            self.assertIn("its content only appears in the NEXT prompt", prompt)
            self.assertIn("Ends the turn", prompt)
            self.assertIn("Persistent notes that survive turns", prompt)
            self.assertIn("always before /drop_cache", prompt)
            self.assertIn('{"paths":["a.py"]}', prompt)

        self.assertIn("read-only", review_system)
        self.assertIn("summary = your findings", review_system)
        self.assertNotIn("/edit", review_system.split("<ep>")[0])
        self.assertNotIn("changed paths", review_system)

        self.assertIn("def edit(code)", implement_system)
        self.assertIn("return code", implement_system)
        self.assertIn("never hide failures", implement_system)
        self.assertIn("agent-implementation only", implement_system)
        self.assertIn("beside related files", implement_system)
        self.assertIn("metadata is written separately", implement_system)
        self.assertIn("changed paths + how you verified", implement_system)
        self.assertNotIn("exec!plnr", implement_system)
        self.assertNotIn("meta_writer≠inline", implement_system)
        self.assertNotIn("meta_writer≠inline", review_system)

    def test_child_shell_doc_lists_forbidden_writes(self):
        for role in ("review", "implement"):
            with patch.dict(
                os.environ,
                {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": role},
            ):
                system_prompt, _ = prompt_module.build_prompt_v2("task")
            self.assertIn("No file writes", system_prompt)
            self.assertIn("sed -i", system_prompt)
            self.assertIn("heredoc", system_prompt)

    def test_child_loop_omits_code_tables_for_review_only(self):
        import modules.execute_api_plan as plan_module

        captured_contexts = []

        def fake_build_prompt_v2(
            task,
            context="",
            scratchpad_content="",
            iteration=None,
            file_context="",
            module_registry="",
            execution_notes="",
            prior_job_continuity="",
            **kwargs,
        ):
            captured_contexts.append(file_context)
            return "system", "user"

        read_calls = {"n": 0}

        def fake_execute_api_plan(calls, run_state=None, read_cache=None, **kwargs):
            read_calls["n"] += 1
            if read_calls["n"] == 1:
                read_cache["a.py"] = "print(1)\n"
                return {
                    "success": True,
                    "status": "request_feedback",
                    "run_state": run_state,
                    "read_cache": read_cache,
                    "results": [
                        {
                            "success": True,
                            "url": "/read",
                            "payload": {"path": "a.py"},
                            "output": "print(1)\n",
                            "error": None,
                            "done": False,
                            "request_feedback": True,
                        }
                    ],
                    "failed_call": None,
                    "failed_result": None,
                    "feedback": None,
                    "done": False,
                    "error": None,
                }
            return {
                "success": True,
                "status": "done",
                "run_state": run_state,
                "read_cache": read_cache,
                "results": [
                    {
                        "success": True,
                        "url": "/done",
                        "payload": {"summary": "ok"},
                        "output": "ok",
                        "error": None,
                        "done": True,
                        "request_feedback": False,
                    }
                ],
                "failed_call": None,
                "failed_result": None,
                "feedback": None,
                "done": True,
                "error": None,
            }

        for role, expect_table in (("review", False), ("implement", True)):
            captured_contexts.clear()
            read_calls["n"] = 0
            calls = [
                {"url": "/read", "payload": {"path": "a.py"}},
                {"url": "/request_feedback", "payload": {}},
            ]
            with patch.dict(
                os.environ,
                {
                    "AGENT_SUBAGENT_DEPTH": "1",
                    "AGENT_SUBAGENT_ROLE": role,
                    "AGENT_SUBAGENT_RUN_ID": "subagent_test",
                },
            ), patch.object(
                task_module,
                "build_prompt_v2",
                side_effect=fake_build_prompt_v2,
            ), patch.object(
                task_module,
                "_call_planner_llm",
                side_effect=[json.dumps(calls), json.dumps([{"url": "/done", "payload": {"summary": "ok"}}])],
            ), patch.object(
                task_module, "parse_api_plan", side_effect=lambda raw: {
                    "success": True,
                    "calls": json.loads(raw),
                    "error": None,
                }
            ), patch.object(
                task_module, "execute_api_plan", side_effect=fake_execute_api_plan
            ), patch.object(
                task_module, "refresh_read_cache", lambda cache: cache
            ), patch.object(
                opencode_registry,
                "maybe_preflight_opencode_role_models",
                lambda: None,
            ):
                result = task_module.run_task_v2(
                    "delegated task",
                    skip_task_rewrite=True,
                    max_iterations=4,
                    max_retries=3,
                )
            self.assertTrue(result["success"], result)
            self.assertEqual(len(captured_contexts), 2)
            self.assertNotIn("<code_table>", captured_contexts[0])
            if expect_table:
                self.assertIn("<code_table>", captured_contexts[1])
            else:
                self.assertNotIn("<code_table>", captured_contexts[1])

    def test_implement_child_skips_write_repair_llm_on_rejection(self):
        repair_calls = []

        def forbidden_repair(*args, **kwargs):
            repair_calls.append(args)
            raise AssertionError("subagents must not invoke the write-repair LLM")

        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "1", "AGENT_SUBAGENT_ROLE": "implement"},
        ), patch.object(
            api_module,
            "verify_write",
            return_value={"approved": False, "reason": "bad content"},
        ), patch.object(
            api_module, "repair_write_step", side_effect=forbidden_repair
        ):
            result = api_module.execute_api_call(
                call={"url": "/write", "payload": {"path": "a.py", "content": "x"}},
                run_state=api_module.RunState(task="t")
                if hasattr(api_module, "RunState")
                else None,
            )

        self.assertFalse(result["success"])
        self.assertEqual(repair_calls, [])
        self.assertIn("bad content", str(result.get("error")))

    def test_parent_write_rejection_still_uses_repair_llm(self):
        repair_calls = []

        def fake_repair(path, content, reason, modules_override=None):
            repair_calls.append(path)
            return {"success": True, "content": "fixed"}

        verify_results = [
            {"approved": False, "reason": "bad content"},
            {"approved": True, "content": "fixed", "content_hash": "h"},
        ]

        with patch.dict(
            os.environ,
            {"AGENT_SUBAGENT_DEPTH": "0"},
        ), patch.object(
            api_module, "verify_write", side_effect=verify_results
        ), patch.object(
            api_module, "repair_write_step", side_effect=fake_repair
        ), patch.object(
            api_module, "write_file", return_value=(True, "write ok")
        ), patch.object(
            api_module, "refresh_after_file_change", return_value={}
        ), patch.object(
            api_module, "queue_dependency_cascade", lambda *a, **k: None
        ):
            result = api_module.execute_api_call(
                call={"url": "/write", "payload": {"path": "a.py", "content": "x"}},
                run_state=None,
            )

        self.assertTrue(result["success"], result)
        self.assertEqual(repair_calls, ["a.py"])


if __name__ == "__main__":
    unittest.main()
