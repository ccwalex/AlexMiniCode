import json
import os
import sys


CODE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(CODE_DIR)
MODULES_DIR = os.path.join(CODE_DIR, "modules")

for _path in (CODE_DIR, MODULES_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)


import modules.run_task_v2 as rt2
import opencode_registry


def _shell_result(cmd, output):
    return {
        "success": True,
        "url": "/shell",
        "payload": {"cmd": cmd},
        "output": output,
        "error": None,
        "done": False,
        "conflict": False,
        "request_feedback": True,
    }


def _exec_result(status, results, run_state, read_cache):
    return {
        "success": status != "failed",
        "status": status,
        "run_state": run_state,
        "read_cache": read_cache,
        "results": results,
        "failed_call": None,
        "failed_result": None,
        "feedback": None,
        "done": status == "done",
        "conflict": False,
        "error": None,
    }


def main():
    saved_env = os.environ.pop("GEN2_SHELL_FEEDBACK_CONTEXT", None)

    original_rewrite_task = rt2.rewrite_task
    original_build_prompt_v2 = rt2.build_prompt_v2
    original_call_llm_role = rt2.call_llm_role
    original_execute_api_plan = rt2.execute_api_plan
    original_execute_debug_v2 = rt2.execute_debug_v2
    original_append_run = rt2.append_run
    original_preflight = opencode_registry.maybe_preflight_opencode_role_models

    prompts = []
    seen_outputs = []
    plans = [
        [{"url": "/request_feedback", "payload": {}}],
        [{"url": "/request_feedback", "payload": {}}],
        [{"url": "/done", "payload": {"summary": "ok"}}],
    ]
    exec_results = [
        _exec_result(
            "request_feedback",
            [_shell_result("echo round-1", "OUTPUT-R1")],
            None,
            {},
        ),
        _exec_result(
            "request_feedback",
            [_shell_result("echo round-2", "OUTPUT-R2")],
            None,
            {},
        ),
        _exec_result("done", [], None, {}),
    ]
    counters = {"plan": 0, "exec": 0}

    def fake_rewrite_task(*args, **kwargs):
        return {
            "success": True,
            "rewritten_task": "feedback turnover smoke task",
            "error": None,
        }

    def fake_build_prompt_v2(
        task,
        context="",
        scratchpad_content="",
        iteration=None,
        file_context="",
        module_registry="",
        execution_notes="",
        read_cache=None,
    ):
        prompts.append(
            {
                "iteration": iteration,
                "context": context,
                "execution_notes": execution_notes,
                "scratchpad": scratchpad_content,
            }
        )
        return "system", "user"

    def fake_call_llm_role(*args, **kwargs):
        plan = plans[counters["plan"]]
        counters["plan"] += 1
        return json.dumps(plan)

    def fake_execute_api_plan(
        calls,
        run_state=None,
        read_cache=None,
        shell_instruction_prompt="",
        **kwargs,
    ):
        result = exec_results[counters["exec"]]
        counters["exec"] += 1
        result["run_state"] = run_state
        result["read_cache"] = read_cache if read_cache is not None else {}
        seen_outputs.append(
            [str(r.get("output") or "") for r in result["results"] if r.get("url") == "/shell"]
        )
        return result

    def fake_execute_debug_v2(*args, **kwargs):
        raise AssertionError("execute_debug_v2 should not run in the turnover test")

    def fake_append_run(task, output):
        pass

    rt2.rewrite_task = fake_rewrite_task
    rt2.build_prompt_v2 = fake_build_prompt_v2
    rt2.call_llm_role = fake_call_llm_role
    rt2.execute_api_plan = fake_execute_api_plan
    rt2.execute_debug_v2 = fake_execute_debug_v2
    rt2.append_run = fake_append_run
    opencode_registry.maybe_preflight_opencode_role_models = lambda: None

    try:
        result = rt2.run_task_v2(
            "feedback turnover smoke task",
            max_tokens=128,
            model="nova",
            effort="l",
            shell_instruction_prompt="no shell needed",
            max_iterations=6,
            max_feedback_loops=5,
            max_retries=3,
        )

        assert result["success"] is True, result
        assert result["status"] == "done", result
        assert counters["exec"] == 3, counters
        assert len(prompts) == 3, len(prompts)

        # Round 2 sees round 1's fresh shell output.
        assert "OUTPUT-R1" in prompts[1]["context"], prompts[1]["context"]
        # Round 3 sees round 2's fresh shell output...
        assert "OUTPUT-R2" in prompts[2]["context"], prompts[2]["context"]
        # ...and round 1's output was removed at the next round.
        assert "OUTPUT-R1" not in prompts[2]["context"], prompts[2]["context"]
        assert "OUTPUT-R1" not in prompts[2]["execution_notes"], prompts[2]

        print("TEST_FEEDBACK_TURNOVER PASSED")

    finally:
        rt2.rewrite_task = original_rewrite_task
        rt2.build_prompt_v2 = original_build_prompt_v2
        rt2.call_llm_role = original_call_llm_role
        rt2.execute_api_plan = original_execute_api_plan
        rt2.execute_debug_v2 = original_execute_debug_v2
        rt2.append_run = original_append_run
        opencode_registry.maybe_preflight_opencode_role_models = original_preflight
        if saved_env is not None:
            os.environ["GEN2_SHELL_FEEDBACK_CONTEXT"] = saved_env
        else:
            os.environ.pop("GEN2_SHELL_FEEDBACK_CONTEXT", None)


if __name__ == "__main__":
    main()
