"""Prompts and helpers for memory_inspection jobs (prune llm_memory via /drop_memory)."""

from __future__ import annotations

import os

from build_prompt_v2 import _build_endpoints_block
from llm_memory import format_llm_memory_list, llm_memory_prompt_meta, load_llm_memory
from prompt_override import SYSTEM_PROMPT_OVERRIDE_BLOCK
from scratchpad import render_scratchpad_block
from subagent_capabilities import allowed_endpoints, normalize_subagent_role

MEMORY_INSPECTION_DEFAULT_TASK = (
    "Self-inspect standing llm_memory: find redundant, outdated, or incorrect "
    "lessons; verify against the codebase with /read, /shell, and review /subagent "
    "as needed; drop bad entries with /drop_memory using the listed indices; "
    "optionally add a consolidated lesson via /write_llm_memory; finish with /done."
)

DROP_MEMORY_ENDPOINT_DOC = """
/drop_memory

Remove llm_memory entries by stable index from <llm_memory_list>.
Indices do not change when other entries are dropped; dropped slots are tombstoned.

Payload:
{
  "indices": [0, 3]
}

Rules:
- Use only indices shown in the current <llm_memory_list>.
- Do not use /write or /edit on agent_memory/reasoning/llm_memory.json.
- Verify an entry is wrong or redundant before dropping.
"""

MEMORY_INSPECTION_SYSTEM_RULES = """
<memory_inspection_rules>
- You are pruning standing LLM memory, not implementing product features.
- The numbered <llm_memory_list> is authoritative for droppable indices.
- Confirm redundancy, obsolescence, or incorrect advice with tools before /drop_memory.
- Do not drop entries based on guesswork alone.
- Do not rewrite llm_memory.json via /write or /edit; use /drop_memory and /write_llm_memory only.
- After drops, the same index numbers remain stable; each planner turn reloads
  <llm_memory_list> from disk (drops disappear, new /write_llm_memory entries appear).
- Use review /subagent to survey the codebase when lessons reference multiple files.
- /done finishes inspection; summarize what was dropped and why.
</memory_inspection_rules>
"""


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
        try:
            _child_role = normalize_subagent_role(
                os.environ.get("AGENT_SUBAGENT_ROLE", "review")
            )
        except ValueError:
            _child_role = "review"
        if _child_role == "implement":
            subagent_output_rules = (
                "<subagent_output_rules>\n"
                "You are an implement subagent. Execute only the parent checklist.\n"
                "</subagent_output_rules>"
            )
        else:
            subagent_output_rules = (
                "<subagent_output_rules>\n"
                "You are a review subagent. Survey/read/shell; return findings; end with /done.\n"
                "</subagent_output_rules>"
            )
        return subagent_doc, subagent_output_rules, allowed_endpoints(_child_role)

    subagent_doc = """
/subagent

Delegate isolated survey or mechanical work. Review and implement roles allowed.

Payload:
{
  "task": "self-contained brief",
  "role": "review|implement",
  "files": ["paths/needed.py"],
  "timeout_seconds": 1200
}

Rules:
- Trailing batch before optional /request_feedback.
- Review for codebase verification; implement only for mechanical checks.
"""
    return subagent_doc, subagent_output_rules, None


def build_memory_inspection_prompts(
    task: str,
    context: str = "",
    scratchpad_content: str = "",
    iteration=None,
    file_context: str = "",
    execution_notes: str = "",
    user_notes: str = "",
) -> tuple[str, str]:
    subagent_doc, subagent_output_rules, subagent_allowed = _subagent_blocks()
    endpoints_block = _build_endpoints_block(subagent_allowed, subagent_doc, "main")
    endpoints_block = f"{endpoints_block}\n\n{DROP_MEMORY_ENDPOINT_DOC.strip()}"

    system_prompt = f"""
{SYSTEM_PROMPT_OVERRIDE_BLOCK}

<system>
You are a coding agent running a standing llm_memory self-inspection job.

Your job is to produce a complete executable action plan as a list of API calls
to audit and prune llm_memory.
Remove those that are outdated, incorrect, or redundant.
If multiple similar lessons are present, summarize the pattern, write a new entry and drop all the duplicates.

Rules:
- Return raw valid JSON only.
- Do not output markdown or explanations.
- Do not wrap JSON in code fences.
- Prefer /read, /shell, and review /subagent to validate whether lessons still apply.
- Use /drop_memory only for indices listed in <llm_memory_list>.
</system>

<output_format>
Return ONLY a JSON list of calls. Same shape as execution jobs.
</output_format>

<endpoints>
{endpoints_block}
</endpoints>

<codebase_rules>
- All paths are project-root-relative.
- Do not modify agent/ unless explicitly required to fix memory about agent itself.
- Use /shell for inspection and validation commands from project root.
</codebase_rules>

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