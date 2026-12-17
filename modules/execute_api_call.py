import os

from read_file import read_file
from write_file import write_file
from edit_file import edit_file
from run_shell import run_shell
from verify_write import verify_write
from shell_verifier import shell_verifier
from write_llm_memory import write_llm_memory
from llm_memory import drop_llm_memory
from refresh_after_file_change import refresh_after_file_change
from request_feedback import request_feedback
import traceback
from repair_write_step import repair_write_step
from scratchpad import execute_scratchpad
from render_file_context import drop_read_cache
from job_progress import emit_substep
from conflict import execute_conflict
from subagent_capabilities import (
    is_allowed,
    memory_inspection_planner_allowed,
    normalize_subagent_role,
)
from subagent_runner import (
    default_subagent_timeout_seconds,
    log_subagent_result,
    run_subagent,
)
from propagate_module_io_change import queue_dependency_cascade, snapshot_pre_content

MODULE_METADATA = {
    "name": "execute_api_call",
    "type": "function",
    "description": "Execute one normalized Gen2 API call using file, shell, feedback, and sequential subagent modules.",
    "functions": [
        {
            "name": "execute_api_call",
            "inputs": {
                "call": "dict normalized API call with url and payload",
                "run_state": "RunState object or None for recording execution state",
                "read_cache": "dict or None mapping paths to cached content",
                "shell_instruction_prompt": "str shell permission/safety instruction prompt",
                "scratchpad": "Scratchpad object or None for in-task RAM notes",
                "mark_task_done": "bool whether /done should mark the shared RunState complete"
            },
            "outputs": "dict with success bool, url, payload, output object, error string or None, done bool, conflict bool, and request_feedback bool"
        }
    ]
}


def short_preview(text, max_chars=1000, tail=False):
    if not isinstance(text, str):
        text = str(text)

    if max_chars is None or max_chars <= 0:
        return ""

    if len(text) <= max_chars:
        return text

    if max_chars <= 12:
        return text[:max_chars]

    if tail:
        return "[TRUNCATED]\n" + text[-max_chars:]

    return text[:max_chars] + "\n[TRUNCATED]"


def _safe_call(method, *args, **kwargs):
    try:
        return method(*args, **kwargs)
    except Exception:
        return None


def _record_call(run_state, call, status="", output=None):
    if run_state is not None and hasattr(run_state, "add_call"):
        _safe_call(run_state.add_call, call, status=status, output=output)


def _record_read(run_state, path, success, content_preview="", error=""):
    if run_state is not None and hasattr(run_state, "add_read"):
        _safe_call(
            run_state.add_read,
            path,
            success,
            content_preview=content_preview,
            error=error,
        )


def _record_write(run_state, path, success, reason="", content_hash=""):
    if run_state is not None and hasattr(run_state, "add_write"):
        _safe_call(
            run_state.add_write,
            path,
            success,
            reason=reason,
            content_hash=content_hash,
        )


def _record_edit(run_state, path, success, reason="", mutation_log=None):
    if run_state is not None and hasattr(run_state, "add_edit"):
        _safe_call(
            run_state.add_edit,
            path,
            success,
            reason=reason,
            mutation_log=mutation_log or [],
        )


def _record_shell(run_state, cmd, success, output_preview="", run_id="", output=""):
    if run_state is not None and hasattr(run_state, "add_shell"):
        _safe_call(
            run_state.add_shell,
            cmd,
            success,
            output_preview=output_preview,
            run_id=run_id,
            output=output,
        )


def _record_verifier_decision(run_state, kind, target, decision):
    if run_state is None or not hasattr(run_state, "add_verifier_decision"):
        return

    if isinstance(decision, dict):
        approved = bool(decision.get("approved", False))
        reason = str(decision.get("reason", ""))
    else:
        approved = False
        reason = str(decision)

    _safe_call(
        run_state.add_verifier_decision,
        kind,
        target,
        approved,
        reason,
    )


def _record_error(run_state, stage, error, context=None):
    if run_state is not None and hasattr(run_state, "add_error"):
        _safe_call(
            run_state.add_error,
            stage,
            error,
            context=context,
        )


def _mark_completed(run_state, success=True):
    if run_state is not None and hasattr(run_state, "mark_completed"):
        _safe_call(run_state.mark_completed, success=success)


def _base_result(url, payload):
    return {
        "success": False,
        "url": url,
        "payload": payload,
        "output": None,
        "error": None,
        "done": False,
        "conflict": False,
        "request_feedback": False,
    }


def _record_scratchpad(run_state, action, success, content_preview="", error=""):
    if run_state is not None and hasattr(run_state, "add_scratchpad"):
        _safe_call(
            run_state.add_scratchpad,
            action,
            success,
            content_preview=content_preview,
            error=error,
        )


def _record_cache_drop(run_state, dropped, missing, remaining):
    if run_state is not None and hasattr(run_state, "add_cache_drop"):
        _safe_call(
            run_state.add_cache_drop,
            dropped,
            missing,
            remaining,
        )


def _verify_mode_from_result(v_res):
    if not isinstance(v_res, dict):
        return ""
    mode = str(v_res.get("verify_mode") or "").strip().lower()
    if mode in {"deterministic", "llm"}:
        return mode
    if v_res.get("llm_used") is True:
        return "llm"
    if v_res.get("llm_used") is False:
        return "deterministic"
    return ""


def _progress_substep(batch_id, step_index, call, phase, status, detail="", verify_mode=""):
    if not batch_id or step_index is None:
        return
    try:
        emit_substep(
            batch_id,
            step_index,
            call,
            phase,
            status,
            detail,
            verify_mode=verify_mode,
        )
    except Exception:
        pass


def execute_api_call(
    call,
    run_state=None,
    read_cache=None,
    shell_instruction_prompt="",
    scratchpad=None,
    mark_task_done=True,
    batch_id=None,
    step_index=None,
):
    if read_cache is None:
        read_cache = {}

    if not isinstance(call, dict):
        return {
            "success": False,
            "url": None,
            "payload": {},
            "output": None,
            "error": "call must be a dict",
            "done": False,
            "conflict": False,
            "request_feedback": False,
        }

    url = call.get("url")
    payload = call.get("payload", {})

    if payload is None:
        payload = {}

    result = _base_result(url, payload)

    if not isinstance(url, str) or not url:
        result["error"] = "Missing url in call"
        return result

    if not isinstance(payload, dict):
        result["error"] = "payload must be a dict"
        return result

    try:
        job_mode = str(
            os.environ.get("GEN2_JOB_MODE", "execution") or "execution"
        ).strip()
        subagent_depth = max(0, int(os.environ.get("AGENT_SUBAGENT_DEPTH", "0") or 0))
        if subagent_depth >= 1:
            subagent_role = normalize_subagent_role(
                os.environ.get("AGENT_SUBAGENT_ROLE", "review")
            )
            if not is_allowed(subagent_role, url):
                result["error"] = (
                    f"{url} is not available to {subagent_role} subagents"
                )
                return result

        if job_mode == "memory_inspection" and subagent_depth == 0:
            if not memory_inspection_planner_allowed(url):
                result["error"] = (
                    f"{url} is not available in memory_inspection jobs"
                )
                return result

        if url == "/read":
            path = payload.get("path")

            if not path:
                result["error"] = "Missing path in /read payload"
                return result

            if path in read_cache:
                content = read_cache[path]

                _record_read(
                    run_state,
                    path,
                    True,
                    content_preview=short_preview(content),
                    error="cache hit",
                )

                result["success"] = True
                result["output"] = content
                result["request_feedback"] = True
                return result

            success, content_or_error = read_file(path)

            if success:
                read_cache[path] = content_or_error

                _record_read(
                    run_state,
                    path,
                    True,
                    content_preview=short_preview(content_or_error),
                )

                result["success"] = True
                result["output"] = content_or_error
                result["request_feedback"] = True
                return result

            _record_read(
                run_state,
                path,
                False,
                error=str(content_or_error),
            )

            result["error"] = str(content_or_error)
            return result

        if url == "/write":
            path = payload.get("path")
            content = payload.get("content")
            repair_attempt = 0
            if not path or content is None:
                result["error"] = "Missing path or content in /write payload"
                return result

            pre_content = snapshot_pre_content(path, read_cache)

            _progress_substep(batch_id, step_index, call, "verifying", "running", path)
            v_res = verify_write(path, content, use_llm=False)
            _progress_substep(
                batch_id,
                step_index,
                call,
                "verifying",
                "done" if isinstance(v_res, dict) and v_res.get("approved") else "failed",
                path,
                verify_mode=_verify_mode_from_result(v_res),
            )

            _record_verifier_decision(run_state, "write", path, v_res)

            if not isinstance(v_res, dict):
                result["error"] = f"verify_write returned non-dict result: {v_res}"
                return result

            if not v_res.get("approved"):
                result["error"] = v_res.get(
                    "reason",
                    "write verifier rejected content"
                )

                # Subagents never invoke the planner-repair LLM: a rejected
                # write fails immediately and peer repair handles it.
                if subagent_depth >= 1:
                    return result

                status = False
            
                while not status:
                    repair_attempt += 1
                    _progress_substep(
                        batch_id,
                        step_index,
                        call,
                        "repairing",
                        "running",
                        f"{path} attempt {repair_attempt}",
                    )

                    repair = repair_write_step(
                        
                            path,
                            content,
                        
                        result["error"],
                    )
            
                    if not repair.get("success"):
                        result["error"] = repair.get(
                            "reason",
                            "repair failed",
                        )
                        return result
            
                    content = repair["content"]
            
                    v_res = verify_write(
                        path,
                        content,
                        use_llm=False,
                    )
            
                    if not isinstance(v_res, dict):
                        result["error"] = (
                            f"verify_write returned non-dict result: {v_res}"
                        )
                        return result
            
                    status = bool(v_res.get("approved"))
            
                    if not status:
                        result["error"] = v_res.get(
                            "reason",
                            "write verifier rejected content",
                        )
            
                    if not status and repair_attempt >= 3:
                        _progress_substep(batch_id, step_index, call, "repairing", "failed", path)
                        return result

            if repair_attempt:
                _progress_substep(batch_id, step_index, call, "repairing", "done", path)
                if isinstance(v_res, dict) and v_res.get("approved"):
                    _progress_substep(
                        batch_id,
                        step_index,
                        call,
                        "verifying",
                        "done",
                        path,
                        verify_mode=_verify_mode_from_result(v_res),
                    )

            verified_content = v_res.get(
                "content",
                v_res.get("cleaned_content", content),
            )

            w_success, w_msg = write_file(
                path,
                verified_content,
                verification=v_res,
            )

            _record_write(
                run_state,
                path,
                w_success,
                reason=str(w_msg),
                content_hash=str(v_res.get("content_hash", "")),
            )

            if not w_success:
                result["error"] = str(w_msg)
                return result

            read_cache[path] = verified_content

            _progress_substep(batch_id, step_index, call, "writing_meta", "running", path)
            refresh_res = refresh_after_file_change(
                path,
                run_state=run_state,
            )
            _progress_substep(batch_id, step_index, call, "writing_meta", "done", path)
            queue_dependency_cascade(run_state, path, pre_content)

            result["success"] = True
            result["output"] = {
                "write": w_msg,
                "refresh": refresh_res,
            }
            return result
        if url == "/write_llm_memory":
            issue = payload.get("issue", "")
            solution = payload.get("solution", "")
            check = payload.get("check", "")
            confidence = payload.get("confidence", "medium")
        
            if not issue or not solution:
                result["error"] = "Missing issue or solution in /write_llm_memory payload"
                return result
        
            mem_res = write_llm_memory(
                issue=issue,
                solution=solution,
                check=check,
                confidence=confidence,
            )
            if run_state is not None and mem_res.get("success"):
                run_state.add_llm_memory_mutation(
                    "write",
                    {
                        "index": mem_res.get("index"),
                        "issue": issue,
                    },
                )

            result["success"] = True
            result["output"] = mem_res
            return result

        if url == "/drop_memory":
            try:
                subagent_depth = max(0, int(os.environ.get("AGENT_SUBAGENT_DEPTH", "0") or 0))
            except Exception:
                subagent_depth = 0
            job_mode = str(os.environ.get("GEN2_JOB_MODE", "execution") or "execution").strip()
            if subagent_depth >= 1:
                result["error"] = "/drop_memory is not available to subagents"
                return result
            if job_mode != "memory_inspection":
                result["error"] = (
                    "/drop_memory is only available in memory_inspection jobs"
                )
                return result
            indices = payload.get("indices", [])
            drop_res = drop_llm_memory(indices)
            if not drop_res.get("success"):
                result["error"] = drop_res.get("error") or "drop_llm_memory failed"
                result["output"] = drop_res
                return result
            if run_state is not None:
                run_state.add_llm_memory_mutation("drop", {"dropped": drop_res.get("dropped")})
            result["success"] = True
            result["output"] = drop_res
            return result

        if url == "/edit":
            path = payload.get("path")

            edit_fns = []

            if isinstance(payload.get("edit_fns"), list):
                edit_fns.extend(payload.get("edit_fns"))

            if isinstance(payload.get("edit_fn"), str):
                edit_fns.append(payload.get("edit_fn"))

            ops = payload.get("ops")
            if ops is not None and not isinstance(ops, list):
                result["error"] = "/edit payload.ops must be a list"
                return result

            has_ops = isinstance(ops, list) and len(ops) > 0
            if not path or (not edit_fns and not has_ops):
                result["error"] = "Missing path or edit_fn/edit_fns/ops in /edit payload"
                return result

            pre_content = snapshot_pre_content(path, read_cache)

            baseline_cache = getattr(run_state, "checker_baseline_cache", None)

            _progress_substep(batch_id, step_index, call, "verifying", "running", path)
            try:
                edit_res = edit_file(
                    path,
                    edit_fns,
                    ops=ops if has_ops else None,
                    baseline_cache=baseline_cache,
                )
            except Exception as e:
                tb = traceback.format_exc()
            
                _record_edit(
                    run_state,
                    path,
                    False,
                    reason=f"edit_file raised exception: {e}",
                    mutation_log=[],
                )
            
                result["error"] = f"edit_file raised exception: {e}"
                result["output"] = {
                    "success": False,
                    "path": path,
                    "reason": f"edit_file raised exception: {e}",
                    "traceback": tb,
                    "edit_fns_preview": [
                        short_preview(fn, 2000)
                        for fn in edit_fns
                    ],
                }
                return result

            if not isinstance(edit_res, dict):
                _record_edit(
                    run_state,
                    path,
                    False,
                    reason=f"edit_file returned non-dict result: {edit_res}",
                    mutation_log=[],
                )

                result["error"] = f"edit_file returned non-dict result: {edit_res}"
                return result

            edit_success = bool(edit_res.get("success"))
            edit_reason = str(
                edit_res.get(
                    "reason",
                    edit_res.get("error", "edit completed" if edit_success else "edit failed"),
                )
            )

            _record_edit(
                run_state,
                path,
                edit_success,
                reason=edit_reason,
                mutation_log=edit_res.get("mutation_log", []),
            )

            if not edit_success:
                _progress_substep(
                    batch_id,
                    step_index,
                    call,
                    "verifying",
                    "failed",
                    path,
                    verify_mode=_verify_mode_from_result(edit_res),
                )
                result["error"] = edit_reason
                result["output"] = edit_res
                return result

            _progress_substep(
                batch_id,
                step_index,
                call,
                "verifying",
                "done",
                path,
                verify_mode=_verify_mode_from_result(edit_res),
            )

            if "reconstructed_source" in edit_res and edit_res["reconstructed_source"] is not None:
                read_cache[path] = edit_res["reconstructed_source"]

            _progress_substep(batch_id, step_index, call, "writing_meta", "running", path)
            refresh_res = refresh_after_file_change(
                path,
                run_state=run_state,
            )
            _progress_substep(batch_id, step_index, call, "writing_meta", "done", path)
            queue_dependency_cascade(run_state, path, pre_content)

            result["success"] = True
            result["output"] = {
                "edit": edit_res,
                "refresh": refresh_res,
            }
            return result

        if url == "/shell":
            cmd = payload.get("cmd")

            if not cmd:
                result["error"] = "Missing cmd in /shell payload"
                return result

            s_res = shell_verifier(
                cmd,
                instruction_prompt=shell_instruction_prompt,
            )

            _record_verifier_decision(run_state, "shell", cmd, s_res)

            if not isinstance(s_res, dict):
                result["error"] = f"shell_verifier returned non-dict result: {s_res}"
                return result

            if not s_res.get("approved"):
                result["error"] = s_res.get("reason", "Shell command rejected")
                return result

            final_cmd = s_res.get("command") or cmd
            force_host = bool(s_res.get("execute_on_host"))
            run_id = getattr(run_state, "run_id", "default_run_id") if run_state else "default_run_id"

            _progress_substep(batch_id, step_index, call, "shell", "running", final_cmd)
            success, output = run_shell(final_cmd, run_id, force_host=force_host)
            _progress_substep(
                batch_id,
                step_index,
                call,
                "shell",
                "done" if success else "failed",
                final_cmd,
            )

            _record_shell(
                run_state,
                final_cmd,
                success,
                output_preview=short_preview(output, 4000, tail=True),
                output=output,
                run_id=str(run_id),
            )

            if success:
                result["success"] = True
                result["output"] = output

                if s_res.get("is_inspection", s_res.get("inspection", False)):
                    result["request_feedback"] = True

                return result

            result["error"] = str(output)
            result["output"] = output
            return result

        if url == "/subagent":
            pre_cache = dict(read_cache) if isinstance(read_cache, dict) else {}
            role = normalize_subagent_role(payload.get("role", "review"))
            if job_mode == "memory_inspection" and role != "review":
                result["error"] = (
                    "implement subagents are not available in memory_inspection jobs"
                )
                return result
            print(
                f"[Subagent] start role={role} "
                f"task={str(payload.get('task') or '')[:200]!r}",
                flush=True,
            )
            subagent_result = run_subagent(
                task=payload.get("task"),
                role=role,
                files=payload.get("files", []),
                timeout_seconds=payload.get(
                    "timeout_seconds",
                    default_subagent_timeout_seconds(role),
                ),
            )
            log_subagent_result(
                subagent_result,
                role=role,
                task=payload.get("task"),
            )
            if role == "implement":
                for artifact in list(subagent_result.get("artifacts") or []):
                    art = str(artifact or "").strip()
                    if not art:
                        continue
                    pre_content = pre_cache.get(art) or snapshot_pre_content(art, pre_cache)
                    read_success, content_or_error = read_file(art)
                    if read_success and isinstance(read_cache, dict):
                        read_cache[art] = content_or_error
                    refresh_after_file_change(art, run_state=run_state)
                    queue_dependency_cascade(run_state, art, pre_content)

            result["success"] = True
            result["output"] = {
                "subagent_result": subagent_result,
            }
            result["request_feedback"] = True
            return result

        if url == "/request_feedback":
            fb_res = request_feedback(run_state, read_cache)

            result["success"] = bool(
                isinstance(fb_res, dict) and fb_res.get("success")
            )
            result["output"] = fb_res
            result["request_feedback"] = True

            if not result["success"]:
                result["error"] = (
                    fb_res.get("error", "request_feedback failed")
                    if isinstance(fb_res, dict)
                    else "request_feedback returned non-dict result"
                )

            return result

        if url == "/scratchpad":
            sp_res = execute_scratchpad(scratchpad, payload)

            _record_scratchpad(
                run_state,
                sp_res.get("action"),
                bool(sp_res.get("success")),
                content_preview=short_preview(sp_res.get("content", ""), 1000),
                error=str(sp_res.get("error") or ""),
            )

            if not sp_res.get("success"):
                result["error"] = sp_res.get("error", "scratchpad operation failed")
                result["output"] = sp_res
                return result

            result["success"] = True
            result["output"] = sp_res
            return result

        if url == "/drop_cache":
            drop_res = drop_read_cache(read_cache, payload.get("paths"))

            _record_cache_drop(
                run_state,
                drop_res.get("dropped") or [],
                drop_res.get("missing") or [],
                drop_res.get("remaining", len(read_cache)),
            )

            result["success"] = True
            result["output"] = drop_res
            return result

        if url == "/done":
            if mark_task_done:
                _mark_completed(run_state, success=True)

            result["success"] = True
            result["done"] = True
            result["output"] = payload.get("summary", "")
            return result

        if url == "/conflict":
            task_text = ""
            if run_state is not None:
                task_text = str(getattr(run_state, "task", "") or "")

            conflict_res = execute_conflict(task=task_text, payload=payload)

            if not conflict_res.get("success"):
                result["error"] = conflict_res.get(
                    "error",
                    "conflict operation failed",
                )
                result["output"] = conflict_res
                result["conflict"] = True
                return result

            _mark_completed(run_state, success=False)

            result["success"] = True
            result["conflict"] = True
            result["output"] = conflict_res.get("item")
            return result

        result["error"] = f"Unknown url: {url}"
        return result

    except Exception as e:
        result["success"] = False
        result["error"] = f"execute_api_call raised exception: {str(e)}"

        _record_error(
            run_state,
            "execute_api_call",
            result["error"],
            context={
                "call": call,
            },
        )

        return result


if __name__ == "__main__":
    import sys

    sys.modules[__name__].read_file = lambda p: (True, "file content")
    sys.modules[__name__].verify_write = lambda p, c, use_llm=True: {
        "approved": True,
        "content": c,
        "content_hash": "hash",
        "reason": "ok",
    }
    sys.modules[__name__].write_file = lambda p, c, verification=None: (True, "write success")
    sys.modules[__name__].edit_file = lambda p, f: {
        "success": True,
        "reconstructed_source": "new edit content",
        "mutation_log": [{"op": "mock"}],
        "reason": "edit success",
    }
    sys.modules[__name__].shell_verifier = lambda c, instruction_prompt="": {
        "approved": True,
        "command": c,
        "is_inspection": False,
        "reason": "ok",
    }
    sys.modules[__name__].run_shell = lambda c, r, force_host=False: (True, "shell output")
    sys.modules[__name__].refresh_after_file_change = lambda p, run_state=None: {"success": True}
    sys.modules[__name__].queue_dependency_cascade = lambda *a, **k: None
    sys.modules[__name__].snapshot_pre_content = lambda *a, **k: ""
    sys.modules[__name__].request_feedback = lambda r, c: {
        "success": True,
        "feedback": "<feedback>ok</feedback>",
        "trace": {},
        "error": None,
    }

    class FakeRunState:
        def __init__(self):
            self.run_id = "test_run"
            self.completed = False
            self.calls = []
            self.reads = []
            self.writes = []
            self.edits = []
            self.shells = []
            self.verifier_decisions = []
            self.errors = []

        def add_call(self, call, status="", output=None):
            self.calls.append({"call": call, "status": status, "output": output})

        def add_read(self, path, success, content_preview="", error=""):
            self.reads.append({
                "path": path,
                "success": success,
                "content_preview": content_preview,
                "error": error,
            })

        def add_write(self, path, success, reason="", content_hash=""):
            self.writes.append({
                "path": path,
                "success": success,
                "reason": reason,
                "content_hash": content_hash,
            })

        def add_edit(self, path, success, reason="", mutation_log=None):
            self.edits.append({
                "path": path,
                "success": success,
                "reason": reason,
                "mutation_log": mutation_log or [],
            })

        def add_shell(self, cmd, success, output_preview="", run_id=""):
            self.shells.append({
                "cmd": cmd,
                "success": success,
                "output_preview": output_preview,
                "run_id": run_id,
            })

        def add_verifier_decision(self, kind, target, approved, reason=""):
            self.verifier_decisions.append({
                "kind": kind,
                "target": target,
                "approved": approved,
                "reason": reason,
            })

        def add_error(self, stage, error, context=None):
            self.errors.append({
                "stage": stage,
                "error": error,
                "context": context,
            })

        def mark_completed(self, success=False):
            self.completed = success

        def add_cache_drop(self, dropped, missing=None, remaining=0):
            self.cache_drops = getattr(self, "cache_drops", [])
            self.cache_drops.append(
                {
                    "dropped": dropped,
                    "missing": missing,
                    "remaining": remaining,
                }
            )

    rs = FakeRunState()
    rc = {}

    res = execute_api_call(
        {"url": "/read", "payload": {"path": "test.py"}},
        rs,
        rc,
    )
    assert res["success"], res
    assert rc["test.py"] == "file content"

    res2 = execute_api_call(
        {"url": "/read", "payload": {"path": "test.py"}},
        rs,
        rc,
    )
    assert res2["success"], res2

    res = execute_api_call(
        {"url": "/write", "payload": {"path": "w.py", "content": "c"}},
        rs,
        rc,
    )
    assert res["success"], res
    assert rc["w.py"] == "c"
    assert rs.verifier_decisions[-1]["kind"] == "write"

    res = execute_api_call(
        {"url": "/edit", "payload": {"path": "e.py", "edit_fn": "def edit(code):\n    return code"}},
        rs,
        rc,
    )
    assert res["success"], res
    assert rc["e.py"] == "new edit content"

    res = execute_api_call(
        {"url": "/shell", "payload": {"cmd": "ls"}},
        rs,
        rc,
    )
    assert res["success"], res
    assert rs.verifier_decisions[-1]["kind"] == "shell"

    res = execute_api_call(
        {"url": "/request_feedback", "payload": {}},
        rs,
        rc,
    )
    assert res["success"], res
    assert res["request_feedback"], res

    pad = __import__("scratchpad").Scratchpad("test")
    res = execute_api_call(
        {"url": "/scratchpad", "payload": {"action": "set", "content": "note"}},
        rs,
        rc,
        scratchpad=pad,
    )
    assert res["success"], res
    assert pad.read() == "note"

    rc["drop.py"] = "old"
    rc["keep.py"] = "stay"
    res = execute_api_call(
        {"url": "/drop_cache", "payload": {"paths": ["drop.py", "missing.py"]}},
        rs,
        rc,
    )
    assert res["success"], res
    assert res["output"]["dropped"] == ["drop.py"]
    assert res["output"]["missing"] == ["missing.py"]
    assert "drop.py" not in rc
    assert rc["keep.py"] == "stay"
    assert not res["request_feedback"]

    res = execute_api_call(
        {"url": "/done", "payload": {}},
        rs,
        rc,
    )
    assert res["done"], res
    assert rs.completed

    sys.modules[__name__].verify_write = lambda p, c, use_llm=True: {
        "approved": False,
        "reason": "rejected",
    }
    sys.modules[__name__].repair_write_step = lambda p, c, reason: {
        "success": False,
        "reason": reason,
    }
    res = execute_api_call(
        {"url": "/write", "payload": {"path": "w2.py", "content": "c"}},
        rs,
        rc,
    )
    assert not res["success"], res
    assert "rejected" in res["error"], res

    print("EXECUTE_API_CALL SELF TEST PASSED")