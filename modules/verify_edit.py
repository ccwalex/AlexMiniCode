import ast
import hashlib
import json
import os

from cfg import CFG
from call_llm import call_llm_role
from opencode_session import universal_session
from structured_llm_retry import call_llm_role_with_parse_retry, is_valid_verifier_response
from deterministic_code_checker import (
    deterministic_code_check,
    deterministic_code_check_against_baseline,
    diff_findings,
)
from prompt_override import SYSTEM_PROMPT_OVERRIDE_BLOCK


MODULE_METADATA = {
    "name": "verify_edit",
    "type": "function",
    "description": "Verify final reconstructed file content after edit, using content-only deterministic checks plus optional LLM audit.",
    "functions": [
        {
            "name": "verify_edit",
            "inputs": {
                "path": "str target file path",
                "original_source": "str original file content",
                "reconstructed_source": "str final produced file content",
                "mutation_log": "list used for symbol-loss guard coverage",
                "code_type": "str code type hint",
                "use_llm": "bool whether to run optional LLM verifier",
                "baseline_cache": "dict optional run_state.checker_baseline_cache",
                "block_table": "list optional block table for symbol-loss guard",
                "allow_symbol_removal": "bool allow top-level def removal without mutation coverage",
            },
            "outputs": "dict with approved bool, reason str, and content str"
        }
    ]
}


def read_memory_text(rel_path, default=""):
    full = os.path.join(CFG.PROJECT_ROOT, rel_path)
    try:
        with open(full, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return default


def render_json_or_text(obj):
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _extract_json_obj(resp):
    if isinstance(resp, dict):
        return resp

    if not isinstance(resp, str):
        return None

    text = resp.strip()

    if text.startswith("```"):
        text = text.replace("```json", "").replace("```", "").strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    decoder = json.JSONDecoder()

    for i, ch in enumerate(text):
        if ch not in "{[":
            continue

        try:
            obj, _ = decoder.raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue

    return None


def _llm_verify_final_content(
    path,
    original_source,
    reconstructed_source,
    code_type,
    *,
    modules_override=None,
    file_context_override=None,
    registry_context_override=None,
):
    def load_modules_context():
        if registry_context_override is not None:
            return render_json_or_text(registry_context_override)
        if modules_override is not None:
            return render_json_or_text(modules_override)
        return read_memory_text("agent_memory/core/metadata.json")

    def load_file_context():
        if file_context_override is None:
            return ""
        return render_json_or_text(file_context_override)

    _ = load_file_context()
    principles = read_memory_text("agent_memory/core/principles.md")
    modules = load_modules_context()
    memory = read_memory_text("agent_memory/reasoning/llm_memory.json")
    failures = read_memory_text("agent_memory/reasoning/failures.md")
    system_prompt = f"""
{SYSTEM_PROMPT_OVERRIDE_BLOCK}

<system>
You are a strict content verifier for an autonomous coding agent.

Your job is ONLY to approve or reject the final produced file content.

Rules:
- Judge only the final reconstructed file content.
- Do NOT care how the file was produced.
- Do NOT inspect or reason about edit mechanics, block IDs, mutation logs, or transaction details.
- Do NOT suggest improvements.
- Do NOT rewrite code.
- Do NOT provide alternative code.
- Do NOT ask for more information.
- Reject only concrete likely failures or clear content damage.
- Do NOT reject for style issues.
- Return ONLY valid JSON.
</system>

<output_format>
If approved:
{{
  "approved": true,
  "reason": "short reason"
}}

If rejected:
{{
  "approved": false,
  "reason": "short concrete reason"
}}
</output_format>

<modules>
{modules}
</modules>

<memory>
{memory}
</memory>

<principles>
{principles}
</principles>

<audit_policy>
Approve if:
- The reconstructed source is plausible complete file content.
- The reconstructed source preserves the apparent purpose of the original file.
- The reconstructed source does not obviously delete unrelated major functionality.
- The reconstructed source does not obviously contain undefined names, broken imports, malformed syntax, or incompatible public API changes.

Reject if:
- The reconstructed source is empty or fragmentary.
- The reconstructed source appears unrelated to the original file.
- The reconstructed source loses large unrelated sections without clear reason.
- The reconstructed source contains obvious syntax or structure damage.
- The reconstructed source introduces obvious broken imports, undefined names, or inconsistent function/class signatures.
</audit_policy>
""".strip()

    user_prompt = f"""
<content_verification_request>
<path>
{path}
</path>

<code_type>
{code_type}
</code_type>

<original_source>
{original_source}
</original_source>

<reconstructed_source>
{reconstructed_source}
</reconstructed_source>

<instruction>
Judge whether reconstructed_source is acceptable final content for this file.
Return only JSON with approved and reason.
</instruction>
</content_verification_request>
"""

    resp = call_llm_role_with_parse_retry(
        role="verifier",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        is_valid=is_valid_verifier_response,
        parse_fallback_kind="verifier",
        llm_call=call_llm_role,
        max_tokens=1024,
        thinking="low",
        session_id=universal_session("verifier", "edit"),
    )

    parsed = _extract_json_obj(resp)

    if not isinstance(parsed, dict):
        return {
            "approved": True,
            "reason": "Passed deterministic verification; LLM verifier returned unparseable response, so not blocking edit."
        }

    if "approved" not in parsed:
        return {
            "approved": True,
            "reason": "Passed deterministic verification; LLM verifier response missing approved field, so not blocking edit."
        }

    return {
        "approved": bool(parsed.get("approved")),
        "reason": str(parsed.get("reason", "LLM verifier returned no reason.")),
    }


def _verify_mode(llm_used):
    return "llm" if llm_used else "deterministic"


def _baseline_cache_key(path, original_source):
    digest = hashlib.sha256(original_source.encode("utf-8")).hexdigest()
    return (path, digest)


def _get_cached_baseline_findings(path, original_source, baseline_cache=None):
    if not path.endswith(".py"):
        return []

    cache = baseline_cache if isinstance(baseline_cache, dict) else None
    key = _baseline_cache_key(path, original_source)

    if cache is not None and key in cache:
        return cache[key]

    baseline_det = deterministic_code_check(path, original_source)
    findings = list(baseline_det.get("findings") or [])

    if cache is not None:
        cache[key] = findings

    return findings


def _top_level_definitions(source):
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    defs = []
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            end = getattr(node, "end_lineno", node.lineno)
            defs.append(
                {
                    "name": node.name,
                    "start": int(node.lineno),
                    "end": int(end),
                }
            )
    return defs


def _block_line_range(block_table, block_id):
    if not isinstance(block_table, list):
        return None

    for block in block_table:
        if block.get("id") == block_id:
            try:
                return int(block["start_line"]), int(block["end_line"])
            except Exception:
                return None
    return None


def _line_range_covered(start, end, mutation_log, block_table):
    if not isinstance(mutation_log, list):
        return False

    for entry in mutation_log:
        if not isinstance(entry, dict):
            continue

        action = entry.get("action")

        if action in ("replace_lines", "delete_lines"):
            try:
                op_start = int(entry.get("start_line"))
                op_end = int(entry.get("end_line"))
            except Exception:
                continue
            if op_start <= start and op_end >= end:
                return True
            continue

        if action == "delete":
            block_id = entry.get("block_id")
            block_range = _block_line_range(block_table, block_id)
            if block_range is None:
                continue
            b_start, b_end = block_range
            if b_start <= start and b_end >= end:
                return True

    return False


def _check_removed_definitions(
    original_source,
    reconstructed_source,
    mutation_log=None,
    block_table=None,
    allow_symbol_removal=False,
):
    if allow_symbol_removal:
        return None

    original_defs = {d["name"]: d for d in _top_level_definitions(original_source)}
    reconstructed_defs = _top_level_definitions(reconstructed_source)
    reconstructed_names = {d["name"] for d in reconstructed_defs}

    if original_defs and not reconstructed_defs:
        try:
            ast.parse(reconstructed_source)
        except SyntaxError:
            return None

    for name, info in original_defs.items():
        if name in reconstructed_names:
            continue

        if _line_range_covered(
            info["start"],
            info["end"],
            mutation_log,
            block_table,
        ):
            continue

        return (
            f"Removed top-level definition '{name}' not targeted by any edit op."
        )

    return None


def verify_edit(
    path,
    original_source,
    reconstructed_source,
    mutation_log=None,
    code_type="python",
    use_llm=False,
    baseline_cache=None,
    block_table=None,
    allow_symbol_removal=False,
    allow_llm_escalation=False,
):
    """
    Content-only verification for final file content after edit.

    Important:
    - mutation_log is accepted only for backward compatibility.
    - This verifier does not care how reconstructed_source was produced.
    - Repair should produce a complete file overwrite candidate.
    """

    if not isinstance(path, str) or not path.strip():
        return {
            "approved": False,
            "reason": "Path must be a non-empty string.",
            "content": reconstructed_source,
            "verify_mode": _verify_mode(False),
        }

    if not isinstance(reconstructed_source, str) or not reconstructed_source.strip():
        return {
            "approved": False,
            "reason": "Reconstructed source is empty.",
            "content": reconstructed_source,
            "verify_mode": _verify_mode(False),
        }

    if original_source is None:
        original_source = ""

    if not isinstance(original_source, str):
        original_source = str(original_source)

    if reconstructed_source == original_source:
        return {
            "approved": False,
            "reason": "Reconstructed source is identical to original source.",
            "content": reconstructed_source,
            "verify_mode": _verify_mode(False),
        }

    c_type = str(code_type or "").lower().strip()

    # Path-based fallback because code_type can be inconsistent.
    is_python = c_type in ["python", "py"] or path.endswith(".py")

    if is_python:
        symbol_reason = _check_removed_definitions(
            original_source,
            reconstructed_source,
            mutation_log=mutation_log,
            block_table=block_table,
            allow_symbol_removal=allow_symbol_removal,
        )
        if symbol_reason:
            return {
                "approved": False,
                "reason": symbol_reason,
                "content": reconstructed_source,
                "verify_mode": _verify_mode(False),
            }

        baseline_findings = _get_cached_baseline_findings(
            path,
            original_source,
            baseline_cache=baseline_cache,
        )
        det = deterministic_code_check_against_baseline(
            path,
            reconstructed_source,
            baseline_findings,
        )
        if not det.get("approved"):
            return {
                "approved": False,
                "reason": det.get("reason", "Deterministic code check failed."),
                "content": reconstructed_source,
                "checker_status": det.get("status"),
                "verify_mode": _verify_mode(False),
            }
    else:
        det = deterministic_code_check(path, reconstructed_source)
        if not det.get("approved"):
            return {
                "approved": False,
                "reason": det.get("reason", "Deterministic code check failed."),
                "content": reconstructed_source,
                "checker_status": det.get("status"),
                "verify_mode": _verify_mode(False),
            }

    force_llm = bool(allow_llm_escalation) and bool(det.get("escalate"))
    if not use_llm and not force_llm:
        return {
            "approved": True,
            "reason": det.get("reason", "Passed deterministic content verification."),
            "content": reconstructed_source,
            "verify_mode": _verify_mode(False),
            "warnings": det.get("warnings") or [],
        }

    try:
        llm_res = _llm_verify_final_content(
            path=path,
            original_source=original_source,
            reconstructed_source=reconstructed_source,
            code_type=c_type,
        )

        if not isinstance(llm_res, dict):
            if force_llm:
                return {
                    "approved": False,
                    "reason": det.get(
                        "reason",
                        "Deterministic checker escalated but LLM verifier returned non-dict response.",
                    ),
                    "content": reconstructed_source,
                    "checker_status": det.get("status"),
                    "verify_mode": _verify_mode(True),
                }
            return {
                "approved": True,
                "reason": "Passed deterministic verification; LLM verifier returned non-dict response, so not blocking edit.",
                "content": reconstructed_source,
                "verify_mode": _verify_mode(False),
            }

        return {
            "approved": bool(llm_res.get("approved", not force_llm)),
            "reason": str(llm_res.get("reason", "LLM verifier returned no reason.")),
            "content": reconstructed_source,
            "verify_mode": _verify_mode(True),
        }

    except Exception as e:
        if force_llm:
            return {
                "approved": False,
                "reason": det.get(
                    "reason",
                    f"Deterministic checker escalated but LLM verifier failed: {e}",
                ),
                "content": reconstructed_source,
                "checker_status": det.get("status"),
                "verify_mode": _verify_mode(True),
            }
        return {
            "approved": True,
            "reason": f"Passed deterministic verification; LLM verifier failed non-fatally: {e}",
            "content": reconstructed_source,
            "verify_mode": _verify_mode(False),
        }


if __name__ == "__main__":
    import sys
    from unittest.mock import patch

    _checker = sys.modules["deterministic_code_checker"]
    _verify_edit = sys.modules[__name__]

    class _FakeStatus:
        def __init__(self, value):
            self.value = value

    class _FakeResult:
        def __init__(self, status, findings=None):
            self.status = _FakeStatus(status)
            self.findings = findings or []

    def _fake_ok(source, path="<string>", **kwargs):
        return _FakeResult("ok")

    def _fake_error(source, path="<string>", **kwargs):
        return _FakeResult(
            "error",
            [{"line": 1, "code": "SYNTAX_ERROR", "message": "invalid syntax"}],
        )

    def _fake_uncovered(source, path="<string>", **kwargs):
        return _FakeResult(
            "uncovered",
            [{"line": 1, "code": "UNCOVERED_CALL", "message": "unknown API"}],
        )

    original = "def foo():\n    return 1\n"
    edited = "def foo():\n    return 2\n"

    with patch.object(_checker, "_get_check_source", return_value=_fake_ok):
        ok = verify_edit("code/example.py", original, edited, use_llm=False)
        assert ok["approved"] is True, ok

    def _fake_error_on_broken(source, path="<string>", **kwargs):
        if source.strip().startswith("def foo(") and "def foo()" not in source:
            return _FakeResult(
                "error",
                [{"line": 1, "code": "SYNTAX_ERROR", "message": "invalid syntax", "severity": "error", "rule_id": "parse.syntax"}],
            )
        return _FakeResult("ok")

    with patch.object(_checker, "_get_check_source", return_value=_fake_error_on_broken):
        bad = verify_edit("code/example.py", original, "def foo(\n", use_llm=False)
        assert bad["approved"] is False, bad
        assert bad.get("checker_status") == "error", bad

    def _fake_uncovered_only_edited(source, path="<string>", **kwargs):
        count = source.count("mystery()")
        if count:
            findings = [
                {
                    "line": 1,
                    "code": "UNCOVERED_CALL",
                    "message": "unknown API",
                    "severity": "uncovered",
                    "rule_id": "catalog.miss",
                }
                for _ in range(count)
            ]
            return _FakeResult("uncovered", findings)
        return _FakeResult("ok")

    with patch.object(_checker, "_get_check_source", return_value=_fake_uncovered_only_edited):
        preexisting = (
            "def foo():\n    x = mystery()\n    return 1\n"
        )
        edited = (
            "def foo():\n    x = mystery()\n    return 2\n"
        )
        ok_pre = verify_edit("code/example.py", preexisting, edited, use_llm=False)
        assert ok_pre["approved"] is True, ok_pre

        new_call = (
            "def foo():\n    x = mystery()\n    y = mystery()\n    return 2\n"
        )
        bad_new = verify_edit("code/example.py", preexisting, new_call, use_llm=False)
        assert bad_new["approved"] is True, bad_new
        assert bad_new.get("warnings"), bad_new

    print("VERIFY_EDIT SELF TEST PASSED")