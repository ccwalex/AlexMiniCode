MODULE_METADATA = {
    "name": "parse_api_plan",
    "type": "function",
    "description": "Parse and validate Gen2 planner output into a normalized list of API calls without executing them.",
    "functions": [
        {
            "name": "parse_api_plan",
            "inputs": {
                "raw": "dict, list, or str planner output containing API-call list"
            },
            "outputs": "dict with success bool, normalized calls list, and error string or None"
        }
    ]
}

import ast
import json
import os


ALLOWED_URLS = {
    "/read",
    "/write",
    "/edit",
    "/shell",
    "/subagent",
    "/request_feedback",
    "/scratchpad",
    "/drop_cache",
    "/write_llm_memory",
    "/drop_memory",
    "/done",
    "/conflict",
}

MAX_SUBAGENT_BATCH = 8

# Parent-only prompt blocks that must not appear in delegated /subagent task text.
_SUBAGENT_PARENT_CONTEXT_OPENERS = (
    "prior_job_continuity",
    "prior_scratchpad",
    "prior_task",
    "prior_done_summary",
)


def _opening_tag_end(text: str, start: int) -> int:
    """Index after '>' for the opening tag that begins at start, or -1."""
    if start < 0 or start >= len(text) or text[start] != "<":
        return -1
    gt = text.find(">", start)
    return (gt + 1) if gt >= 0 else -1


def _strip_one_balanced_tag(
    text: str, tag_name: str, *, opening_filter=None
) -> tuple[str, bool]:
    """Remove the first matching outer element for tag_name; return (text, removed)."""
    lowered = text.lower()
    needle = f"<{tag_name.lower()}"
    search_from = 0
    while True:
        idx = lowered.find(needle, search_from)
        if idx < 0:
            return text, False
        next_ch = text[idx + len(needle) : idx + len(needle) + 1]
        if next_ch and next_ch not in " \t\n\r>/":
            search_from = idx + 1
            continue
        open_end = _opening_tag_end(text, idx)
        if open_end < 0:
            return text, False
        open_tag = text[idx:open_end]
        if opening_filter is not None and not opening_filter(open_tag):
            search_from = open_end
            continue
        close_token = f"</{tag_name}>"
        close_idx = lowered.find(close_token.lower(), open_end)
        if close_idx < 0:
            stripped = (text[:idx] + text[open_end:]).strip()
            return stripped, True
        close_end = close_idx + len(close_token)
        stripped = (text[:idx] + text[close_end:]).strip()
        return stripped, True


def _strip_parent_main_scratchpad(text: str) -> tuple[str, bool]:
    """Strip <scratchpad loop="main">…</scratchpad> only (not child subagent pads)."""

    def is_parent_main(open_tag: str) -> bool:
        tag = open_tag.lower()
        if not tag.startswith("<scratchpad"):
            return False
        return ('loop="main"' in tag) or ("loop='main'" in tag)

    return _strip_one_balanced_tag(text, "scratchpad", opening_filter=is_parent_main)


def sanitize_subagent_task_parent_context(task: str) -> str:
    """Remove obvious parent-context XML from a delegated /subagent task string."""
    text = str(task or "")
    stripped_tags: list[str] = []

    changed = True
    while changed:
        changed = False
        for tag_name in _SUBAGENT_PARENT_CONTEXT_OPENERS:
            text, removed = _strip_one_balanced_tag(text, tag_name)
            if removed:
                stripped_tags.append(tag_name)
                changed = True

        text, removed = _strip_parent_main_scratchpad(text)
        if removed:
            stripped_tags.append('scratchpad loop="main"')
            changed = True

    if stripped_tags:
        kinds = ", ".join(stripped_tags)
        print(
            "[Subagent] stripped parent-context tags from /subagent task "
            f"(planner isolation violation): {kinds}",
            flush=True,
        )
    return text


def strip_code_fences(text):
    text = str(text).strip()

    if text.startswith("```"):
        lines = text.splitlines()

        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]

        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]

        text = "\n".join(lines).strip()

    return text


def extract_json_candidate(text):
    """
    Best effort extraction of JSON object/list from a string.

    Prefer:
    1. Entire string as JSON.
    2. Leading balanced list/object (ignore trailing commentary).
    3. First JSON list.
    4. First JSON object with "calls".
    """

    text = strip_code_fences(text)

    if not text:
        return text

    try:
        json.loads(text)
        return text
    except Exception:
        pass

    if text[0] in "[{":
        open_c, close_c = ("[", "]") if text[0] == "[" else ("{", "}")
        leading = _extract_balanced(text, 0, open_c, close_c)
        if leading:
            return leading

    # Prefer first top-level-looking list.
    list_start = text.find("[")
    if list_start != -1:
        list_candidate = _extract_balanced(text, list_start, "[", "]")
        if list_candidate:
            return list_candidate

    # Fallback to first object.
    obj_start = text.find("{")
    if obj_start != -1:
        obj_candidate = _extract_balanced(text, obj_start, "{", "}")
        if obj_candidate:
            return obj_candidate

    return text


def _extract_balanced(text, start_index, open_char, close_char):
    depth = 0
    in_string = False
    escape = False

    for i in range(start_index, len(text)):
        ch = text[i]

        if escape:
            escape = False
            continue

        if ch == "\\":
            escape = True
            continue

        if ch == '"':
            in_string = not in_string
            continue

        if in_string:
            continue

        if ch == open_char:
            depth += 1

        elif ch == close_char:
            depth -= 1

            if depth == 0:
                return text[start_index:i + 1]

    return ""


def parse_text_candidate(text):
    candidate = extract_json_candidate(text)

    try:
        return json.loads(candidate)
    except Exception:
        pass

    try:
        return ast.literal_eval(candidate)
    except Exception as e:
        raise ValueError(f"could not parse planner output as JSON/list: {e}")


def unwrap_raw_response(raw):
    """
    Extract likely planner content from common relay/model wrappers.
    """

    if isinstance(raw, list):
        return raw

    if isinstance(raw, str):
        return parse_text_candidate(raw)

    if not isinstance(raw, dict):
        raise ValueError(f"raw planner output must be dict, list, or str, got {type(raw).__name__}")

    if "calls" in raw:
        return raw

    for key in ("plan", "actions", "steps"):
        value = raw.get(key)
        if isinstance(value, list):
            return value

    # Already one call object.
    if "url" in raw and "payload" in raw:
        return [raw]

    if _as_index_list(raw.get("indices")) is not None:
        return raw

    # Common direct text wrappers.
    for key in ["content", "text", "output", "response"]:
        if key in raw and isinstance(raw[key], str):
            return parse_text_candidate(raw[key])

    # Common chat wrapper.
    message = raw.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return parse_text_candidate(content)

    # OpenAI-like wrapper.
    choices = raw.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]

        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return parse_text_candidate(msg["content"])

            if isinstance(first.get("text"), str):
                return parse_text_candidate(first["text"])

    # Gemini/relay-ish possible fields.
    candidates = raw.get("candidates")
    if isinstance(candidates, list) and candidates:
        first = candidates[0]
        if isinstance(first, dict):
            content = first.get("content")

            if isinstance(content, str):
                return parse_text_candidate(content)

            if isinstance(content, dict):
                parts = content.get("parts")
                if isinstance(parts, list):
                    joined = ""
                    for part in parts:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            joined += part["text"]
                    if joined:
                        return parse_text_candidate(joined)

    raise ValueError("could not find API-call list in planner output wrapper")


def _coerce_memory_index(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _as_index_list(value):
    if not isinstance(value, list) or not value:
        return None
    out = []
    for item in value:
        idx = _coerce_memory_index(item)
        if idx is None or idx < 0:
            return None
        out.append(idx)
    return out


def _wrap_drop_memory_indices(indices):
    return [{"url": "/drop_memory", "payload": {"indices": list(indices)}}]


def _maybe_wrap_inspection_index_list(candidate):
    """Bare index lists from memory_inspection planners are /drop_memory payloads."""
    if str(os.environ.get("GEN2_JOB_MODE", "") or "").strip() != "memory_inspection":
        return candidate
    indices = _as_index_list(candidate)
    if indices is not None:
        return _wrap_drop_memory_indices(indices)
    if isinstance(candidate, dict) and "url" not in candidate:
        indices = _as_index_list(candidate.get("indices"))
        if indices is not None:
            return _wrap_drop_memory_indices(indices)
        nested = candidate.get("calls")
        indices = _as_index_list(nested)
        if indices is not None:
            return _wrap_drop_memory_indices(indices)
    return candidate


def normalize_candidate(candidate):
    candidate = _maybe_wrap_inspection_index_list(candidate)
    if isinstance(candidate, dict):
        if "calls" not in candidate:
            raise ValueError("planner output dict missing 'calls' key")
        candidate = candidate["calls"]
        candidate = _maybe_wrap_inspection_index_list(candidate)

    if not isinstance(candidate, list):
        raise ValueError(f"planner output must normalize to a list, got {type(candidate).__name__}")

    if not candidate:
        raise ValueError("planner output must contain at least one API call")

    calls = []

    for i, call in enumerate(candidate):
        calls.append(validate_call(call, i))

    _validate_subagent_batch(calls)

    return calls


def _validate_subagent_batch(calls):
    indices = [i for i, call in enumerate(calls) if call.get("url") == "/subagent"]
    if not indices:
        return
    if len(indices) > MAX_SUBAGENT_BATCH:
        raise ValueError(
            f"planner turn may include at most {MAX_SUBAGENT_BATCH} /subagent calls"
        )
    first, last = indices[0], indices[-1]
    expected = list(range(first, last + 1))
    if indices != expected:
        raise ValueError("/subagent calls must be a contiguous trailing batch")
    for i in range(last + 1, len(calls)):
        url = calls[i].get("url")
        if url != "/request_feedback":
            raise ValueError(
                f"call {last} /subagent cannot be followed by {url}; "
                "only optional /request_feedback may follow a /subagent batch"
            )


def _endpoint_alias(value):
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if text in ALLOWED_URLS:
        return text
    if not text.startswith("/"):
        maybe = "/" + text
        if maybe in ALLOWED_URLS:
            return maybe
    return ""


def _normalize_call_shape(call):
    """Accept path/endpoint aliases and flattened payload fields."""
    if not isinstance(call, dict):
        return call
    raw = dict(call)
    url = raw.get("url")
    endpoint = _endpoint_alias(url)
    if not endpoint:
        for key in ("path", "endpoint", "action"):
            endpoint = _endpoint_alias(raw.get(key))
            if endpoint:
                raw.pop(key, None)
                break
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    else:
        payload = dict(payload)
    for key, value in raw.items():
        if key in {"url", "payload"}:
            continue
        if key not in payload:
            payload[key] = value
    return {"url": endpoint, "payload": payload}


def validate_call(call, index):
    if not isinstance(call, dict):
        raise ValueError(f"call {index} must be a dict")

    call = _normalize_call_shape(call)
    url = call.get("url")
    payload = call.get("payload")

    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"call {index} missing non-empty string url")

    url = url.strip()

    if url not in ALLOWED_URLS:
        raise ValueError(f"call {index} has unknown url: {url}")

    if payload is None:
        payload = {}

    if not isinstance(payload, dict):
        raise ValueError(f"call {index} payload must be a dict")

    payload = dict(payload)

    if url == "/read":
        _require_str(payload, "path", index, url)

    elif url == "/write":
        _require_str(payload, "path", index, url)
        _require_str(payload, "content", index, url)

    elif url == "/edit":
        from apply_declarative_edit_ops import validate_edit_op

        _require_str(payload, "path", index, url)
        edit_fns = payload.get("edit_fns")
        edit_fn = payload.get("edit_fn")
        ops = payload.get("ops")

        has_ops = isinstance(ops, list) and len(ops) > 0
        if ops is not None and not isinstance(ops, list):
            raise ValueError(f"call {index} /edit payload.ops must be a list")

        has_edit_fn = False

        if isinstance(edit_fns, list):
            if edit_fns:
                if not all(isinstance(fn, str) and fn.strip() for fn in edit_fns):
                    raise ValueError(
                        f"call {index} /edit payload.edit_fns must be a list of strings"
                    )
                for fn in edit_fns:
                    if "def edit(" not in fn:
                        raise ValueError(
                            f"call {index} /edit payload.edit_fns entries must define def edit(code):"
                        )
                has_edit_fn = True
        elif isinstance(edit_fn, str) and edit_fn.strip():
            if "def edit(" not in edit_fn:
                raise ValueError(
                    f"call {index} /edit payload.edit_fn must define def edit(code):"
                )
            has_edit_fn = True

        if has_ops:
            for op_index, op in enumerate(ops):
                validate_edit_op(op, index=op_index)

        if not has_edit_fn and not has_ops:
            raise ValueError(
                f"call {index} /edit requires payload.edit_fn, edit_fns, and/or ops"
            )

    elif url == "/shell":
        _require_str(payload, "cmd", index, url)

    elif url == "/subagent":
        _require_str(payload, "task", index, url)
        payload["task"] = sanitize_subagent_task_parent_context(payload["task"])
        if not str(payload["task"]).strip():
            raise ValueError(
                f"call {index} /subagent payload.task is empty after removing "
                "parent scratchpad / prior_job blocks; rewrite a self-contained brief"
            )
        role = str(payload.get("role") or "review").strip().lower()
        if role == "explore":
            role = "review"
        if role not in {"review", "implement"}:
            raise ValueError(
                f"call {index} /subagent payload.role must be review or implement"
            )
        if "mode" in payload:
            raise ValueError(
                f"call {index} /subagent payload.mode is no longer supported; use role only"
            )
        files = payload.get("files", [])
        if files is None:
            files = []
        if not isinstance(files, list) or not all(
            isinstance(path, str) and path.strip() for path in files
        ):
            raise ValueError(
                f"call {index} /subagent payload.files must be a list of non-empty strings"
            )
        # The planner does not choose a deadline. Wall-clock budget is a Model
        # Config setting per subagent role, so any planner-supplied value is
        # dropped rather than validated or clamped.
        payload.pop("timeout_seconds", None)
        payload.update(
            {
                "role": role,
                "files": files,
            }
        )

    elif url == "/request_feedback":
        # Empty payload is fine.
        pass

    elif url == "/scratchpad":
        action = str(payload.get("action") or "read").strip().lower()
        allowed = {"read", "set", "append", "clear"}
        if action not in allowed:
            raise ValueError(
                f"call {index} /scratchpad payload.action must be one of {sorted(allowed)}"
            )
        payload["action"] = action
        if action in {"set", "append"}:
            if "content" not in payload:
                raise ValueError(
                    f"call {index} /scratchpad payload.content is required for action {action}"
                )
            if payload["content"] is None:
                payload["content"] = ""
            if not isinstance(payload["content"], str):
                raise ValueError(
                    f"call {index} /scratchpad payload.content must be a string"
                )

    elif url == "/drop_cache":
        paths = payload.get("paths")
        if paths is None:
            paths = []
        if not isinstance(paths, list) or not all(
            isinstance(path, str) and path.strip() for path in paths
        ):
            raise ValueError(
                f"call {index} /drop_cache payload.paths must be a list of non-empty strings"
            )
        payload["paths"] = [str(path).strip() for path in paths]

    elif url == "/write_llm_memory":
        _require_str(payload, "issue", index, url)
        _require_str(payload, "solution", index, url)
        for key in ("check", "confidence"):
            value = payload.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"call {index} {url} payload.{key} must be a string if present")

    elif url == "/drop_memory":
        indices = payload.get("indices")
        if not isinstance(indices, list) or not indices:
            raise ValueError(
                f"call {index} /drop_memory payload.indices must be a non-empty list"
            )
        normalized_indices = []
        for j, raw in enumerate(indices):
            coerced = _coerce_memory_index(raw)
            if coerced is None:
                raise ValueError(
                    f"call {index} /drop_memory payload.indices[{j}] must be an int"
                )
            if coerced < 0:
                raise ValueError(
                    f"call {index} /drop_memory payload.indices[{j}] must be >= 0"
                )
            normalized_indices.append(coerced)
        payload["indices"] = normalized_indices

    elif url == "/done":
        summary = payload.get("summary", "")
        if summary is None:
            summary = ""
        if not isinstance(summary, str):
            raise ValueError(f"call {index} /done payload.summary must be a string if present")
        payload["summary"] = summary

    elif url == "/conflict":
        _require_str(payload, "conflict", index, url)

    return {
        "url": url,
        "payload": payload,
    }


def _require_str(payload, key, index, url):
    value = payload.get(key)

    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"call {index} {url} payload.{key} must be a non-empty string")


def parse_api_plan(raw):
    try:
        candidate = unwrap_raw_response(raw)
        calls = normalize_candidate(candidate)

        return {
            "success": True,
            "calls": calls,
            "error": None,
        }

    except Exception as e:
        return {
            "success": False,
            "calls": [],
            "error": str(e),
        }


if __name__ == "__main__":
    direct_list = [
        {
            "url": "/read",
            "payload": {
                "path": "a.py"
            }
        }
    ]

    result = parse_api_plan(direct_list)
    assert result["success"], result
    assert result["calls"][0]["url"] == "/read"

    result = parse_api_plan({
        "calls": [
            {
                "url": "/done",
                "payload": {
                    "summary": "ok"
                }
            }
        ]
    })
    assert result["success"], result

    result = parse_api_plan('[{"url": "/request_feedback", "payload": {}}]')
    assert result["success"], result

    result = parse_api_plan({
        "calls": [
            {
                "url": "/conflict",
                "payload": {
                    "conflict": "ambiguous requirement"
                }
            }
        ]
    })
    assert result["success"], result
    assert result["calls"][0]["payload"]["conflict"] == "ambiguous requirement"

    result = parse_api_plan({
        "calls": [
            {
                "url": "/conflict",
                "payload": {
                    "conflict": ""
                }
            }
        ]
    })
    assert not result["success"], result

    fenced = """```json
[
  {
    "url": "/shell",
    "payload": {
      "cmd": "ls code"
    }
  }
]
```"""
    result = parse_api_plan(fenced)
    assert result["success"], result

    wrapped = {
        "message": {
            "content": '[{"url": "/request_feedback", "payload": {}}]'
        }
    }
    result = parse_api_plan(wrapped)
    assert result["success"], result

    result = parse_api_plan([
        {
            "url": "/bad",
            "payload": {}
        }
    ])
    assert not result["success"], result

    result = parse_api_plan([
        {
            "url": "/write",
            "payload": {
                "path": "a.py"
            }
        }
    ])
    assert not result["success"], result

    result = parse_api_plan([
        {
            "url": "/edit",
            "payload": {
                "path": "a.py"
            }
        }
    ])
    assert not result["success"], result

    result = parse_api_plan([
        {
            "url": "/edit",
            "payload": {
                "path": "a.py",
                "edit_fn": "print('bad')"
            }
        }
    ])
    assert not result["success"], result

    result = parse_api_plan([
        {
            "url": "/done",
            "payload": {}
        }
    ])
    assert result["success"], result
    assert result["calls"][0]["payload"]["summary"] == ""

    result = parse_api_plan([
        {
            "url": "/drop_cache",
            "payload": {
                "paths": ["code/a.py", "code/b.py"]
            }
        }
    ])
    assert result["success"], result
    assert result["calls"][0]["payload"]["paths"] == ["code/a.py", "code/b.py"]

    result = parse_api_plan([
        {
            "url": "/drop_cache",
            "payload": {
                "paths": [""]
            }
        }
    ])
    assert not result["success"], result

    result = parse_api_plan(
        '[{"url": "/done", "payload": {"summary": "ok"}}]\nThanks.'
    )
    assert result["success"], result

    result = parse_api_plan({"plan": [{"url": "/done", "payload": {"summary": "ok"}}]})
    assert result["success"], result

    dirty_task = (
        "Do the review.\n"
        '<prior_job_continuity source_job_id="j1" readonly="true">'
        "<prior_task>old</prior_task></prior_job_continuity>\n"
        '<scratchpad loop="main">parent plan</scratchpad>\n'
        "More work."
    )
    result = parse_api_plan(
        [
            {
                "url": "/subagent",
                "payload": {"task": dirty_task, "role": "review"},
            }
        ]
    )
    assert result["success"], result
    cleaned = result["calls"][0]["payload"]["task"]
    assert "prior_job_continuity" not in cleaned
    assert 'loop="main"' not in cleaned
    assert "Do the review." in cleaned
    assert "More work." in cleaned

    keep_child_pad = (
        "Review X\n<scratchpad loop=\"subagent\">child notes</scratchpad>"
    )
    result = parse_api_plan(
        [
            {
                "url": "/subagent",
                "payload": {"task": keep_child_pad, "role": "review"},
            }
        ]
    )
    assert result["success"], result
    assert 'loop="subagent"' in result["calls"][0]["payload"]["task"]

    print("PARSE_API_PLAN SELF TEST PASSED")
