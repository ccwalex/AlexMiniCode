"""Load, format, append, and tombstone-drop entries in llm_memory.json."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any

# Lines emitted by older format_llm_memory_list versions (may be embedded in stored fields).
_LEGACY_PROMPT_METADATA_LINE = re.compile(
    r"^\s*(?:confidence|created_at)\s*:.*\s*$",
    re.IGNORECASE,
)

from cfg import CFG

LLM_MEMORY_REL = "agent_memory/reasoning/llm_memory.json"


def llm_memory_path() -> str:
    return os.path.join(CFG.PROJECT_ROOT, LLM_MEMORY_REL)


def load_llm_memory() -> list:
    path = llm_memory_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = []
    if not isinstance(data, list):
        data = []
    return data


def save_llm_memory(data: list) -> None:
    path = llm_memory_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, indent=2, ensure_ascii=False, fp=f)


def is_dropped(entry: Any) -> bool:
    return isinstance(entry, dict) and bool(entry.get("dropped"))


def active_indices(data: list) -> list[int]:
    return [i for i, e in enumerate(data) if isinstance(e, dict) and not is_dropped(e)]


def llm_memory_prompt_meta(data: list | None = None) -> dict:
    """Summary stats for tagging prompts (always reads disk when data is omitted)."""
    if data is None:
        data = load_llm_memory()
    active = active_indices(data)
    return {
        "slot_count": len(data),
        "active_count": len(active),
        "active_indices": active,
    }


def strip_legacy_memory_prompt_lines(text: str) -> str:
    """Backward compat: drop confidence/created_at lines from text if present."""
    raw = str(text or "")
    if not raw.strip():
        return ""
    kept: list[str] = []
    for line in raw.splitlines():
        if _LEGACY_PROMPT_METADATA_LINE.match(line):
            continue
        kept.append(line.rstrip())
    while kept and not kept[-1].strip():
        kept.pop()
    return "\n".join(kept)


def format_llm_memory_list_for_prompt() -> str:
    """Always reload from disk — use for every planner loop iteration."""
    return format_llm_memory_list(load_llm_memory())


def format_llm_memory_list(data: list | None = None) -> str:
    """Numbered list of active entries with stable indices (gaps for dropped)."""
    if data is None:
        data = load_llm_memory()
    lines: list[str] = []
    for i, entry in enumerate(data):
        if not isinstance(entry, dict) or is_dropped(entry):
            continue
        issue = strip_legacy_memory_prompt_lines(entry.get("issue", ""))
        solution = strip_legacy_memory_prompt_lines(entry.get("solution", ""))
        check = strip_legacy_memory_prompt_lines(str(entry.get("check") or ""))
        lines.append(f"[{i}] issue: {issue}")
        lines.append(f"    solution: {solution}")
        if check:
            lines.append(f"    check: {check}")
        lines.append("")
    if not lines:
        return "(no active llm_memory entries)"
    return "\n".join(lines).rstrip()


def list_entries_public(data: list | None = None) -> list[dict]:
    """All slots with index and dropped flag for API preview."""
    if data is None:
        data = load_llm_memory()
    out: list[dict] = []
    for i, entry in enumerate(data):
        if not isinstance(entry, dict):
            continue
        row = {"index": i, "dropped": bool(entry.get("dropped"))}
        if not row["dropped"]:
            row["issue"] = strip_legacy_memory_prompt_lines(entry.get("issue", ""))
            row["solution"] = strip_legacy_memory_prompt_lines(entry.get("solution", ""))
            row["check"] = strip_legacy_memory_prompt_lines(entry.get("check", ""))
            row["confidence"] = entry.get("confidence", "medium")
            row["created_at"] = entry.get("created_at", "")
        out.append(row)
    return out


def append_llm_memory_item(
    issue: str,
    solution: str,
    check: str = "",
    confidence: str = "medium",
) -> dict:
    data = load_llm_memory()
    item = {
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "issue": str(issue).strip(),
        "solution": str(solution).strip(),
        "check": str(check).strip(),
        "confidence": str(confidence or "medium").strip(),
    }
    data.append(item)
    save_llm_memory(data)
    return {
        "success": True,
        "path": LLM_MEMORY_REL,
        "item": item,
        "index": len(data) - 1,
    }


def drop_llm_memory(indices: list) -> dict:
    if not indices:
        return {
            "success": False,
            "error": "indices must be a non-empty list",
            "path": LLM_MEMORY_REL,
        }
    data = load_llm_memory()
    normalized: list[int] = []
    for raw in indices:
        if not isinstance(raw, int):
            return {
                "success": False,
                "error": f"index must be int, got {type(raw).__name__}",
                "path": LLM_MEMORY_REL,
            }
        if raw < 0:
            return {
                "success": False,
                "error": f"index {raw} must be >= 0",
                "path": LLM_MEMORY_REL,
            }
        normalized.append(raw)

    # dedupe while preserving order
    seen: set[int] = set()
    unique: list[int] = []
    for idx in normalized:
        if idx not in seen:
            seen.add(idx)
            unique.append(idx)

    dropped_items: list[dict] = []
    for idx in unique:
        if idx >= len(data):
            return {
                "success": False,
                "error": f"index {idx} out of range (len={len(data)})",
                "path": LLM_MEMORY_REL,
            }
        entry = data[idx]
        if not isinstance(entry, dict):
            return {
                "success": False,
                "error": f"index {idx} is not a valid memory entry",
                "path": LLM_MEMORY_REL,
            }
        if is_dropped(entry):
            return {
                "success": False,
                "error": f"index {idx} is already dropped",
                "path": LLM_MEMORY_REL,
            }
        entry = dict(entry)
        entry["dropped"] = True
        entry["dropped_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        data[idx] = entry
        dropped_items.append({"index": idx, "issue": entry.get("issue", "")})

    save_llm_memory(data)
    remaining = len(active_indices(data))
    return {
        "success": True,
        "path": LLM_MEMORY_REL,
        "dropped": dropped_items,
        "remaining_active": remaining,
    }


MODULE_METADATA = {
    "name": "llm_memory",
    "type": "function",
    "description": "Shared helpers for agent_memory/reasoning/llm_memory.json.",
    "functions": [
        {"name": "load_llm_memory", "inputs": {}, "outputs": "list"},
        {"name": "format_llm_memory_list", "inputs": {"data": "list optional"}, "outputs": "str"},
        {"name": "drop_llm_memory", "inputs": {"indices": "list[int]"}, "outputs": "dict"},
    ],
}


if __name__ == "__main__":
    fmt = format_llm_memory_list([{"issue": "a", "solution": "b", "confidence": "high", "created_at": "t"}])
    assert "[0] issue: a" in fmt
    assert "confidence:" not in fmt
    legacy = format_llm_memory_list(
        [
            {
                "issue": "x",
                "solution": "fix\n    confidence: high\n    created_at: old",
            }
        ]
    )
    assert "confidence:" not in legacy
    assert "fix" in legacy
    print("LLM_MEMORY SELF TEST PASSED")