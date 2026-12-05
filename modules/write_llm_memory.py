from llm_memory import LLM_MEMORY_REL, append_llm_memory_item

MODULE_METADATA = {
    "name": "write_llm_memory",
    "type": "function",
    "description": "Append reusable LLM lesson/workaround to agent_memory/reasoning/llm_memory.json.",
    "functions": [
        {
            "name": "write_llm_memory",
            "inputs": {
                "issue": "str reusable problem",
                "solution": "str reusable solution",
                "check": "str future detection string/pattern",
                "confidence": "str high|medium|low"
            },
            "outputs": "dict"
        }
    ]
}


def write_llm_memory(issue, solution, check="", confidence="medium"):
    result = append_llm_memory_item(
        issue=issue,
        solution=solution,
        check=check,
        confidence=confidence,
    )
    # backward-compatible shape (no index required by callers)
    out = {
        "success": result.get("success", True),
        "path": result.get("path", LLM_MEMORY_REL),
        "item": result.get("item"),
    }
    if result.get("index") is not None:
        out["index"] = result.get("index")
    return out