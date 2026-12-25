"""Load prior-job artifacts and build first-iteration continuity context for follow-up jobs."""

from __future__ import annotations

import json
from pathlib import Path

from extract_task_context import task_without_attached_context
from job_restart import load_rewritten_task

MODULE_METADATA = {
    "name": "job_continuity",
    "type": "function",
    "description": "Build prior-job continuity blocks for main planner iteration 1.",
    "functions": [
        {
            "name": "load_source_job_artifacts",
            "inputs": {"source_job_dir": "str or Path to source job directory"},
            "outputs": "dict with task, scratchpad, done_summary strings",
        },
        {
            "name": "build_prior_job_continuity_block",
            "inputs": {
                "artifacts": "dict from load_source_job_artifacts",
                "include": "dict with task, scratchpad, done_summary bool flags",
                "source_job_id": "str source job id for attribution",
            },
            "outputs": "str XML block or empty string",
        },
        {
            "name": "normalize_job_continuity_config",
            "inputs": {"raw": "dict optional job_continuity from job config"},
            "outputs": "dict normalized config or empty dict",
        },
        {
            "name": "continuity_scratchpad_seed",
            "inputs": {
                "scratchpad_text": "str prior scratchpad body",
                "source_job_id": "str",
            },
            "outputs": "str text for main Scratchpad.set at job start",
        },
    ],
}

TASK_MAX_CHARS = 24000
SCRATCHPAD_MAX_CHARS = 12000
DONE_SUMMARY_MAX_CHARS = 8000

TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _read_json(path: Path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _truncate_tail(text: str, limit: int) -> str:
    text = str(text or "")
    if limit and len(text) > limit:
        return "[TRUNCATED — prior tail]\n" + text[-limit:]
    return text


def _truncate_head(text: str, limit: int) -> str:
    text = str(text or "")
    if limit and len(text) > limit:
        return text[:limit] + "\n[TRUNCATED]"
    return text


def _done_summary_from_calls(calls) -> str:
    if not isinstance(calls, list):
        return ""
    for record in reversed(calls):
        if not isinstance(record, dict):
            continue
        call = record.get("call") if isinstance(record.get("call"), dict) else {}
        if str(call.get("url") or "") != "/done":
            continue
        output = record.get("output")
        summary = ""
        if isinstance(output, dict):
            inner = output.get("output")
            if isinstance(inner, str) and inner.strip():
                summary = inner.strip()
            elif inner is not None:
                summary = str(inner).strip()
        elif isinstance(output, str):
            summary = output.strip()
        if not summary:
            payload = call.get("payload") if isinstance(call.get("payload"), dict) else {}
            summary = str(payload.get("summary") or "").strip()
        if summary:
            return summary
    return ""


def load_source_job_artifacts(source_job_dir) -> dict:
    source_job_dir = Path(source_job_dir)
    config = _read_json(source_job_dir / "config.json") or {}
    result = _read_json(source_job_dir / "result.json") or {}
    run_state = result.get("run_state") if isinstance(result.get("run_state"), dict) else {}

    rewritten = load_rewritten_task(source_job_dir, config, result)
    task_raw = rewritten or str(config.get("task") or "").strip()
    task_text = task_without_attached_context(task_raw) or task_raw

    scratchpad = str(run_state.get("scratchpad_snapshot") or "").strip()
    done_summary = _done_summary_from_calls(run_state.get("calls"))

    return {
        "task": task_text.strip(),
        "scratchpad": scratchpad,
        "done_summary": done_summary,
    }


def _include_flag(include: dict, key: str) -> bool:
    if not isinstance(include, dict):
        return False
    return bool(include.get(key))


def build_prior_job_continuity_block(artifacts, include, source_job_id: str) -> str:
    if not isinstance(artifacts, dict):
        return ""
    source_job_id = str(source_job_id or "").strip()
    if not source_job_id:
        return ""

    parts = []
    want_task = _include_flag(include, "task")
    want_scratchpad = _include_flag(include, "scratchpad")
    want_done = _include_flag(include, "done_summary")

    task_body = ""
    scratch_body = ""
    done_body = ""

    if want_task:
        task_body = _truncate_head(str(artifacts.get("task") or "").strip(), TASK_MAX_CHARS)
    if want_scratchpad:
        scratch_body = _truncate_tail(
            str(artifacts.get("scratchpad") or "").strip(),
            SCRATCHPAD_MAX_CHARS,
        )
    if want_done:
        done_body = _truncate_head(
            str(artifacts.get("done_summary") or "").strip(),
            DONE_SUMMARY_MAX_CHARS,
        )

    if not any((task_body, scratch_body, done_body)):
        return ""

    guidance_lines = [
        "Read-only context from a prior job (this block appears only on your first planner turn).",
        "<prior_scratchpad> is a read-only archive from another job; it is not your live working plan.",
        "Your live plan lives in <scratchpad loop=\"main\"> on later turns of this job—copy distilled facts there, not raw prior_* text.",
        "Copy anything you still need for this job into /scratchpad in this turn's plan.",
        "Do not delegate review /subagent calls to rediscover facts already stated here.",
        "Keep goals and constraints in /scratchpad so debug repair can use the main scratchpad handoff.",
        "/subagent task must be a fresh brief: never include <prior_task>, <prior_scratchpad>, "
        "<prior_done_summary>, or live scratchpad text—only distilled facts the subagent needs.",
    ]
    if want_scratchpad and scratch_body and want_task and task_body:
        guidance_lines.append(
            "When both prior_task and prior_scratchpad are present, treat prior_scratchpad as "
            "authoritative for goals/constraints; prior_task is background only."
        )

    parts.append(
        f'<prior_job_continuity source_job_id="{source_job_id}" readonly="true">'
    )
    parts.append("<continuity_guidance>")
    parts.extend(guidance_lines)
    parts.append("</continuity_guidance>")

    if task_body:
        parts.append(f"<prior_task>\n{task_body}\n</prior_task>")
    if scratch_body:
        parts.append(f"<prior_scratchpad>\n{scratch_body}\n</prior_scratchpad>")
    if done_body:
        parts.append(f"<prior_done_summary>\n{done_body}\n</prior_done_summary>")

    parts.append("</prior_job_continuity>")
    return "\n\n".join(parts)


def normalize_job_continuity_config(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    source_job_id = str(raw.get("source_job_id") or "").strip()
    if not source_job_id:
        return {}
    include_in = raw.get("include") if isinstance(raw.get("include"), dict) else {}
    include = {
        "task": bool(include_in.get("task")),
        "scratchpad": bool(include_in.get("scratchpad")),
        "done_summary": bool(include_in.get("done_summary")),
    }
    if not any(include.values()):
        return {}
    return {"source_job_id": source_job_id, "include": include}


def continuity_scratchpad_seed(scratchpad_text: str, source_job_id: str) -> str:
    body = str(scratchpad_text or "").strip()
    if not body:
        return ""
    header = f"# continued from {str(source_job_id or '').strip()}\n"
    return header + body


def validate_job_continuity_for_submit(
    job_continuity: dict,
    *,
    job_dir_resolver,
    terminal_statuses=None,
) -> tuple[dict, str | None]:
    """Return (normalized_config, error_message). job_dir_resolver(job_id) -> Path."""
    normalized = normalize_job_continuity_config(job_continuity)
    if not normalized:
        return {}, "job_continuity requires source_job_id and at least one include flag"

    jid = normalized["source_job_id"]
    try:
        source_dir = job_dir_resolver(jid)
    except Exception as exc:
        return {}, f"invalid source job: {exc}"

    if not source_dir.is_dir():
        return {}, f"source job not found: {jid}"

    status = _read_json(source_dir / "status.json") or {}
    terminal = terminal_statuses or TERMINAL_STATUSES
    job_status = str(status.get("status") or "").strip().lower()
    if job_status not in terminal:
        return {}, f"source job must be terminal (completed/failed/cancelled); got {job_status or 'unknown'}"

    include = normalized["include"]
    needs_result = include.get("scratchpad") or include.get("done_summary")
    result_path = source_dir / "result.json"
    if needs_result and not result_path.exists():
        return {}, f"source job {jid} has no result.json (required for scratchpad or done summary)"

    if include.get("scratchpad") or include.get("done_summary"):
        artifacts = load_source_job_artifacts(source_dir)
        if include.get("scratchpad") and not str(artifacts.get("scratchpad") or "").strip():
            return {}, f"source job {jid} has no scratchpad snapshot"
        if include.get("done_summary") and not str(artifacts.get("done_summary") or "").strip():
            return {}, f"source job {jid} has no /done summary in result"

    if include.get("task"):
        artifacts = load_source_job_artifacts(source_dir)
        if not str(artifacts.get("task") or "").strip():
            return {}, f"source job {jid} has no task text"

    return normalized, None


if __name__ == "__main__":
    artifacts = {
        "task": "prior user request",
        "scratchpad": "findings from review",
        "done_summary": "shipped fix",
    }
    block = build_prior_job_continuity_block(
        artifacts,
        {"task": True, "scratchpad": True, "done_summary": True},
        "job_test",
    )
    assert "<prior_job_continuity" in block
    assert "prior_scratchpad" in block
    assert "authoritative" in block
    assert continuity_scratchpad_seed("notes", "job_x").startswith("# continued from job_x")
    print("job_continuity self-test passed")