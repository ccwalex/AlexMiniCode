"""
Python shim for the gen2-core Rust sidecar.

Set GEN2_CORE=off to force Python implementations. When the binary is missing,
all calls fall back silently.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


def core_enabled() -> bool:
    flag = str(os.environ.get("GEN2_CORE", "on") or "on").strip().lower()
    return flag not in ("0", "false", "off", "no")


def _agent_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def binary_path() -> Path | None:
    env = os.environ.get("GEN2_CORE_BIN", "").strip()
    if env:
        p = Path(env)
        return p if p.exists() else None
    candidates = [
        _agent_dir() / "agent-core" / "target" / "release" / "gen2-core",
        _agent_dir() / "agent-core" / "target" / "debug" / "gen2-core",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def _invoke(subcommand: str, payload: dict) -> dict | None:
    if not core_enabled():
        return None
    binary = binary_path()
    if binary is None:
        return None
    env = os.environ.copy()
    env.setdefault("GEN2_MODULES", str(_agent_dir() / "modules"))
    try:
        proc = subprocess.run(
            [str(binary), subcommand],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            check=False,
            env=env,
        )
    except Exception:
        return None
    if proc.returncode != 0 and not proc.stdout:
        return None
    try:
        return json.loads(proc.stdout.decode("utf-8"))
    except Exception:
        return None


def write_file_core(path, content, verification=None) -> tuple[bool, str] | None:
    from cfg import CFG

    payload = {
        "path": path,
        "content": content,
        "project_root": CFG.PROJECT_ROOT,
        "content_hash": (
            verification.get("content_hash")
            if isinstance(verification, dict)
            else None
        ),
    }
    out = _invoke("write-file", payload)
    if not isinstance(out, dict):
        return None
    if out.get("success"):
        return True, str(out.get("message") or f"written to {path}")
    return False, str(out.get("message") or out.get("error") or "gen2-core write failed")


def deterministic_check_core(path, content) -> dict | None:
    payload = {"path": path, "content": content}
    out = _invoke("check", payload)
    return out if isinstance(out, dict) else None


def trim_shell_output_core(
    text,
    error_only=True,
    max_chars=8000,
    keep_head_lines=5,
    keep_tail_lines=60,
    collapse_duplicates=True,
    max_line_len=400,
    mark_budget_cut=True,
) -> dict | None:
    payload = {
        "text": text,
        "error_only": bool(error_only),
        "max_chars": int(max_chars),
        "keep_head_lines": int(keep_head_lines),
        "keep_tail_lines": int(keep_tail_lines),
        "collapse_duplicates": bool(collapse_duplicates),
        "max_line_len": int(max_line_len),
        "mark_budget_cut": bool(mark_budget_cut),
    }
    out = _invoke("trim-shell", payload)
    return out if isinstance(out, dict) else None