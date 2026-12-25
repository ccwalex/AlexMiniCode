MODULE_METADATA = {
    "name": "run_task_v2",
    "type": "function",
    "description": "Run the Gen2 planner-executor loop using compact API calls, structured feedback continuation, and Gen2 debug repair.",
    "functions": [
        {
            "name": "run_task_v2",
            "inputs": {
                "task": "str current user task",
                "max_tokens": "int or None planner max token budget",
                "model": "str or None model selector",
                "effort": "str or None effort selector l/m/h or low/medium/high",
                "llm_source": "str or None opencode or cursor",
                "job_id": "str or None job id for OpenCode session scoping",
                "cursor_params": "list or None Cursor model parameters",
                "shell_instruction_prompt": "str shell permission/safety instructions",
                "max_iterations": "int or None",
                "max_feedback_loops": "int or None",
                "max_retries": "int or None",
                "role_overrides": "dict or None per-job LLM role overrides",
                "job_continuity": "dict or None prior-job continuity config from submit",
            },
            "outputs": "dict with success bool, status, RunState, read_cache, outputs, and reason"
        }
    ]
}

import json
import os
import time

from cfg import CFG
from ensure_memory_files import ensure_memory_files
from build_prompt_v2 import build_prompt_v2
from memory_inspection_mode import build_memory_inspection_prompts
from call_llm import call_llm_role
from parse_api_plan import parse_api_plan
from structured_llm_retry import call_llm_role_with_parse_retry
from execute_api_plan import execute_api_plan
from conflict import conflict_message, is_conflict_failure
from execute_debug_v2 import execute_debug_v2
from extract_task_context import (
    extract_task_context,
    extract_module_registry_block,
    task_without_attached_context,
)
from render_file_context import refresh_read_cache, render_file_context
from build_feedback_context import (
    append_bounded,
    compact_calls_for_note,
    format_completed_batch_note,
    merge_execution_turn_feedback,
    shell_feedback_context_enabled,
)
from job_restart import persist_rewritten_task_from_env
from job_continuity import (
    build_prior_job_continuity_block,
    continuity_scratchpad_seed,
    load_source_job_artifacts,
    normalize_job_continuity_config,
)
from plugins.background_context_plugin import rewrite_task
from scratchpad import Scratchpad
from run_state import RunState
from append_run import append_run
from preview import preview
from model_config import get_role_config, job_llm_config_scope, normalize_llm_source, role_override_scope
from opencode_session import opencode_job_scope, opencode_session_scope, session_for


def normalize_effort(effort):
    if effort is None:
        effort = getattr(CFG, "DEFAULT_EFFORT", "medium")

    if effort == "l":
        return "low"

    if effort == "m":
        return "medium"

    if effort == "h":
        return "high"

    if effort in ["low", "medium", "high"]:
        return effort

    return "medium"


def _cfg_int(name, fallback):
    value = getattr(CFG, name, fallback)
    try:
        return int(value)
    except Exception:
        return fallback


def _add_error(run_state, stage, error, context=None):
    if run_state is not None and hasattr(run_state, "add_error"):
        try:
            run_state.add_error(stage=stage, error=error, context=context)
        except Exception:
            pass


def _mark_completed(run_state, success):
    if run_state is not None and hasattr(run_state, "mark_completed"):
        try:
            run_state.mark_completed(success=success)
        except Exception:
            pass


def _append_run_safe(task, output):
    try:
        append_run(task, output)
    except Exception:
        pass


def _append_bounded(current, addition, max_chars=60000):
    return append_bounded(current, addition, max_chars=max_chars)


def _done_summary(execution_result):
    for result in reversed(execution_result.get("results") or []):
        if isinstance(result, dict) and result.get("url") == "/done":
            return str(result.get("output") or "").strip()
    return ""


def _subagent_depth():
    try:
        return max(0, int(os.environ.get("AGENT_SUBAGENT_DEPTH", "0") or 0))
    except Exception:
        return 0


def _format_subagent_failure_feedback(failed_call, failed_result, execution_result=None):
    parts = []
    error = ""
    if isinstance(execution_result, dict):
        error = str(execution_result.get("error") or "").strip()
    if not error and isinstance(failed_result, dict):
        error = str(failed_result.get("error") or "").strip()
    if error:
        parts.append(f"error: {error}")
    if isinstance(failed_call, dict):
        url = str(failed_call.get("url") or "").strip()
        if url:
            parts.append(f"failed_call: {preview(failed_call, 1500)}")
    if isinstance(failed_result, dict) and failed_result.get("output") is not None:
        parts.append(f"failed_output: {preview(failed_result.get('output'), 2000)}")
    return "\n".join(parts) if parts else "Subagent execution failed."


def _format_debug_remarks(debug_result, max_output_chars=8000):
    if not isinstance(debug_result, dict):
        return ""

    reason = str(debug_result.get("reason") or "").strip()
    status = str(debug_result.get("status") or "").strip()
    debug_outputs = str(debug_result.get("outputs") or "").strip()

    if len(debug_outputs) > max_output_chars:
        debug_outputs = debug_outputs[-max_output_chars:]
        debug_outputs = f"[TRUNCATED]\n{debug_outputs}"

    return f"""
<debug_repair_context>
<status>{status or "debug_repaired"}</status>
<reason>{reason or "Debug repair succeeded."}</reason>
<debug_outputs>
{debug_outputs or "(no debug outputs captured)"}
</debug_outputs>
</debug_repair_context>
"""


def _split_main_plan_after_failure(calls, execution_result):
    """
    Split a failed main-plan execution into completed, failed, and remaining calls.

    Returns (failed_index, completed_calls, remaining_calls).
    failed_index is -1 when no results were recorded.
    """
    calls = calls or []
    results = execution_result.get("results") or []
    if not results:
        return -1, [], list(calls)

    failed_index = len(results) - 1
    return failed_index, calls[:failed_index], calls[failed_index + 1:]


def _calls_consumed_by_execution(calls, execution_result):
    results = execution_result.get("results") or []
    if not results:
        return 0
    return min(len(results), len(calls or []))


def _subagent_depth():
    try:
        return max(0, int(os.environ.get("AGENT_SUBAGENT_DEPTH", "0") or 0))
    except Exception:
        return 0


def _planner_session_id(iteration=None, memory_inspection=False):
    if memory_inspection:
        it = iteration if iteration is not None else 0
        return session_for("planner", "memory-inspection", f"iter-{it}")
    if _subagent_depth() >= 1:
        role = str(os.environ.get("AGENT_SUBAGENT_ROLE") or "review").strip().lower()
        run_id = str(os.environ.get("AGENT_SUBAGENT_RUN_ID") or "").strip()
        if run_id:
            return session_for("subagent", role, run_id)
    return session_for("planner")


def _format_llm_memory_turn_note(execution_result):
    """Note successful in-turn memory mutations; next loop rebuilds <llm_memory_list> from disk."""
    results = execution_result.get("results") if isinstance(execution_result, dict) else None
    if not isinstance(results, list):
        return ""
    lines = []
    for entry in results:
        if not isinstance(entry, dict) or not entry.get("success"):
            continue
        url = entry.get("url")
        output = entry.get("output")
        if url == "/drop_memory" and isinstance(output, dict):
            dropped = output.get("dropped") or []
            idxs = [str(d.get("index")) for d in dropped if isinstance(d, dict)]
            if idxs:
                lines.append(f"dropped indices: {', '.join(idxs)}")
        elif url == "/write_llm_memory" and isinstance(output, dict):
            idx = output.get("index")
            issue = (output.get("item") or {}).get("issue", "")
            if idx is not None:
                lines.append(f"appended index {idx}: {issue}")
    if not lines:
        return ""
    return (
        "<llm_memory_turn_delta>\n"
        "Applied this turn (next <llm_memory_list> is reloaded from disk):\n"
        + "\n".join(f"- {line}" for line in lines)
        + "\n</llm_memory_turn_delta>"
    )


def _call_planner_llm(
    system_prompt,
    user_prompt,
    max_tokens,
    model,
    effort,
    llm_source=None,
    cursor_params=None,
    iteration=None,
    memory_inspection=False,
):
    messages = [
        {
            "role": "system",
            "content": system_prompt,
        },
        {
            "role": "user",
            "content": user_prompt,
        },
    ]

    parse_state = {"error": "invalid API plan"}

    def _planner_parse_valid(raw):
        parsed = parse_api_plan(raw)
        if parsed.get("success") and parsed.get("calls"):
            return True
        parse_state["error"] = str(parsed.get("error") or "invalid API plan")
        return False

    with opencode_session_scope(_planner_session_id(iteration, memory_inspection)):
        return call_llm_role_with_parse_retry(
            role="main_planner",
            messages=messages,
            is_valid=_planner_parse_valid,
            failure_note_builder=lambda _raw: parse_state["error"],
            parse_fallback_kind="execution",
            llm_call=call_llm_role,
            max_tokens=max_tokens,
            thinking=effort,
            model=model,
            source=llm_source,
            cursor_params=cursor_params,
            timeout=None,
            session_id=_planner_session_id(iteration, memory_inspection),
        )
    

def run_task_v2(
    task,
    max_tokens=None,
    model=None,
    effort=None,
    llm_source=None,
    cursor_params=None,
    shell_instruction_prompt="",
    max_iterations=None,
    max_feedback_loops=None,
    max_retries=None,
    role_overrides=None,
    skip_task_rewrite=False,
    job_id=None,
    job_mode="execution",
    inspection_notes="",
    job_continuity=None,
):
    with role_override_scope(role_overrides):
        with opencode_job_scope(job_id):
            planner_cfg = get_role_config("main_planner")
            resolved_source = (
                normalize_llm_source(llm_source)
                or normalize_llm_source(planner_cfg.get("source"))
                or "opencode"
            )
            resolved_model = str(model or planner_cfg.get("model") or "").strip()
            with job_llm_config_scope(
                llm_source=resolved_source,
                model=resolved_model,
                cursor_params=cursor_params,
            ):
                return _run_task_v2(
                    task,
                    max_tokens=max_tokens,
                    model=model,
                    effort=effort,
                    llm_source=llm_source,
                    cursor_params=cursor_params,
                    shell_instruction_prompt=shell_instruction_prompt,
                    max_iterations=max_iterations,
                    max_feedback_loops=max_feedback_loops,
                    max_retries=max_retries,
                    skip_task_rewrite=skip_task_rewrite,
                    job_id=job_id,
                    job_mode=job_mode,
                    inspection_notes=inspection_notes,
                    job_continuity=job_continuity,
                )


def _run_task_v2(
    task,
    max_tokens=None,
    model=None,
    effort=None,
    llm_source=None,
    cursor_params=None,
    shell_instruction_prompt="",
    max_iterations=None,
    max_feedback_loops=None,
    max_retries=None,
    skip_task_rewrite=False,
    job_id=None,
    job_mode="execution",
    inspection_notes="",
    job_continuity=None,
):
    job_mode = str(job_mode or "execution").strip() or "execution"
    memory_inspection = job_mode == "memory_inspection"
    planner_cfg = get_role_config("main_planner")

    if max_tokens is None:
        max_tokens = planner_cfg["max_tokens"]

    if model is None:
        model = planner_cfg["model"]

    if llm_source is None:
        llm_source = planner_cfg.get("source")

    if cursor_params is None:
        cursor_params = planner_cfg.get("cursor_params")

    effort = normalize_effort(effort if effort is not None else planner_cfg["effort"])

    if max_iterations is None:
        max_iterations = _cfg_int("MAX_ITERATIONS", 20)

    if max_feedback_loops is None:
        max_feedback_loops = _cfg_int("MAX_FEEDBACK_LOOPS", 20)

    if max_retries is None:
        max_retries = _cfg_int("MAX_RETRIES", 3)

    print(f"\n=== GEN2 TASK: {task} ===\n")
    print(f"max_tokens={max_tokens}")
    print(f"model={model}")
    print(f"llm_source={llm_source}")
    print(f"effort={effort}")
    print(f"max_iterations={max_iterations}")
    print(f"max_feedback_loops={max_feedback_loops}")
    print(f"max_retries={max_retries}")

    if _subagent_depth() < 1:
        ensure_memory_files()

        from opencode_registry import maybe_preflight_opencode_role_models

        maybe_preflight_opencode_role_models()

    # Review subagents never get block tables: the seeded context omits them,
    # so the child loop must too; implement subagents keep them for /edit ids.
    child_include_code_tables = True
    if _subagent_depth() >= 1:
        child_role = str(os.environ.get("AGENT_SUBAGENT_ROLE") or "review").strip().lower()
        child_include_code_tables = child_role not in ("review", "explore")

    run_state = RunState(task=task)
    read_cache = {}
    attached_paths = []
    attached_code_tables = {}
    
    if extract_task_context is not None:
        try:
            extracted_context = extract_task_context(task)
    
            read_cache.update(extracted_context.get("read_cache", {}))
            attached_paths = extracted_context.get("attached_paths", [])
            attached_code_tables = extracted_context.get("code_tables", {})
    
            if attached_paths:
                print("\n[Attached Files Parsed]")
                for path in attached_paths:
                    print(f"- {path}")
    
        except Exception as e:
            _add_error(
                run_state,
                "extract_task_context",
                str(e),
                context=None,
            )
    
    shell_context = ""
    execution_notes = ""
    outputs = ""
    block_table_cache = {}
    main_scratchpad = Scratchpad(name="main")
    continuity_cfg = normalize_job_continuity_config(job_continuity)
    prior_job_continuity_block = ""
    if continuity_cfg:
        from pathlib import Path

        source_id = continuity_cfg.get("source_job_id") or ""
        job_root = os.environ.get("GEN2_JOB_DIR", "").strip()
        source_dir = None
        if job_root:
            parent = Path(job_root).resolve().parent
            candidate = (parent / source_id).resolve()
            try:
                if candidate.is_dir() and parent in candidate.parents:
                    source_dir = candidate
            except Exception:
                source_dir = None
        if source_dir is not None:
            try:
                artifacts = load_source_job_artifacts(source_dir)
                include = continuity_cfg.get("include") or {}
                if include.get("scratchpad"):
                    seed = continuity_scratchpad_seed(
                        artifacts.get("scratchpad") or "",
                        source_id,
                    )
                    if seed:
                        main_scratchpad.set(seed)
                prior_job_continuity_block = build_prior_job_continuity_block(
                    artifacts,
                    include,
                    source_id,
                )
                if prior_job_continuity_block:
                    print(f"\n[Job Continuity] source={source_id} include={include}")
            except Exception as e:
                _add_error(
                    run_state,
                    "job_continuity",
                    str(e),
                    context=continuity_cfg,
                )
    original_task = task
    module_registry_block = extract_module_registry_block(task)
    task_for_rewrite = task_without_attached_context(task) or task

    if skip_task_rewrite or memory_inspection:
        task = task_for_rewrite
        print("\n[Rewritten Task]")
        if memory_inspection:
            print("(memory_inspection job; task rewrite skipped)")
        else:
            print("(reused from previous job run; task rewrite skipped)")
        print(task[:4000] if task else "(empty)")
    else:
        try:
            rewrite_result = rewrite_task(
                task=task_for_rewrite,
                model=model,
                llm_source=llm_source,
                cursor_params=cursor_params,
            )

            if isinstance(rewrite_result, dict) and rewrite_result.get("success"):
                rewritten = str(rewrite_result.get("rewritten_task") or "").strip()
                if rewritten:
                    task = rewritten
                print("\n[Rewritten Task]")
                print(task[:4000] if task else "(empty)")
                if rewrite_result.get("skipped"):
                    print("(task rewrite skipped; using original task)")
            else:
                reason = rewrite_result.get("error", "task rewrite failed") if isinstance(rewrite_result, dict) else "task rewrite failed"
                print(f"\n[Task Rewrite Warning] {reason}")
                print("(continuing with original task text, without duplicated attached context)")
                task = task_for_rewrite
                _add_error(run_state, "task_rewrite_plugin", reason, context=rewrite_result)
        except Exception as e:
            reason = f"task rewrite plugin failed: {e}"
            print(f"\n[Task Rewrite Warning] {reason}")
            print("(continuing with original task text, without duplicated attached context)")
            task = task_for_rewrite
            _add_error(run_state, "task_rewrite_plugin", reason)

    # Keep original task available for diagnostics without changing planner input.
    run_state.original_task = original_task
    run_state.rewritten_task = task
    persist_rewritten_task_from_env(task)

    iteration = 0
    feedback_loops = 0
    retries = 0

    while True:
        if iteration >= max_iterations:
            reason = "max iterations reached"
            print(f"\n{reason}")
            _add_error(run_state, "run_task_v2", reason)
            _mark_completed(run_state, False)

            return {
                "success": False,
                "status": "max_iterations",
                "run_state": run_state,
                "read_cache": read_cache,
                "outputs": outputs,
                "reason": reason,
            }

        # Allow the planner to consume the result of the final permitted
        # feedback-producing call. Fail only if another feedback turn exceeded
        # the configured allowance.
        if feedback_loops > max_feedback_loops:
            reason = "max feedback loops reached"
            print(f"\n{reason}")
            _add_error(run_state, "run_task_v2", reason)
            _mark_completed(run_state, False)

            return {
                "success": False,
                "status": "max_feedback_loops",
                "run_state": run_state,
                "read_cache": read_cache,
                "outputs": outputs,
                "reason": reason,
            }

        if retries >= max_retries:
            reason = "max retries reached"
            print(f"\n{reason}")
            _add_error(run_state, "run_task_v2", reason)
            _mark_completed(run_state, False)

            return {
                "success": False,
                "status": "max_retries",
                "run_state": run_state,
                "read_cache": read_cache,
                "outputs": outputs,
                "reason": reason,
            }

        iteration += 1

        print(f"\n[Gen2 Iteration {iteration}]")

        if iteration > 1:
            refresh_read_cache(read_cache)

        try:
            merged_file_context = render_file_context(
                read_cache,
                code_tables=attached_code_tables,
                path_order=attached_paths,
                table_cache=block_table_cache,
                include_code_tables=child_include_code_tables,
            )
            if memory_inspection:
                system_prompt, user_prompt = build_memory_inspection_prompts(
                    task,
                    shell_context,
                    main_scratchpad.read(),
                    iteration=iteration,
                    file_context=merged_file_context,
                    execution_notes=execution_notes,
                    user_notes=inspection_notes,
                )
            else:
                system_prompt, user_prompt = build_prompt_v2(
                    task,
                    shell_context,
                    main_scratchpad.read(),
                    iteration=iteration,
                    file_context=merged_file_context,
                    module_registry=module_registry_block,
                    execution_notes=execution_notes,
                    prior_job_continuity=(
                        prior_job_continuity_block if iteration == 1 else ""
                    ),
                )
        except Exception as e:
            reason = f"build_prompt_v2 failed: {str(e)}"
            print(reason)
            _add_error(run_state, "build_prompt_v2", reason)
            retries += 1
            continue

        try:
            print(f"[Gen2 Planner] iteration={iteration} calling LLM...", flush=True)
            planner_started = time.time()
            raw = _call_planner_llm(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_tokens=max_tokens,
                model=model,
                effort=effort,
                llm_source=llm_source,
                cursor_params=cursor_params,
                iteration=iteration,
                memory_inspection=memory_inspection,
            )
            print(
                f"[Gen2 Planner] iteration={iteration} LLM returned in "
                f"{time.time() - planner_started:.1f}s",
                flush=True,
            )
        except Exception as e:
            reason = f"planner LLM call failed: {str(e)}"
            print(reason)
            _add_error(run_state, "call_llm", reason)
            retries += 1
            continue

        print("\n[Gen2 Planner Output]")
        try:
            print(preview(raw))
        except Exception:
            print(str(raw)[:2000])

        parsed = parse_api_plan(raw)

        if not parsed.get("success"):
            reason = parsed.get("error", "parse_api_plan failed")
            print(f"\nParse failed: {reason}")

            _add_error(
                run_state,
                "parse_api_plan",
                reason,
                context={"raw": str(raw)[:4000]},
            )

            execution_notes = _append_bounded(execution_notes, f"""
<planner_parse_error>
{reason}
</planner_parse_error>
""")

            retries += 1
            continue

        # One-round feedback turnover: this prompt's shell outputs and action
        # notes have now been consumed by the planner, which can persist them
        # via /scratchpad in the plan it just returned. Drop them here so only
        # feedback produced by this round's execution reaches the next prompt.
        if shell_context or execution_notes:
            print(
                "[Gen2 Feedback Turnover] planner consumed prior shell/notes context; "
                "dropping it for the next round"
            )
        shell_context = ""
        execution_notes = ""

        calls = parsed.get("calls", [])

        print("\n[Gen2 API Calls]")
        for i, call in enumerate(calls):
            print(f"{i}: {call}")

        execution_result = execute_api_plan(
            calls=calls,
            run_state=run_state,
            read_cache=read_cache,
            shell_instruction_prompt=shell_instruction_prompt,
            scratchpad=main_scratchpad,
            mark_task_done=False,
            batch_id=f"iter-{iteration}-main",
            iteration=iteration,
            batch_kind="main",
        )
        read_cache = execution_result.get("read_cache", read_cache)

        if memory_inspection:
            delta_note = _format_llm_memory_turn_note(execution_result)
            if delta_note:
                execution_notes = _append_bounded(execution_notes, delta_note)

        status = execution_result.get("status")
        outputs += f"\n[execute_api_plan status={status}]\n"
        outputs += json.dumps(
            {
                "success": execution_result.get("success"),
                "status": execution_result.get("status"),
                "done": execution_result.get("done"),
                "error": execution_result.get("error"),
            },
            indent=2,
            ensure_ascii=False,
        )
        outputs += "\n"

        shell_context, execution_notes = merge_execution_turn_feedback(
            execution_result,
            run_state=run_state,
            shell_context=shell_context,
            execution_notes=execution_notes,
        )
        run_state.scratchpad_snapshot = main_scratchpad.read()

        if status == "request_feedback":
            feedback_loops += 1
            print("\n[Request Feedback Triggered]")
            print(f"[file_context paths] {list(read_cache.keys())}")
            continue

        if status == "done":
            reason = f"Gen2 task completed with status: {status}"
            print(f"\n{reason}")

            _mark_completed(run_state, True)
            _append_run_safe(task, outputs)

            return {
                "success": True,
                "status": status,
                "run_state": run_state,
                "read_cache": read_cache,
                "outputs": outputs,
                "reason": reason,
                "summary": _done_summary(execution_result),
            }

        if status == "completed":
            if shell_feedback_context_enabled():
                execution_notes = _append_bounded(
                    execution_notes,
                    format_completed_batch_note(calls),
                )
            print("\n[Main Loop] API batch completed without /done; requesting another planner turn")
            continue

        if status == "failed" and is_conflict_failure(
            call=execution_result.get("failed_call"),
            result=execution_result.get("failed_result"),
            execution_result=execution_result,
        ):
            conflict_output = execution_result.get("conflict_output")
            if conflict_output is None and isinstance(execution_result.get("failed_result"), dict):
                conflict_output = execution_result["failed_result"].get("output")
            conflict_text = conflict_message(
                call=execution_result.get("failed_call"),
                result=execution_result.get("failed_result"),
                execution_result=execution_result,
            )

            reason = f"Gen2 task failed due to conflict: {conflict_text}"
            print(f"\n{reason}")

            _mark_completed(run_state, False)
            _append_run_safe(task, outputs)

            return {
                "success": False,
                "status": "failed",
                "run_state": run_state,
                "read_cache": read_cache,
                "outputs": outputs,
                "reason": reason,
                "conflict": True,
                "conflict_output": conflict_output,
            }

        if status == "failed":
            failed_call = execution_result.get("failed_call")
            failed_result = execution_result.get("failed_result")

            if _subagent_depth() >= 1:
                feedback = _format_subagent_failure_feedback(
                    failed_call,
                    failed_result,
                    execution_result,
                )
                error = str(execution_result.get("error") or "").strip()
                if not error and isinstance(failed_result, dict):
                    error = str(failed_result.get("error") or "").strip()
                reason = f"Subagent execution failed: {error or 'API call failed'}"
                print("\n[Subagent] Skipping in-process debug; returning failure for peer repair")
                print(f"[Subagent] {reason}")

                _add_error(
                    run_state,
                    "subagent_execution_failure",
                    reason,
                    context={
                        "failed_call": failed_call,
                        "failed_result": failed_result,
                    },
                )
                _mark_completed(run_state, False)
                _append_run_safe(task, outputs)

                return {
                    "success": False,
                    "status": "failed",
                    "run_state": run_state,
                    "read_cache": read_cache,
                    "outputs": outputs,
                    "reason": reason,
                    "summary": feedback,
                }

            active_calls = calls
            active_execution = execution_result
            debug_cycle = 0
            max_debug_cycles = _cfg_int("MAX_DEBUG_CYCLES", 3)

            while True:
                debug_cycle += 1
                if debug_cycle > max_debug_cycles:
                    reason = f"maximum debug/resume cycles reached ({max_debug_cycles})"
                    print(f"\n[Main Loop] {reason}")
                    execution_notes = _append_bounded(
                        execution_notes,
                        "<debug_cycle_limit>\n"
                        f"{reason}\n"
                        f"<active_calls>{json.dumps(active_calls, ensure_ascii=False)}</active_calls>\n"
                        "</debug_cycle_limit>",
                    )
                    _add_error(run_state, "debug_cycle_limit", reason, context={"active_calls": active_calls})
                    retries += 1
                    break

                failed_call = active_execution.get("failed_call")
                failed_result = active_execution.get("failed_result")

                print("\n" + "=" * 72)
                print(f"[Main Loop] Planned execution failed — invoking debug repair (cycle {debug_cycle})")
                print("[Main Loop] Structured Retry only fixes malformed planner JSON before execution.")
                print("[Main Loop] Debug Loop repairs runtime failures from executed API steps.")
                print(f"[Main Loop] failed_call={preview(failed_call, 1500)}")
                print(f"[Main Loop] failed_result={preview(failed_result, 1500)}")

                failed_index, completed_calls, remaining_calls = _split_main_plan_after_failure(
                    active_calls,
                    active_execution,
                )

                debug_result = execute_debug_v2(
                    task=task,
                    failed_call=failed_call,
                    failed_result=failed_result,
                    run_state=run_state,
                    read_cache=read_cache,
                    shell_instruction_prompt=shell_instruction_prompt,
                    max_tokens=max_tokens,
                    model=model,
                    effort=effort,
                    llm_source=llm_source,
                    cursor_params=cursor_params,
                    max_debug_iterations=None,
                    main_scratchpad=main_scratchpad,
                    main_plan_calls=active_calls,
                    failed_main_plan_index=failed_index,
                    completed_main_plan_calls=completed_calls,
                    remaining_main_plan_calls=remaining_calls,
                    module_registry=module_registry_block,
                    code_tables=attached_code_tables,
                    attached_paths=attached_paths,
                    main_iteration=iteration,
                    block_table_cache=block_table_cache,
                )

                outputs += "\n[execute_debug_v2]\n"
                outputs += json.dumps(
                    {
                        "success": debug_result.get("success") if isinstance(debug_result, dict) else False,
                        "status": debug_result.get("status") if isinstance(debug_result, dict) else "failed",
                        "reason": debug_result.get("reason") if isinstance(debug_result, dict) else "no debug result",
                    },
                    indent=2,
                    ensure_ascii=False,
                )
                outputs += "\n"

                if isinstance(debug_result, dict):
                    run_state = debug_result.get("run_state", run_state)
                    read_cache = debug_result.get("read_cache", read_cache)
                    debug_shell_feedback = str(debug_result.get("shell_feedback") or "").strip()
                    if debug_shell_feedback and shell_feedback_context_enabled():
                        shell_context = _append_bounded(shell_context, debug_shell_feedback)

                if isinstance(debug_result, dict) and debug_result.get("conflict"):
                    reason = debug_result.get("reason", "Debug terminated via /conflict")
                    print(f"\n{reason}")

                    _mark_completed(run_state, False)
                    _append_run_safe(task, outputs)

                    return {
                        "success": False,
                        "status": "failed",
                        "run_state": run_state,
                        "read_cache": read_cache,
                        "outputs": outputs,
                        "reason": reason,
                        "conflict": True,
                        "conflict_output": debug_result.get("conflict_output"),
                    }

                if not (isinstance(debug_result, dict) and debug_result.get("success")):
                    reason = (
                        debug_result.get("reason", "debug failed")
                        if isinstance(debug_result, dict)
                        else "debug returned no result"
                    )

                    print(f"\n[Main Loop] Debug repair failed (cycle {debug_cycle}): {reason}")

                    _add_error(
                        run_state,
                        "execute_debug_v2",
                        reason,
                        context={
                            "failed_call": failed_call,
                            "failed_result": failed_result,
                        },
                    )

                    last_debug_turn = ""
                    if isinstance(debug_result, dict):
                        last_debug_turn = str(
                            debug_result.get("last_debug_turn_note") or ""
                        ).strip()

                    execution_notes = _append_bounded(execution_notes, f"""
<debug_failure>
{reason}
<completed_main_plan_calls>
{json.dumps(compact_calls_for_note(completed_calls), ensure_ascii=False)}
</completed_main_plan_calls>
<remaining_main_plan_calls>
{json.dumps(compact_calls_for_note(remaining_calls), ensure_ascii=False)}
</remaining_main_plan_calls>
{last_debug_turn}
</debug_failure>
""")

                    retries += 1
                    break

                if shell_feedback_context_enabled():
                    execution_notes = _append_bounded(
                        execution_notes,
                        _format_debug_remarks(debug_result),
                    )

                if not remaining_calls:
                    execution_notes = _append_bounded(
                        execution_notes,
                        "<debug_repaired_no_remaining_calls>\n"
                        "The failed step was repaired, but the main task has not emitted /done. "
                        "Review task completion and emit /done only if all requirements are satisfied.\n"
                        "</debug_repaired_no_remaining_calls>",
                    )
                    print(
                        f"\n[Main Loop] Debug repair succeeded (cycle {debug_cycle}); "
                        "no remaining calls, returning to planner for explicit completion"
                    )
                    break

                print(f"\n[Main Loop] Debug repair succeeded (cycle {debug_cycle}); resuming {len(remaining_calls)} remaining main-plan step(s)")
                for j, call in enumerate(remaining_calls):
                    print(f"  resume {j}: {call}")

                pending_resume_calls = list(remaining_calls)
                resume_result = None
                resume_status = None
                resume_needs_replan = False
                resume_batch = 0

                while pending_resume_calls:
                    resume_batch += 1
                    resume_result = execute_api_plan(
                        calls=pending_resume_calls,
                        run_state=run_state,
                        read_cache=read_cache,
                        shell_instruction_prompt=shell_instruction_prompt,
                        scratchpad=main_scratchpad,
                        mark_task_done=False,
                        batch_id=f"iter-{iteration}-resume-{resume_batch}",
                        iteration=iteration,
                        batch_kind="resume",
                    )
                    read_cache = resume_result.get("read_cache", read_cache)

                    resume_status = resume_result.get("status")
                    outputs += f"\n[execute_api_plan resume status={resume_status}]\n"
                    outputs += json.dumps(
                        {
                            "success": resume_result.get("success"),
                            "status": resume_result.get("status"),
                            "done": resume_result.get("done"),
                            "error": resume_result.get("error"),
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                    outputs += "\n"

                    if resume_status == "request_feedback":
                        shell_context, execution_notes = merge_execution_turn_feedback(
                            resume_result,
                            run_state=run_state,
                            shell_context=shell_context,
                            execution_notes=execution_notes,
                        )

                        consumed = _calls_consumed_by_execution(
                            pending_resume_calls,
                            resume_result,
                        )
                        pending_resume_calls = pending_resume_calls[consumed:]
                        feedback_loops += 1

                        if pending_resume_calls:
                            print(
                                f"\n[Main Loop] Request feedback during resume; "
                                f"continuing {len(pending_resume_calls)} remaining step(s) without replanning"
                            )
                            continue

                        print("\n[Request Feedback Triggered After Debug Resume]")
                        break

                    if resume_status == "done":
                        reason = f"Gen2 task completed after debug repair and plan resume: {resume_status}"
                        print(f"\n{reason}")

                        _mark_completed(run_state, True)
                        _append_run_safe(task, outputs)

                        return {
                            "success": True,
                            "status": resume_status,
                            "run_state": run_state,
                            "read_cache": read_cache,
                            "outputs": outputs,
                            "reason": reason,
                            "summary": _done_summary(resume_result),
                        }

                    if resume_status == "completed":
                        shell_context, execution_notes = merge_execution_turn_feedback(
                            resume_result,
                            run_state=run_state,
                            shell_context=shell_context,
                            execution_notes=execution_notes,
                        )
                        if shell_feedback_context_enabled():
                            execution_notes = _append_bounded(
                                execution_notes,
                                format_completed_batch_note(
                                    pending_resume_calls,
                                    tag="completed_resume_batch",
                                    guidance=(
                                        "All resumed calls executed, but no /done call was reached. "
                                        "Do not repeat these successful calls. Continue with a planner turn "
                                        "for explicit task completion."
                                    ),
                                ),
                            )
                        print(
                            "\n[Main Loop] Resumed batch completed without /done; "
                            "returning to planner"
                        )
                        resume_needs_replan = True
                        break

                    if resume_status == "failed" and resume_result.get("conflict"):
                        conflict_output = resume_result.get("conflict_output")
                        conflict_text = resume_result.get("error") or "Task terminated via /conflict"
                        if isinstance(conflict_output, dict):
                            conflict_text = str(conflict_output.get("conflict") or conflict_text)

                        reason = f"Gen2 task failed due to conflict after debug resume: {conflict_text}"
                        print(f"\n{reason}")

                        _mark_completed(run_state, False)
                        _append_run_safe(task, outputs)

                        return {
                            "success": False,
                            "status": "failed",
                            "run_state": run_state,
                            "read_cache": read_cache,
                            "outputs": outputs,
                            "reason": reason,
                            "conflict": True,
                            "conflict_output": conflict_output,
                        }

                    if resume_status == "failed":
                        print(
                            f"\n[Main Loop] Resume failed after debug cycle {debug_cycle}; "
                            "starting another debug repair for the new failure"
                        )
                        active_calls = pending_resume_calls
                        active_execution = resume_result
                        break

                    reason = f"unknown execute_api_plan status after debug resume: {resume_status}"
                    print(reason)
                    _add_error(run_state, "execute_api_plan", reason, context=resume_result)
                    retries += 1
                    break

                if resume_status == "failed":
                    continue

                if resume_needs_replan:
                    break

                if resume_status == "request_feedback":
                    break

                if resume_status not in ["done", None]:
                    break

            continue

        reason = f"unknown execute_api_plan status: {status}"
        print(reason)

        _add_error(run_state, "execute_api_plan", reason, context=execution_result)
        retries += 1


if __name__ == "__main__":
    original_rewrite_task = rewrite_task
    original_build_prompt_v2 = build_prompt_v2
    original_call_llm = call_llm_role
    original_parse_api_plan = parse_api_plan
    original_execute_api_plan = execute_api_plan
    original_execute_debug_v2 = execute_debug_v2
    original_append_run = append_run

    call_counter = {
        "parse": 0,
        "execute": 0,
        "debug": 0,
        "append": 0,
    }

    def fake_rewrite_task(*args, **kwargs):
        return {
            "success": True,
            "rewritten_task": "rewritten demo task",
            "error": None,
        }

    def fake_build_prompt_v2(task, context="", scratchpad_content="", iteration=None, file_context="", module_registry="", execution_notes="", read_cache=None):
        _ = read_cache
        return "system", f"user: {task}\n{context}\n{scratchpad_content}\n{module_registry}\n{file_context}\n{execution_notes}"

    def fake_call_llm(*args, **kwargs):
        return [{"url": "/done", "payload": {"summary": "ok"}}]

    def fake_parse_success(raw):
        return {
            "success": True,
            "calls": [{"url": "/done", "payload": {"summary": "ok"}}],
            "error": None,
        }

    def fake_execute_done(calls, run_state=None, read_cache=None, shell_instruction_prompt="", **kwargs):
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

    def fake_append_run(task, result):
        call_counter["append"] += 1

    globals()["rewrite_task"] = fake_rewrite_task
    globals()["build_prompt_v2"] = fake_build_prompt_v2
    globals()["call_llm_role"] = fake_call_llm
    globals()["parse_api_plan"] = fake_parse_success
    globals()["execute_api_plan"] = fake_execute_done
    globals()["append_run"] = fake_append_run

    result = run_task_v2("demo direct done", max_iterations=3)
    assert result["success"] is True, result
    assert result["status"] == "done", result

    # Request feedback then done.
    execute_calls = {"n": 0}

    def fake_execute_feedback_then_done(calls, run_state=None, read_cache=None, shell_instruction_prompt="", **kwargs):
        execute_calls["n"] += 1

        if execute_calls["n"] == 1:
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
                        "output": {"feedback": "<feedback>abc</feedback>"},
                        "done": False,
                        "request_feedback": True,
                    }
                ],
                "failed_call": None,
                "failed_result": None,
                "feedback": {"feedback": "<feedback>abc</feedback>"},
                "done": False,
                "error": None,
            }

        return fake_execute_done(calls, run_state, read_cache, shell_instruction_prompt)

    globals()["execute_api_plan"] = fake_execute_feedback_then_done

    result = run_task_v2("demo feedback then done", max_iterations=4, max_feedback_loops=3)
    assert result["success"] is True, result
    assert execute_calls["n"] == 2, execute_calls

    # Parse failure then success.
    parse_calls = {"n": 0}

    def fake_parse_fail_then_success(raw):
        parse_calls["n"] += 1

        if parse_calls["n"] == 1:
            return {
                "success": False,
                "calls": [],
                "error": "fake parse failure",
            }

        return fake_parse_success(raw)

    globals()["parse_api_plan"] = fake_parse_fail_then_success
    globals()["execute_api_plan"] = fake_execute_done

    result = run_task_v2("demo parse fail then success", max_iterations=4, max_retries=3)
    assert result["success"] is True, result
    assert parse_calls["n"] >= 2, parse_calls

    # Execution failure repaired by debug with no remaining plan steps.
    debug_execution_calls = {"n": 0}

    def fake_execute_failed(calls, run_state=None, read_cache=None, shell_instruction_prompt="", **kwargs):
        debug_execution_calls["n"] += 1
        if debug_execution_calls["n"] > 1:
            return fake_execute_done(calls, run_state, read_cache, shell_instruction_prompt)
        return {
            "success": False,
            "status": "failed",
            "run_state": run_state,
            "read_cache": read_cache,
            "results": [
                {
                    "success": False,
                    "url": "/shell",
                    "payload": {"cmd": "python code/test.py"},
                    "error": "runtime failure",
                }
            ],
            "failed_call": {"url": "/shell", "payload": {"cmd": "python code/test.py"}},
            "failed_result": {"success": False, "error": "runtime failure"},
            "feedback": None,
            "done": False,
            "error": "runtime failure",
        }

    def fake_execute_debug_success(*args, **kwargs):
        call_counter["debug"] += 1
        return {
            "success": True,
            "status": "debug_repaired",
            "plan": [],
            "results": [],
            "run_state": kwargs.get("run_state"),
            "read_cache": kwargs.get("read_cache"),
            "outputs": "debug ok",
            "reason": "fixed",
        }

    globals()["parse_api_plan"] = fake_parse_success
    globals()["execute_api_plan"] = fake_execute_failed
    globals()["execute_debug_v2"] = fake_execute_debug_success

    result = run_task_v2("demo debug", max_iterations=3, max_retries=2)
    assert result["success"] is True, result
    assert call_counter["debug"] >= 1, call_counter

    # Execution failure repaired by debug, then remaining plan resumes.
    resume_calls = {"n": 0}

    def fake_parse_two_step_plan(raw):
        return {
            "success": True,
            "calls": [
                {"url": "/shell", "payload": {"cmd": "python code/test.py"}},
                {"url": "/done", "payload": {"summary": "ok"}},
            ],
            "error": None,
        }

    def fake_execute_fail_then_resume_done(calls, run_state=None, read_cache=None, shell_instruction_prompt="", **kwargs):
        resume_calls["n"] += 1

        if len(calls) == 2:
            return {
                "success": False,
                "status": "failed",
                "run_state": run_state,
                "read_cache": read_cache,
                "results": [
                    {
                        "success": False,
                        "url": "/shell",
                        "payload": {"cmd": "python code/test.py"},
                        "error": "runtime failure",
                    }
                ],
                "failed_call": {"url": "/shell", "payload": {"cmd": "python code/test.py"}},
                "failed_result": {"success": False, "error": "runtime failure"},
                "feedback": None,
                "done": False,
                "error": "runtime failure",
            }

        return fake_execute_done(calls, run_state, read_cache, shell_instruction_prompt)

    globals()["parse_api_plan"] = fake_parse_two_step_plan
    globals()["execute_api_plan"] = fake_execute_fail_then_resume_done
    globals()["execute_debug_v2"] = fake_execute_debug_success

    result = run_task_v2("demo debug resume", max_iterations=3, max_retries=2)
    assert result["success"] is True, result
    assert resume_calls["n"] == 2, resume_calls

    # Debug repair + resume with request_feedback mid-resume should continue without replanning.
    resume_feedback_calls = {"n": 0, "batches": []}

    def fake_parse_three_step_plan(raw):
        return {
            "success": True,
            "calls": [
                {"url": "/shell", "payload": {"cmd": "python code/test.py"}},
                {"url": "/read", "payload": {"path": "a.py"}},
                {"url": "/request_feedback", "payload": {}},
                {"url": "/done", "payload": {"summary": "ok"}},
            ],
            "error": None,
        }

    def fake_execute_fail_then_feedback_resume(calls, run_state=None, read_cache=None, shell_instruction_prompt="", **kwargs):
        resume_feedback_calls["n"] += 1
        resume_feedback_calls["batches"].append(list(calls))

        if len(calls) == 4:
            return {
                "success": False,
                "status": "failed",
                "run_state": run_state,
                "read_cache": read_cache,
                "results": [
                    {
                        "success": False,
                        "url": "/shell",
                        "payload": {"cmd": "python code/test.py"},
                        "error": "runtime failure",
                    }
                ],
                "failed_call": {"url": "/shell", "payload": {"cmd": "python code/test.py"}},
                "failed_result": {"success": False, "error": "runtime failure"},
                "feedback": None,
                "done": False,
                "error": "runtime failure",
            }

        if len(calls) == 3:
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
                        "output": {"feedback": "<feedback>abc</feedback>"},
                        "done": False,
                        "request_feedback": True,
                    },
                    {
                        "success": True,
                        "url": "/request_feedback",
                        "payload": {},
                        "output": {"feedback": "<feedback>abc</feedback>"},
                        "done": False,
                        "request_feedback": True,
                    },
                ],
                "failed_call": None,
                "failed_result": None,
                "feedback": {"feedback": "<feedback>abc</feedback>"},
                "done": False,
                "error": None,
            }

        return fake_execute_done(calls, run_state, read_cache, shell_instruction_prompt)

    globals()["parse_api_plan"] = fake_parse_three_step_plan
    globals()["execute_api_plan"] = fake_execute_fail_then_feedback_resume
    globals()["execute_debug_v2"] = fake_execute_debug_success

    result = run_task_v2("demo debug resume feedback", max_iterations=3, max_retries=2, max_feedback_loops=3)
    assert result["success"] is True, result
    assert resume_feedback_calls["n"] == 3, resume_feedback_calls
    assert resume_feedback_calls["batches"][1] == [
        {"url": "/read", "payload": {"path": "a.py"}},
        {"url": "/request_feedback", "payload": {}},
        {"url": "/done", "payload": {"summary": "ok"}},
    ], resume_feedback_calls
    assert resume_feedback_calls["batches"][2] == [
        {"url": "/done", "payload": {"summary": "ok"}},
    ], resume_feedback_calls

    # Max retries.
    def fake_parse_always_fail(raw):
        return {
            "success": False,
            "calls": [],
            "error": "always fail",
        }

    globals()["parse_api_plan"] = fake_parse_always_fail
    globals()["execute_api_plan"] = fake_execute_done

    result = run_task_v2("demo max retries", max_iterations=10, max_retries=2)
    assert result["success"] is False, result
    assert result["status"] == "max_retries", result

    globals()["rewrite_task"] = original_rewrite_task
    globals()["build_prompt_v2"] = original_build_prompt_v2
    globals()["call_llm_role"] = original_call_llm
    globals()["parse_api_plan"] = original_parse_api_plan
    globals()["execute_api_plan"] = original_execute_api_plan
    globals()["execute_debug_v2"] = original_execute_debug_v2
    globals()["append_run"] = original_append_run

    print("RUN_TASK_V2 SELF TEST PASSED")