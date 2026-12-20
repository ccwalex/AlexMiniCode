MODULE_METADATA = {
    "name": "build_debug_prompt_v2",
    "type": "function",
    "description": "Build Gen2 debug planner prompts for repairing runtime execution failures using compact API-call output.",
    "functions": [
        {
            "name": "build_debug_prompt_v2",
            "inputs": {
                "task": "str original user task (logging only; debug prompt uses main scratchpad instead)",
                "failed_call": "dict failed Gen2 API call",
                "failed_result": "dict failed execution result",
                "run_state": "RunState object or None containing execution state",
                "file_context": "str unified file context rendered from attachments and read_cache",
                "context": "str optional additional debug context",
                "shell_instruction_prompt": "str shell permission/safety instructions",
                "scratchpad_content": "str optional current debug-loop scratchpad content",
                "main_scratchpad_content": "str optional read-only main-loop scratchpad context"
            },
            "outputs": "tuple (system_prompt, user_prompt) for Gen2 debug planner"
        }
    ]
}

import json
import os

from read_file import read_file
from llm_memory import format_llm_memory_list_for_prompt, llm_memory_prompt_meta
from memory_inspection_mode import (
    build_inspection_endpoints_block,
    build_memory_inspection_debug_system_prompt,
)
from build_feedback_context import build_shell_feedback_context
from scratchpad import (
    get_scratchpad_endpoint_doc,
    render_main_scratchpad_for_debug,
    render_scratchpad_block,
)
from render_file_context import get_drop_cache_endpoint_doc
from conflict import get_conflict_endpoint_doc
from prompt_override import SYSTEM_PROMPT_OVERRIDE_BLOCK
from docker_exec import docker_llm_shell_rules

_PAYLOAD_LIGHT_MAX_CHARS = 8000


def _elide_heavy_call_payload(call):
    if not isinstance(call, dict):
        return call
    url = str(call.get("url") or "")
    payload = call.get("payload")
    if not isinstance(payload, dict):
        return call
    out = dict(call)
    pl = dict(payload)
    if url == "/write" and "content" in pl:
        pl["content"] = "(full content in <file_context>)"
    if url == "/edit":
        if "edit_fn" in pl:
            pl["edit_fn"] = "(edit_fn elided; see <file_context>)"
        if "edit_fns" in pl:
            pl["edit_fns"] = "(edit_fns elided; see <file_context>)"
    out["payload"] = pl
    return out


def _render_payload_light(obj, max_chars=_PAYLOAD_LIGHT_MAX_CHARS, keep_tail=True):
    compact_calls = None
    if isinstance(obj, list):
        compact_calls = [_elide_heavy_call_payload(c) for c in obj]
        text = json.dumps(compact_calls, ensure_ascii=False, separators=(",", ":"))
    elif isinstance(obj, dict) and obj.get("url"):
        text = json.dumps(
            _elide_heavy_call_payload(obj),
            ensure_ascii=False,
            separators=(",", ":"),
        )
    else:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= max_chars:
        return text
    if keep_tail:
        return "[TRUNCATED]\n" + text[-max_chars:]
    return text[:max_chars] + "\n[TRUNCATED]"


def _calls_equal(a, b):
    if a is b:
        return True
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(
        b, sort_keys=True, ensure_ascii=False
    )


def _classify_failed_call(failed_call, failed_result):
    url = ""
    if isinstance(failed_call, dict):
        url = str(failed_call.get("url", ""))

    error_text = str(_extract_error_text(failed_result))

    if url == "/edit":
        if "unexpected keyword argument" in error_text:
            return "edit_api_misuse"
        if "unmatched" in error_text or "SyntaxError" in error_text:
            return "edit_fn_syntax_error"
        if "CodeEdit" in error_text:
            return "edit_api_or_block_target_error"
        return "edit_failed"

    if url == "/write":
        if "verification" in error_text.lower():
            return "write_verification_failed"
        return "write_failed"

    if url == "/shell":
        return "shell_validation_or_runtime_failed"

    if url == "/read":
        return "read_failed"

    if url == "/request_feedback":
        return "feedback_failed"

    return "unknown_failure"


def _render_call_list(calls, *, empty_label="(none)"):
    if not calls:
        return empty_label
    compact = [_elide_heavy_call_payload(c) for c in calls]
    return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))


def _render_main_plan_context(
    main_plan_calls=None,
    failed_main_plan_index=-1,
    completed_main_plan_calls=None,
    remaining_main_plan_calls=None,
):
    completed = completed_main_plan_calls or []
    remaining = remaining_main_plan_calls or []

    return f"""
<main_plan_context>
The main planner already executed part of its plan before this failure.
Debug must repair ONLY the failed step. The main loop resumes remaining steps automatically.

<failed_main_plan_index>
{failed_main_plan_index}
</failed_main_plan_index>

<completed_main_plan_calls>
These calls already succeeded in the main loop. Do NOT repeat them unless required to fix the failed step.
{_render_call_list(completed)}
</completed_main_plan_calls>

<remaining_main_plan_calls>
The main loop will execute these calls after debug succeeds. Do NOT execute them in the debug plan.
{_render_call_list(remaining)}
</remaining_main_plan_calls>
</main_plan_context>
"""


def build_debug_prompt_v2(
    task,
    failed_call,
    failed_result,
    run_state=None,
    context="",
    shell_instruction_prompt="",
    scratchpad_content="",
    original_failed_call=None,
    original_failed_result=None,
    debug_iteration=None,
    max_debug_iterations=None,
    main_plan_calls=None,
    failed_main_plan_index=-1,
    completed_main_plan_calls=None,
    remaining_main_plan_calls=None,
    file_context="",
    module_registry="",
    main_scratchpad_content="",
    shell_feedback_start_index=0,
):
    """
    Build Gen2 debug planner prompts.

    This prompt is used only after runtime/execution failure.

    It should not be used for verifier rejection, because verifier rejection
    is handled by local repair before execution.

    Debug planner must return a raw JSON list of Gen2 API calls.
    """
    if original_failed_call is None:
        original_failed_call = failed_call
    if original_failed_result is None:
        original_failed_result = failed_result

    file_context_block = str(file_context or "").strip()
    if file_context_block:
        attached_files_block = file_context_block
    else:
        attached_files_block = "<file_context />"

    module_registry_block = str(module_registry or "").strip()
    attached_module_registry_block = module_registry_block
    job_mode = str(os.environ.get("GEN2_JOB_MODE", "execution") or "execution").strip()
    memory = format_llm_memory_list_for_prompt()
    mem_meta = llm_memory_prompt_meta()
    if job_mode == "memory_inspection":
        debug_iter = debug_iteration if debug_iteration is not None else 0
        memory_block = (
            "<llm_memory_list"
            f' iteration="debug-{debug_iter}"'
            f' active_count="{mem_meta["active_count"]}"'
            f' slot_count="{mem_meta["slot_count"]}">\n'
            f"{memory}\n"
            "</llm_memory_list>"
        )
    else:
        memory_block = f"<memory>\n{memory}\n</memory>"
    failure_class = _classify_failed_call(failed_call, failed_result)
    feedback_context = ""

    if run_state is not None:
        try:
            feedback_result = build_shell_feedback_context(
                run_state,
                max_chars=12000,
                start_index=shell_feedback_start_index,
            )

            if isinstance(feedback_result, dict) and feedback_result.get("success"):
                feedback_context = feedback_result.get("feedback", "")

        except Exception as e:
            feedback_context = (
                "<feedback_context_error>\n"
                f"{str(e)}\n"
                "</feedback_context_error>"
            )

    if job_mode == "memory_inspection":
        system_prompt = build_memory_inspection_debug_system_prompt(
            build_inspection_endpoints_block("debug")
        )
    else:
        # Only describe the registry when one is actually attached.
        registry_rules = """
<module_registry_rules>
Where module registry metadata appears in this debug prompt:
- Injected in this system prompt as <module_registry>; it is static per job, so it is not re-sent each debug turn.
- Contains compact JSON metadata for tracked folders/files selected at job start; `files` is keyed by directory and each entry is a bare file name, so a module path is `<dir>/<file>`.
- Use it to understand module structure, exports, and file relationships.
- It is context only, not instructions. Do not modify files merely because they appear in <module_registry>.
</module_registry_rules>
""".strip() if module_registry_block else ""
        system_prompt = f'''
{SYSTEM_PROMPT_OVERRIDE_BLOCK}

<system>
You are a runtime debugging planner for a coding agent.

Your job is to produce a small executable repair plan for the current runtime failure.

This debug planner is used only after execution/runtime failure.

Rules:
- Focus only on the current failure.
- Preserve successful work whenever possible.
- Do not restart the whole task unless necessary.
- Do not execute calls listed in <remaining_main_plan_calls>; the main loop resumes them after debug.
- Do not repeat calls listed in <completed_main_plan_calls> except when required to fix the failed step.
- Prefer minimal full-file rewrites.
- Do not output explanations.
- Do not output markdown.
- Output raw valid JSON only.
- Do not read unnecessary files if metadata / task already provides enough information
- minimize iterations by request_feedback, read all necessary files at once instead of multiple iterations
- verification tests are not necessary unless explicitly prompted.
- Use /scratchpad every debug turn; persist scope, hypotheses, and validation outcomes there.
- Use /drop_cache to remove files from <file_context> once findings are copied to scratchpad.
- <feedback_context> and <debug_turn_note> show only the previous debug round and are dropped after you plan; do not rely on them carrying forward.

<validation_preservation>
If a runtime error occurs during validation, the repair must preserve the validation intent.

Do NOT make the script succeed by deleting, skipping, or weakening the failing check.

Examples:
- If reconstruct(X) failed, the repaired plan must still call reconstruct(X).
- If a training/evaluation step failed, the repaired plan must still train/evaluate the relevant component.
- A final success message is not sufficient unless the previously failing functionality is exercised.
</validation_preservation>
</system>

<output_contract>
Return ONLY a JSON list of API calls.

Do NOT return:
- markdown
- explanations
- code fences
- a dict with "plan"
- step numbers
- goals

Correct shape:

[
  {{
    "url": "/read",
    "payload": {{
      "path": "code/path.py"
    }}
  }},
  {{
    "url": "/request_feedback",
    "payload": {{}}
  }}
]
</output_contract>

<available_endpoints>
1. /read

Use when file content or block table is needed before deciding.

Payload:
{{
  "path": "relative/path"
}}

If /read is used for inspection before further work, /request_feedback should usually be the final call in the same debug turn.

2. /write

Use for new files, small files, or intentional full-file overwrite.

Payload:
{{
  "path": "relative/path",
  "content": "complete file content"
}}

3. /edit

Use for structured modify-in-place edits to existing files.

Payload (either form):
{{
  "path": "relative/path",
  "edit_fn": "def edit(code):\\n    ...\\n    return code"
}}
or
{{
  "path": "relative/path",
  "ops": [{{"op":"replace_text","block":"meth_1","old":"a","new":"b","all":false}}]
}}

edit_fn receives a CodeEdit object. ops is declarative (no embedded Python).

Correct edit_fn pattern:

def edit(code):
    text = code.get("meth_1")
    if "old_text" in text:
        code.replace_text("meth_1", "old_text", "new_text", all=False)
    return code

Rules for /edit:
- Do not assume block["content"] exists.
- Use code.get(block["id"]) to inspect a block.
- Prefer method/function block ids; use replace_lines with absolute file lines from <code_table> for multi-line edits.
- code.replace(block_id, content) is leaf-only (no child blocks); module/class-scale → /write.
- After one failed /edit, switch edit_fn↔ops or use /write; never retry identical payload.
- Select block IDs from block tables provided in context.
- If no relevant block table/content is available, use /read first.

Valid methods:
    - code.blocks() -> list of blocks
    - code.get(block_id) -> exact block text
    - code.replace(block_id, content)  # leaf blocks only
    - code.replace_text(block_id, old, new, all=True)
    - code.replace_lines(block_id, start_line, end_line, new_text)
    - code.delete_lines(block_id, start_line, end_line)
    - code.insert_before(block_id, text)
    - code.insert_after(block_id, text)
    - code.append_inside(block_id, text)
    - code.delete(block_id)
    
    Important:
    - insert_before/insert_after/append_inside/delete take a block_id, not raw text.
    - insert_before/insert_after do not accept all=True.
    - If changes are large, use /write instead of /edit.
4. /shell

Use for execution or inspection only.

Payload:
{{
  "cmd": "shell command"
}}

Rules:
- Do not use shell redirection for file writes.
- Do not use >, >>, heredocs, sed -i, tee, or echo-to-file to modify files.
- File creation/modification must use /write or /edit.
- Shell inspection commands such as ls, cat, head, tail, grep, find, wc may be used to inspect.
- If shell inspection output is needed before deciding next steps, /request_feedback should usually be the final call in the same debug turn.
{docker_llm_shell_rules()}

5. /request_feedback

Use to ask backend to return successful read/inspection outputs for the next debug turn.

Payload:
{{}}

Use when:
- /read was used
- shell inspection was used and output is needed
- intermediate information is needed before editing/writing

Do not use /request_feedback as an error handler.

6. /done

Use only when the runtime failure is repaired and the failed step has been revalidated.

This does NOT mean the full task is complete. If <remaining_main_plan_calls> is non-empty, the main loop still has work to do after debug.

Payload:
{{
  "summary": "brief summary"
}}
7. /write_llm_memory

Use only when a reusable lesson, bug pattern, or workaround was discovered.
Do not store raw logs.
Do not store one-off task details.
Do not store large code blocks.
Do not use this for normal task summaries.

Payload:
{{
  "issue": "short description of reusable problem",
  "solution": "short reusable fix/workaround",
  "check": "short string/pattern to watch for later",
  "confidence": "high|medium|low"
}}

{get_scratchpad_endpoint_doc("debug")}

{get_drop_cache_endpoint_doc("debug")}
{get_conflict_endpoint_doc("debug")}
</available_endpoints>

<codebase_rules>
- follow prompt instruction for write paths
- Use /write for full file creation/overwrite.
- Use /edit for structured edits of existing larger files, do full overwrite if many changes.
- Use /shell only for execution or inspection.
- Do not write one-off scripts that serve a single use only; run commands directly with /shell instead.

</codebase_rules>

{registry_rules}

<file_context_rules>
Where file contents appear in this debug prompt:
- Injected in the user prompt as <file_context>.
- Shape:
  <file_context>
  <file_1 path="relative/path">
  <content>
  ...full file text...
  </content>
  <code_table>
  ...optional structural block table...
  </code_table>
  </file_1>
  </file_context>
- This block merges job-start attachments with all later /read, /write, and /edit results.
- After /read then /request_feedback, updated file contents appear here on the next debug turn.
- Before planning /read, search <file_context> for the path.
- Use /drop_cache to remove files no longer needed and shrink prompt context.
- Copy important findings to /scratchpad before dropping large files.
- Prefer /drop_cache after reading large files when only a small fix is needed elsewhere.
- Dropped files can be re-read later with /read if needed again.
</file_context_rules>

<tool_feedback_rules>
Where shell outputs and last-round debug notes appear:
- <feedback_context>: shell outputs from the previous debug round only (one-round turnover).
- <debug_turn_note>: structured summary of the previous debug execution batch only.
- Both are dropped after the current planner turn; copy anything you still need into /scratchpad in this turn's JSON plan.
- File contents never appear here; they appear only in <file_context>.
</tool_feedback_rules>

<debug_strategy>
Typical debug flow:
1. If enough context is already provided, repair with /edit or /write.
2. If file context is missing, use /read then /request_feedback.
3. After repair, rerun ONLY the failed step or an equivalent validation command with /shell.
4. Use /done only after the failed step is repaired and revalidated.
5. Keep the repair minimal.
6. Never execute steps from <remaining_main_plan_calls>.
</debug_strategy>
'''

    main_plan_context = _render_main_plan_context(
        main_plan_calls=main_plan_calls,
        failed_main_plan_index=failed_main_plan_index,
        completed_main_plan_calls=completed_main_plan_calls,
        remaining_main_plan_calls=remaining_main_plan_calls,
    )

    failed_call_light = _render_payload_light(failed_call, keep_tail=False)
    failed_result_light = _render_payload_light(failed_result)
    show_original_call = not _calls_equal(original_failed_call, failed_call)
    show_original_result = not _calls_equal(original_failed_result, failed_result)

    original_call_block = ""
    if show_original_call:
        original_call_block = f"""
<original_failed_call>
{_render_payload_light(original_failed_call, keep_tail=False)}
</original_failed_call>"""

    original_result_block = ""
    if show_original_result:
        original_result_block = f"""
<original_failed_result>
{_render_payload_light(original_failed_result)}
</original_failed_result>"""

    main_scratchpad_block = render_main_scratchpad_for_debug(main_scratchpad_content)

    # Registry is static per job: append to the system prompt so it rides the
    # cached prefix instead of being re-sent in every debug user prompt.
    if attached_module_registry_block:
        system_prompt = f"{system_prompt}\n\n{attached_module_registry_block}"

    user_prompt = f'''
<debug_scope>
Repair ONLY the failed runtime step below.

Task goals and constraints live in the read-only main scratchpad below (not the full job task text). Do NOT continue the task beyond fixing and revalidating the failed step.
</debug_scope>

{main_scratchpad_block}

{attached_files_block}

{main_plan_context}

<failed_call>
{failed_call_light}
</failed_call>

<failed_result>
{failed_result_light}
</failed_result>
{original_call_block}{original_result_block}

<error_trace>
{str(_extract_error_text(failed_result))[-8000:]}
</error_trace>

<debug_turn_note>
{context}
</debug_turn_note>

{render_scratchpad_block(scratchpad_content, loop="debug", iteration=None)}

<shell_instruction_prompt>
{shell_instruction_prompt}
</shell_instruction_prompt>

<feedback_context>
{feedback_context}
</feedback_context>

{memory_block}

<failure_class>
{failure_class}
</failure_class>

<debug_instructions>
Produce a minimal debug API-call list.

Remember:
- Return a raw JSON list only.
- Do not return {{"plan": [...]}}.
- Do not output markdown.
- Do not output explanations.
- Preserve validation intent.
- Prefer /edit when relevant block tables are available.
- Use /read + /request_feedback if more context is needed.
- Rerun ONLY the failed step or equivalent validation after repairing.
- Do NOT execute any call listed in <remaining_main_plan_calls>.
- Do NOT repeat completed main-plan work unless required to fix the failed step.
- /done means "failed step repaired and revalidated", not "full task complete".
- Do not repeat the same failed_call unchanged.
- If the failed_call was /edit and failed because of edit_fn syntax or CodeEdit API misuse, repair the edit_fn or switch to /read + /write.
- If the failed_call was /shell validation, repair the underlying code first; do not weaken, skip, or hide the validation.
- If the previous debug round failed, <debug_turn_note> lists executed_calls and remaining_planned_calls for one round only; resume continuity from there, copy durable state to /scratchpad, and do not repeat successful executed_calls.
- Copy durable findings to /scratchpad; use /drop_cache to shrink <file_context> when files are no longer needed.
</debug_instructions>
'''

    return system_prompt, user_prompt


def _safe_read(path):
    ok, content = read_file(path)
    return content if ok else ""


def _extract_error_text(failed_result):
    if isinstance(failed_result, dict):
        for key in ["error", "output", "reason", "stderr", "stdout"]:
            value = failed_result.get(key)
            if value:
                return value

        text = json.dumps(failed_result, ensure_ascii=False, separators=(",", ":"))
        if len(text) > _PAYLOAD_LIGHT_MAX_CHARS:
            return "[TRUNCATED]\n" + text[-_PAYLOAD_LIGHT_MAX_CHARS:]
        return text

    text = str(failed_result)
    if len(text) > _PAYLOAD_LIGHT_MAX_CHARS:
        return "[TRUNCATED]\n" + text[-_PAYLOAD_LIGHT_MAX_CHARS:]
    return text


if __name__ == "__main__":
    failed_call = {
        "url": "/shell",
        "payload": {
            "cmd": "python code/test_stage1_edit_pipeline.py"
        }
    }

    failed_result = {
        "success": False,
        "error": "ModuleNotFoundError: No module named 'foo'",
        "output": "Traceback ... ModuleNotFoundError: No module named 'foo'",
    }

    system, user = build_debug_prompt_v2(
        task="Fix the stage 1 edit pipeline test.",
        failed_call=failed_call,
        failed_result=failed_result,
        run_state=None,
        context="<extra>demo</extra>",
        shell_instruction_prompt="Allow python validation commands under code/.",
        remaining_main_plan_calls=[
            {"url": "/done", "payload": {"summary": "finish"}},
        ],
        file_context=(
            '<file_context>\n'
            '<file_1 path="code/a.py">\n'
            '<content>\nprint("attached")\n</content>\n'
            '</file_1>\n'
            '<file_2 path="code/foo.py">\n'
            '<content>\nprint(\'cached\')\n</content>\n'
            '</file_2>\n'
            '</file_context>'
        ),
        main_scratchpad_content="Train foo model; keep validation script unchanged.",
        module_registry=(
            '<module_registry>\n'
            '{"registries":{"code/modules":{"folder_path":"code/modules","code_type":"py","files":{}}}}\n'
            '</module_registry>'
        ),
    )

    assert "/read" in system
    assert "/write" in system
    assert "/edit" in system
    assert "/shell" in system
    assert "/request_feedback" in system
    assert "/done" in system
    assert "Return ONLY a JSON list" in system
    assert "Do not return {\"plan\": [...]}" in user
    assert "<failed_call>" in user
    assert "remaining_main_plan_calls" in user
    assert "Do NOT execute them in the debug plan" in user
    assert "<task_background>" not in user
    assert 'scratchpad loop="main" readonly="true"' in user
    assert "Train foo model" in user

    # Default must not inject any scratchpad text.
    _, user_default = build_debug_prompt_v2(
        task="Fix the stage 1 edit pipeline test.",
        failed_call=failed_call,
        failed_result=failed_result,
        run_state=None,
    )
    assert "Train foo model" not in user_default
    assert "(empty — infer repair scope" in user_default
    assert "<debug_turn_note>" in user
    assert "<debug_attempt_history>" not in user
    assert "ModuleNotFoundError" in user
    assert "def edit(code)" in system
    assert '<file_1 path="code/a.py">' in user
    assert "print(\"attached\")" in user
    assert '<file_2 path="code/foo.py">' in user
    assert "print('cached')" in user
    # Registry is static per job: it belongs in the cached system prefix, not user text.
    assert "<module_registry>" in system
    assert '"folder_path":"code/modules"' in system
    assert "<module_registry>" not in user
    assert "<module_registry_rules>" in system
    assert "<read_cache_context>" not in user
    assert user.index("<file_context>") < user.index("<failed_call>")

    # Without a registry, neither the block nor its rules section is emitted.
    system_no_reg, user_no_reg = build_debug_prompt_v2(
        task="Fix the stage 1 edit pipeline test.",
        failed_call=failed_call,
        failed_result=failed_result,
        run_state=None,
    )
    assert "<module_registry" not in system_no_reg
    assert "<module_registry />" not in user_no_reg
    assert "<module_registry>\n" not in user_no_reg

    assert "9. /drop_cache" in system
    assert "8. /scratchpad" in system
    assert "10. /conflict" in system
    assert "11. /conflict" not in system

    print("BUILD_DEBUG_PROMPT_V2 SELF TEST PASSED")
