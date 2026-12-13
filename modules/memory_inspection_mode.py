"""Prompts and helpers for memory_inspection jobs (prune llm_memory via /drop_memory)."""

from __future__ import annotations

import os

from llm_memory import format_llm_memory_list, llm_memory_prompt_meta, load_llm_memory
from prompt_override import SYSTEM_PROMPT_OVERRIDE_BLOCK
from scratchpad import render_scratchpad_block
from subagent_capabilities import allowed_endpoints

MEMORY_INSPECTION_DEFAULT_TASK = (
    "Self-inspect standing llm_memory: drop redundant, outdated, or incorrect "
    "lessons using /drop_memory (stable indices from <llm_memory_list>); verify "
    "with /read, /shell, and review /subagent when needed; optionally consolidate "
    "via /write_llm_memory; finish with /done."
)

DROP_MEMORY_ENDPOINT_DOC = """
{"url": "/drop_memory", "payload": {"indices": [int, ...]}}
Stable slots from <llm_memory_list>; tombstoned entries stay hidden on reload.
"""

INSPECTION_SUBAGENT_DOC = (
    '{"url": "/subagent", "payload": {"task": str, "role": "review", "files": [paths], '
    '"timeout_seconds": int}} (review-only; implement disabled)'
)

MEMORY_INSPECTION_SYSTEM_RULES = """
<memory_inspection_rules>
- Prune LLM memory only; do not edit product code or llm_memory.json by hand.
- Use indices from the current <llm_memory_list>; confirm before /drop_memory.
- Lists reload from disk each turn (drops hidden, new /write_llm_memory entries appear).
</memory_inspection_rules>
"""


def build_inspection_endpoints_block(loop: str = "main") -> str:
    """Compact endpoint list for memory_inspection (no /write or /edit)."""
    _ = loop  # same block for main and debug
    parts = [
        '1. {"url": "/read", "payload": {"path": "relative/path"}}',
        '2. {"url": "/shell", "payload": {"cmd": "..."}} inspect/validate only; no shell file writes',
        f"3. {INSPECTION_SUBAGENT_DOC}",
        '4. {"url": "/request_feedback", "payload": {}} final call when reads/shell output is needed',
        '5. {"url": "/done", "payload": {"summary": str}}',
        '6. {"url": "/write_llm_memory", "payload": {"issue", "solution", "check" optional}}',
        "7. " + DROP_MEMORY_ENDPOINT_DOC.strip().replace("\n", " "),
        '8. {"url": "/scratchpad", "payload": {"action": "read|set|append|clear", "content": "..."}}',
        '9. {"url": "/drop_cache", "payload": {"paths": ["rel/path"]}} shrink <file_context> only',
    ]
    return "\n\n".join(parts)


def default_inspection_task(user_notes: str = "") -> str:
    notes = str(user_notes or "").strip()
    if notes:
        return f"{MEMORY_INSPECTION_DEFAULT_TASK}\n\n<user_request>\n{notes}\n</user_request>"
    return MEMORY_INSPECTION_DEFAULT_TASK


def _subagent_blocks():
    subagent_doc = ""
    subagent_output_rules = ""
    try:
        subagent_depth = max(0, int(os.environ.get("AGENT_SUBAGENT_DEPTH", "0") or 0))
    except Exception:
        subagent_depth = 0
    if subagent_depth >= 1:
        subagent_output_rules = (
            "<subagent_output_rules>\n"
            "Review subagent: read/shell survey only; /done with findings.\n"
            "</subagent_output_rules>"
        )
        return subagent_doc, subagent_output_rules, allowed_endpoints("review")

    return "", subagent_output_rules, None


def build_memory_inspection_prompts(
    task: str,
    context: str = "",
    scratchpad_content: str = "",
    iteration=None,
    file_context: str = "",
    execution_notes: str = "",
    user_notes: str = "",
) -> tuple[str, str]:
    _subagent_doc, subagent_output_rules, _subagent_allowed = _subagent_blocks()
    endpoints_block = build_inspection_endpoints_block("main")

    system_prompt = f"""
{SYSTEM_PROMPT_OVERRIDE_BLOCK}

<system>
Memory inspection planner: audit <llm_memory_list>, drop bad entries with /drop_memory,
optionally add consolidated lessons with /write_llm_memory. Read/shell/review-subagent only.
Return raw JSON list of API calls only (no markdown or fences).
Each item must use "url" (not "path") and a nested "payload".
Do not return a bare list of integers. Wrap drops as /drop_memory calls.
</system>

<output_format>
Return ONLY a JSON list of API-call objects. Do not wrap in {{"plan": ...}} or {{"calls": ...}}.

Example:
[
  {{"url": "/drop_memory", "payload": {{"indices": [2, 5]}}}},
  {{"url": "/done", "payload": {{"summary": "dropped stale entries 2 and 5"}}}}
]
</output_format>

<endpoints>
{endpoints_block}
</endpoints>

{MEMORY_INSPECTION_SYSTEM_RULES}

{subagent_output_rules}
""".strip()

    user_parts = []
    memory_data = load_llm_memory()
    mem_meta = llm_memory_prompt_meta(memory_data)
    memory_list = format_llm_memory_list(memory_data)
    iter_attr = f' iteration="{iteration}"' if iteration is not None else ""
    user_parts.append(
        "<llm_memory_list"
        f'{iter_attr} active_count="{mem_meta["active_count"]}"'
        f' slot_count="{mem_meta["slot_count"]}">'
    )
    user_parts.append(memory_list)
    user_parts.append("</llm_memory_list>")

    notes = str(user_notes or "").strip()
    if notes:
        user_parts.append("<user_notes>")
        user_parts.append(notes)
        user_parts.append("</user_notes>")

    scratchpad_block = render_scratchpad_block(
        scratchpad_content,
        loop="main",
        iteration=iteration,
    )
    if scratchpad_block:
        user_parts.append(scratchpad_block)

    user_parts.append("<current_task>")
    user_parts.append(str(task).strip())
    user_parts.append("</current_task>")

    if file_context and str(file_context).strip():
        user_parts.append(str(file_context).strip())

    if execution_notes and str(execution_notes).strip():
        user_parts.append("<execution_notes>")
        user_parts.append(str(execution_notes).strip())
        user_parts.append("</execution_notes>")

    if context and context.strip():
        user_parts.append("<tool_feedback_context>")
        user_parts.append(context.strip())
        user_parts.append("</tool_feedback_context>")
    else:
        user_parts.append("<tool_feedback_context />")

    user_prompt = "\n\n".join(user_parts)
    return system_prompt, user_prompt


def build_memory_inspection_debug_system_prompt(endpoints_block: str) -> str:
    return f"""
{SYSTEM_PROMPT_OVERRIDE_BLOCK}

<system>
Memory inspection debug planner: repair the failed runtime step only.
Allowed: read, shell, review /subagent, scratchpad, drop_cache, write_llm_memory, drop_memory, request_feedback, done.
No /write or /edit. Return raw JSON list of API-call objects only (not a bare index list).
</system>

<output_contract>
Return ONLY a JSON list of API calls (no markdown or fences).
</output_contract>

<available_endpoints>
{endpoints_block}
</available_endpoints>

<debug_strategy>
1. Gather context with /read or /shell if needed, then /request_feedback.
2. Retry or adjust the failed allowed call; keep changes minimal.
3. /done when the failed step is fixed.
</debug_strategy>
""".strip()


MODULE_METADATA = {
    "name": "memory_inspection_mode",
    "type": "function",
    "description": "Build prompts for memory_inspection Gen2 jobs.",
    "functions": [
        {
            "name": "build_memory_inspection_prompts",
            "inputs": {"task": "str"},
            "outputs": "tuple (system_prompt, user_prompt)",
        },
    ],
}