import html
import json
import os

from generate_trace import generate_trace
from infer_code_type import infer_code_type
from build_block_table import build_block_table

MODULE_METADATA = {
    "name": "build_feedback_context",
    "type": "function",
    "description": "Build next-turn planner/debug feedback context from RunState, trace data, cached reads, block tables, and successful inspection outputs.",
    "functions": [
        {
            "name": "build_feedback_context",
            "inputs": {
                "run_state": "RunState object containing execution state",
                "read_cache": "dict or None mapping file paths to cached content",
                "max_chars": "int maximum approximate feedback length"
            },
            "outputs": "dict with success bool, feedback string, trace dict, and error string or None"
        }
    ]
}

def shell_feedback_context_enabled():
    raw = str(os.environ.get("GEN2_SHELL_FEEDBACK_CONTEXT", "on") or "on").strip().lower()
    return raw not in ("0", "false", "off", "no")


def compact_calls_for_note(calls):
    """Shallow-copy API calls eliding large write/edit payloads (content lives in file_context)."""
    if not calls:
        return []
    out = []
    for call in calls:
        if not isinstance(call, dict):
            out.append(call)
            continue
        url = str(call.get("url") or "")
        payload = call.get("payload")
        if not isinstance(payload, dict):
            out.append(dict(call))
            continue
        pl = dict(payload)
        if url == "/write" and "content" in pl:
            pl["content"] = "(content in <file_context>)"
        if url == "/edit":
            if "edit_fn" in pl:
                pl["edit_fn"] = "(edit applied; result in <file_context>)"
            if "edit_fns" in pl:
                pl["edit_fns"] = "(edit applied; result in <file_context>)"
        row = dict(call)
        row["payload"] = pl
        out.append(row)
    return out


def truncate_text(text, max_chars, tail=False):
    if not isinstance(text, str):
        text = str(text)
    if len(text) <= max_chars:
        return text
    if tail:
        return "[TRUNCATED]...\n" + text[-max_chars:]
    return text[:max_chars] + "\n...[TRUNCATED]"


def trim_shell_text(text, max_chars=6000, success=None):
    """Drop noise lines from a failing shell capture before it reaches the model.

    Only failing captures are trimmed; successful output is passed through
    untouched. Trimming is idempotent, so applying it to output that `run_shell`
    already trimmed is harmless.
    """
    if not isinstance(text, str):
        text = str(text)
    if not text.strip():
        return text
    if success is not None and success:
        return text
    try:
        from trim_shell_output import trim_shell_output

        result = trim_shell_output(text, max_chars=max_chars, use_core=False)
    except Exception:
        return text
    trimmed = result.get("text") if isinstance(result, dict) else None
    return trimmed if isinstance(trimmed, str) and trimmed.strip() else text

def build_shell_feedback_context(run_state, max_chars=8000, start_index=0):
    """Build shell-only feedback for tool_feedback_context."""
    if run_state is None:
        return {"success": False, "feedback": "", "error": "Invalid run_state"}

    feedback_parts = ["<shell_outputs>"]

    shells = getattr(run_state, "shells", [])
    try:
        start_index = max(0, int(start_index))
    except Exception:
        start_index = 0

    if shells:
        seen_blocks = set()
        for sh in shells[start_index:]:
            cmd = sh.get("cmd", "")
            ok = sh.get("success")
            out = trim_shell_text(sh.get("output", ""), success=ok)
            signature = (str(cmd), str(out))
            if signature in seen_blocks:
                continue
            seen_blocks.add(signature)
            ok_attr = (
                f' success="{str(bool(ok)).lower()}"'
                if ok is not None
                else ""
            )
            feedback_parts.append(f'<shell cmd="{cmd}"{ok_attr}>')
            feedback_parts.append(truncate_text(out, 2000, tail=True))
            feedback_parts.append("</shell>")

    feedback_parts.append("</shell_outputs>")

    feedback_str = "\n".join(feedback_parts)
    if feedback_str.strip() == "<shell_outputs>\n</shell_outputs>":
        feedback_str = ""

    feedback_str = truncate_text(feedback_str, max_chars, tail=True)

    return {
        "success": True,
        "feedback": feedback_str,
        "error": None,
    }


def append_bounded(current, addition, max_chars=60000):
    addition = str(addition or "").strip()
    if not addition:
        return str(current or "")
    combined = f"{str(current or '').strip()}\n\n{addition}".strip()
    if len(combined) > max_chars:
        combined = "[TRUNCATED]\n" + combined[-max_chars:]
    return combined


def shell_feedback_from_execution_result(execution_result, run_state=None):
    """Extract shell-only feedback for tool_feedback_context."""
    blocks = []
    seen_blocks = set()
    results = execution_result.get("results") or []
    for result in results:
        if not isinstance(result, dict) or result.get("url") != "/shell":
            continue

        payload = result.get("payload") or {}
        cmd = str(payload.get("cmd") or "").strip()
        ok = bool(result.get("success"))
        output = result.get("output")

        if isinstance(output, dict):
            text = (
                output.get("output")
                or output.get("stdout")
                or output.get("stderr")
                or ""
            )
        else:
            text = output

        if not str(text or "").strip():
            text = result.get("error")

        text = trim_shell_text(str(text or "").strip(), success=ok)
        if not text and not cmd:
            continue

        signature = (cmd, text)
        if signature in seen_blocks:
            continue
        seen_blocks.add(signature)

        blocks.append(f'<shell cmd="{cmd}" success="{str(ok).lower()}">')
        blocks.append(text or "(no output)")
        blocks.append("</shell>")

    if blocks:
        return "<shell_outputs>\n" + "\n".join(blocks) + "\n</shell_outputs>"

    return ""


def _compact_subagent_feedback_element(safe_result):
    role = str(safe_result.get("role") or "review").strip() or "review"
    ok = "true" if safe_result.get("success") else "false"
    attrs = [
        f'role="{html.escape(role, quote=True)}"',
        f'ok="{ok}"',
    ]
    status = str(safe_result.get("status") or "").strip()
    if not safe_result.get("success") and status:
        attrs.append(f'status="{html.escape(status, quote=True)}"')
    artifacts = [
        str(path)[:300] for path in list(safe_result.get("artifacts") or [])[:20]
    ]
    if artifacts:
        joined = ",".join(artifacts)
        attrs.append(f'artifacts="{html.escape(joined, quote=True)}"')
    summary = html.escape(str(safe_result.get("summary") or ""))
    error = str(safe_result.get("error") or "").strip()
    body = summary
    if not safe_result.get("success") and error:
        body = f"{summary}\n{html.escape(error)}" if summary else html.escape(error)
    return f"<subagent {' '.join(attrs)}>{body}</subagent>"


def subagent_feedback_from_execution_result(execution_result, max_chars=5000):
    """Return bounded subagent deliverables from an execution batch."""
    blocks = []
    for result in execution_result.get("results") or []:
        if not isinstance(result, dict) or result.get("url") != "/subagent":
            continue
        output = result.get("output")
        subagent_result = output.get("subagent_result") if isinstance(output, dict) else None
        if not isinstance(subagent_result, dict):
            continue
        safe_result = {
            "success": bool(subagent_result.get("success")),
            "status": str(subagent_result.get("status") or ""),
            "role": str(subagent_result.get("role") or ""),
            "mode": str(subagent_result.get("mode") or ""),
            "summary": str(subagent_result.get("summary") or ""),
            "artifacts": [
                str(path)[:300] for path in list(subagent_result.get("artifacts") or [])[:20]
            ],
            "run_id": str(subagent_result.get("run_id") or ""),
            "error": str(subagent_result.get("error") or "")[:1000],
        }
        element = _compact_subagent_feedback_element(safe_result)
        if len(element) > max_chars:
            overflow = len(element) - max_chars
            keep = max(0, len(safe_result["summary"]) - overflow - 100)
            safe_result["summary"] = safe_result["summary"][:keep] + "\n[TRUNCATED]"
            element = _compact_subagent_feedback_element(safe_result)
        if len(element) > max_chars:
            safe_result["artifacts"] = []
            safe_result["error"] = safe_result["error"][:200]
            element = _compact_subagent_feedback_element(safe_result)
        if len(element) > max_chars:
            element = element[: max_chars - 12] + "\n[TRUNCATED]"
        blocks.append(element)
    return "\n".join(blocks)


def merge_execution_turn_feedback(
    execution_result,
    run_state=None,
    shell_context="",
    execution_notes="",
):
    """Merge shell and subagent results from one executed batch into planner context."""
    if not shell_feedback_context_enabled():
        return shell_context, execution_notes
    shell_feedback = shell_feedback_from_execution_result(
        execution_result,
        run_state=run_state,
    )
    subagent_feedback = subagent_feedback_from_execution_result(execution_result)
    if shell_feedback.strip():
        shell_context = append_bounded(shell_context, shell_feedback)
    if subagent_feedback.strip():
        execution_notes = append_bounded(execution_notes, subagent_feedback)
    return shell_context, execution_notes


def split_debug_plan_by_results(plan, execution_result):
    """
    Split a debug API batch into executed, failed-index, and not-yet-run calls.

    Returns (completed_calls, remaining_calls, failed_index).
    failed_index is -1 when results are empty.
    """
    calls = list(plan or [])
    if not isinstance(execution_result, dict):
        return [], calls, -1
    if str(execution_result.get("status") or "") != "failed":
        return [], calls, -1

    results = execution_result.get("results") or []
    if not results:
        return [], calls, -1

    failed_index = len(results) - 1
    completed = calls[:failed_index]
    remaining = calls[failed_index + 1 :] if failed_index + 1 < len(calls) else []
    return completed, remaining, failed_index


def format_debug_turn_note(execution_result, iteration=None, *, plan=None):
    """One-round debug feedback: last execution batch only (not accumulated history)."""
    if not isinstance(execution_result, dict):
        return ""

    status = str(execution_result.get("status") or "unknown")
    iter_attr = ""
    if iteration is not None:
        iter_attr = f' iteration="{int(iteration)}"'

    parts = [f"<debug_turn_note{iter_attr} status=\"{status}\">"]

    if plan:
        parts.append(
            "<planned_calls>"
            + json.dumps(compact_calls_for_note(plan), ensure_ascii=False)
            + "</planned_calls>"
        )

    if status == "failed":
        completed, remaining, failed_index = split_debug_plan_by_results(plan, execution_result)
        if failed_index >= 0:
            parts.append(f"<failed_plan_index>{failed_index}</failed_plan_index>")
        if completed:
            parts.append(
                "<executed_calls>"
                + json.dumps(compact_calls_for_note(completed), ensure_ascii=False)
                + "</executed_calls>"
            )
        if remaining:
            parts.append(
                "<remaining_planned_calls>"
                + json.dumps(compact_calls_for_note(remaining), ensure_ascii=False)
                + "</remaining_planned_calls>"
            )
        parts.append(
            "<continuity_guidance>"
            "The previous debug batch failed. Do not repeat executed_calls. "
            "Continue repair from the failed step and remaining_planned_calls in one JSON list. "
            "Stay in this debug repair (no nested debug pass); persist durable notes via /scratchpad."
            "</continuity_guidance>"
        )

        failed_call = execution_result.get("failed_call")
        failed_result = execution_result.get("failed_result")
        if isinstance(failed_call, dict):
            url = str(failed_call.get("url") or "?")
            payload = failed_call.get("payload") or {}
            cmd = payload.get("cmd") if isinstance(payload, dict) else None
            path = payload.get("path") if isinstance(payload, dict) else None
            detail = f"url={url}"
            if cmd:
                detail += f" cmd={str(cmd)[:200]}"
            if path:
                detail += f" path={path}"
            parts.append(f"<failed_step>{detail}</failed_step>")
        if isinstance(failed_result, dict):
            for key in ("error", "reason", "stderr", "stdout", "output"):
                value = failed_result.get(key)
                if value:
                    text = truncate_text(str(value), 1200, tail=True)
                    parts.append(f"<failure_{key}>{text}</failure_{key}>")
                    break
    elif status == "completed":
        parts.append(
            "<note>Debug batch succeeded without /done; revalidate the failed step, "
            "then call /done.</note>"
        )
    elif status == "request_feedback":
        parts.append("<note>Inspection/read outputs are in <file_context> next turn.</note>")

    parts.append("</debug_turn_note>")
    return "\n".join(parts)


def format_completed_batch_note(calls, *, tag="completed_batch", guidance=None):
    guidance = guidance or (
        "The previous API batch executed successfully but did not call /done. "
        "Do not repeat these successful calls. Continue the task and use /done only "
        "when all requirements are complete."
    )
    return (
        f"<{tag}>\n"
        f"{guidance}\n"
        f"<successful_calls>{json.dumps(compact_calls_for_note(calls), ensure_ascii=False)}</successful_calls>\n"
        f"</{tag}>"
    )


def build_feedback_context(run_state, read_cache=None, max_chars=12000):
    if run_state is None:
        return {"success": False, "feedback": "", "trace": {}, "error": "Invalid run_state"}

    if read_cache is None:
        read_cache = {}

    try:
        trace = generate_trace(run_state)
    except Exception as e:
        return {"success": False, "feedback": "", "trace": {}, "error": f"Failed to generate trace: {str(e)}"}

    feedback_parts = []
    feedback_parts.append("<run_feedback>")
    
    # Summary
    feedback_parts.append("<summary>")
    feedback_parts.append(str(trace.get("summary", "")))
    feedback_parts.append("</summary>")

    # Reads
    feedback_parts.append("<reads>")
    if read_cache:
        for path, content in read_cache.items():
            c_type = infer_code_type(path, content)
            feedback_parts.append(f"<read_file path=\"{path}\" type=\"{c_type}\">")
            
            content_snippet = truncate_text(content, 4000, tail=False)
            feedback_parts.append("<content>")
            feedback_parts.append(content_snippet)
            feedback_parts.append("</content>")
            
            if c_type in ["py", "html", "react", "ts"]:
                try:
                    blocks = build_block_table(content, path, c_type, 10, 1)
                    if blocks:
                        feedback_parts.append("<block_table>")
                        for b in blocks:
                            row = (f"id={b.get('id', '')} type={b.get('type', '')} "
                                   f"name={b.get('name', '')} lines={b.get('start_line', '')}-{b.get('end_line', '')} "
                                   f"parent={b.get('parent', '')} depth={b.get('depth', '')} vars={b.get('vars_defined', '')}")
                            feedback_parts.append(row)
                        feedback_parts.append("</block_table>")
                except Exception:
                    pass
            feedback_parts.append("</read_file>")
    feedback_parts.append("</reads>")

    # Shells
    feedback_parts.append("<shell_outputs>")
    if getattr(run_state, 'shells', []):
        seen_shells = set()
        for sh in run_state.shells:
            cmd = sh.get('cmd', '')
            out = trim_shell_text(sh.get('output', ''), success=sh.get('success'))
            signature = (str(cmd), str(out))
            if signature in seen_shells:
                continue
            seen_shells.add(signature)
            feedback_parts.append(f"Command: {cmd}")
            feedback_parts.append(truncate_text(out, 2000, tail=True))
    feedback_parts.append("</shell_outputs>")

    # Writes
    feedback_parts.append("<writes>")
    if getattr(run_state, 'writes', []):
        for wr in run_state.writes:
            feedback_parts.append(str(wr))
    feedback_parts.append("</writes>")

    # Edits
    feedback_parts.append("<edits>")
    if getattr(run_state, 'edits', []):
        for ed in run_state.edits:
            feedback_parts.append(str(ed))
    feedback_parts.append("</edits>")

    # Verifier Decisions
    feedback_parts.append("<verifier_decisions>")
    if getattr(run_state, 'verifier_decisions', []):
        for vd in run_state.verifier_decisions:
            feedback_parts.append(str(vd))
    feedback_parts.append("</verifier_decisions>")

    # Metadata Refreshes
    feedback_parts.append("<metadata_refreshes>")
    if getattr(run_state, 'metadata_refreshes', []):
        for mr in run_state.metadata_refreshes:
            feedback_parts.append(str(mr))
    feedback_parts.append("</metadata_refreshes>")

    # Errors
    feedback_parts.append("<errors>")
    if getattr(run_state, 'errors', []):
        for err in run_state.errors:
            feedback_parts.append(str(err))
    feedback_parts.append("</errors>")

    feedback_parts.append("</run_feedback>")

    feedback_str = "\n".join(feedback_parts)
    feedback_str = truncate_text(feedback_str, max_chars, tail=True)

    return {
        "success": True,
        "feedback": feedback_str,
        "trace": trace,
        "error": None
    }

if __name__ == "__main__":
    from run_state import RunState
    
    run_state = RunState(task="demo feedback task")
    run_state.add_call({"url": "/test"})
    run_state.add_read("fake.py", True)
    run_state.add_shell("ls -l", True, "total 0")
    run_state.add_write("fake.py", True, "", "")
    run_state.add_edit("fake.py", True, "", [])
    run_state.add_verifier_decision("write", "fake.py", True, "ok")
    run_state.add_metadata_refresh("fake.py", True, "")
    run_state.add_error("demo", "demo error")
    
    read_cache = {
        "fake.py": "def foo():\n    pass\n"
    }
    
    result = build_feedback_context(run_state, read_cache, max_chars=8000)
    
    assert result["success"] is True, "Expected success to be True"
    fb = result["feedback"]
    assert "<run_feedback>" in fb
    assert "<summary>" in fb
    assert "<reads>" in fb
    assert "<read_file" in fb
    assert "<content>" in fb
    assert "<block_table>" in fb
    assert "<shell_outputs>" in fb
    assert "<errors>" in fb
    
    assert isinstance(result["trace"], dict), "Expected trace to be a dict"

    shell_result = build_shell_feedback_context(run_state, max_chars=8000)
    assert shell_result["success"] is True
    shell_fb = shell_result["feedback"]
    assert "<shell_outputs>" in shell_fb
    assert "total 0" in shell_fb
    assert "<read_file" not in shell_fb

    exec_result = {
        "results": [
            {
                "url": "/shell",
                "success": True,
                "payload": {"cmd": "pytest"},
                "output": {"output": "1 passed"},
            },
            {
                "url": "/subagent",
                "output": {
                    "subagent_result": {
                        "success": True,
                        "status": "completed",
                        "role": "review",
                        "mode": "process",
                        "summary": "found issue",
                        "artifacts": [],
                    }
                },
            },
        ]
    }
    shell_context, notes = merge_execution_turn_feedback(exec_result, run_state=run_state)
    assert "pytest" in shell_context
    assert 'success="true"' in shell_context
    assert "found issue" in notes

    failed_shell_batch = {
        "results": [
            {
                "url": "/shell",
                "success": False,
                "payload": {"cmd": "python fail.py"},
                "output": "",
                "error": "Traceback\nModuleNotFoundError\n[exit code 1]",
            },
            {
                "url": "/write",
                "success": False,
                "payload": {"path": "x.py"},
                "error": "write failed",
            },
        ]
    }
    failed_fb, _ = merge_execution_turn_feedback(failed_shell_batch, run_state=run_state)
    assert "fail.py" in failed_fb
    assert "ModuleNotFoundError" in failed_fb
    assert 'success="false"' in failed_fb

    ok_shell_failed_batch = {
        "status": "failed",
        "results": [
            {
                "url": "/shell",
                "success": True,
                "payload": {"cmd": "pytest -q"},
                "output": "1 passed",
            },
            {
                "url": "/write",
                "success": False,
                "error": "verify failed",
            },
        ],
    }
    ok_fb, _ = merge_execution_turn_feedback(ok_shell_failed_batch, run_state=run_state)
    assert "1 passed" in ok_fb
    assert 'success="true"' in ok_fb
    note = format_completed_batch_note([{"url": "/shell", "payload": {"cmd": "pytest"}}])
    assert "<completed_batch>" in note
    assert "pytest" in note

    partial_plan = [
        {"url": "/read", "payload": {"path": "a.py"}},
        {"url": "/edit", "payload": {"path": "a.py", "edit_fn": "def edit(c): return c"}},
        {"url": "/shell", "payload": {"cmd": "python t.py"}},
    ]
    debug_note = format_debug_turn_note(
        {
            "status": "failed",
            "results": [{"success": True}, {"success": False}],
            "failed_call": {"url": "/edit", "payload": {"path": "a.py"}},
            "failed_result": {"error": "boom"},
        },
        iteration=2,
        plan=partial_plan,
    )
    assert "<debug_turn_note" in debug_note
    assert "boom" in debug_note
    assert "executed_calls" in debug_note
    assert "/read" in debug_note
    assert "remaining_planned_calls" in debug_note
    assert "python t.py" in debug_note
    assert "continuity_guidance" in debug_note
    done_completed, done_remaining, done_idx = split_debug_plan_by_results(
        partial_plan,
        {"status": "done", "results": [{"success": True}]},
    )
    assert done_idx == -1

    print(fb)
    print("BUILD_FEEDBACK_CONTEXT SELF TEST PASSED")
