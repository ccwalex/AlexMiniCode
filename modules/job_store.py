"""
Persistent job queue, foreground/background runners, and worker spawn/reap logic.

Path accessors (memory_dir, project_root, worker_script, source_dir) are module-level
functions so tests can patch them via unittest.mock.patch.object(job_store, ...).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

TERMINAL = frozenset({"completed", "failed", "cancelled"})
MAX_PARALLEL_JOBS = 16
_jobs_lock = threading.RLock()


def source_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def project_root() -> Path:
    return source_dir().parent


def worker_script() -> Path:
    return source_dir() / "run_gen2_job_worker.py"


def memory_dir() -> Path:
    return project_root() / "agent_memory"


def jobs_dir() -> Path:
    return memory_dir() / "jobs"


def queue_file() -> Path:
    return jobs_dir() / "queue.json"


def current_file() -> Path:
    return jobs_dir() / "current.json"


def background_file() -> Path:
    return jobs_dir() / "background.json"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path, default=None):
    p = Path(path)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path, obj):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def write_text(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(text), encoding="utf-8")


def ensure_storage():
    jobs_dir().mkdir(parents=True, exist_ok=True)
    if not isinstance(read_json(queue_file(), []), list):
        write_json(queue_file(), [])
    if not isinstance(read_json(current_file(), {}), dict):
        write_json(current_file(), {})
    if not isinstance(read_json(background_file(), []), list):
        write_json(background_file(), [])


def safe_job_id(j):
    if not isinstance(j, str) or not j.strip():
        raise ValueError("empty job id")
    j = j.strip()
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.")
    if any(c not in allowed for c in j):
        raise ValueError("invalid job id")
    return j


def job_dir(j):
    j = safe_job_id(j)
    root = jobs_dir().resolve()
    p = (root / j).resolve()
    if p != root and root not in p.parents:
        raise ValueError("job path escape")
    return p


def load_queue():
    q = read_json(queue_file(), [])
    if not isinstance(q, list):
        q = []
    seen = set()
    out = []
    for x in q:
        try:
            x = safe_job_id(x)
        except Exception:
            continue
        if x not in seen:
            out.append(x)
            seen.add(x)
    if out != q:
        save_queue(out)
    return out


def save_queue(q):
    write_json(queue_file(), q)


def load_current():
    c = read_json(current_file(), {})
    return c if isinstance(c, dict) else {}


def save_current(c):
    write_json(current_file(), c or {})


def load_background():
    bg = read_json(background_file(), [])
    if not isinstance(bg, list):
        return []
    out = []
    seen = set()
    for e in bg:
        n = _normalize_running_entry(e)
        if not n:
            continue
        jid = n["job_id"]
        if jid in seen:
            continue
        seen.add(jid)
        out.append(n)
    return out


def save_background(entries):
    out = []
    if isinstance(entries, list):
        seen = set()
        for e in entries:
            n = _normalize_running_entry(e)
            if not n or n["job_id"] in seen:
                continue
            seen.add(n["job_id"])
            out.append(n)
    write_json(background_file(), out)
    return out


def _normalize_running_entry(c):
    if not isinstance(c, dict):
        return None
    jid = c.get("job_id")
    if not jid:
        return None
    try:
        jid = safe_job_id(jid)
    except Exception:
        return None
    out = dict(c)
    out["job_id"] = jid
    return out


def running_entries():
    out = []
    seen = set()
    cur = _normalize_running_entry(load_current())
    if cur:
        out.append(cur)
        seen.add(cur["job_id"])
    for e in load_background():
        if e["job_id"] in seen:
            continue
        out.append(e)
        seen.add(e["job_id"])
    return out


def running_job_ids():
    return [e["job_id"] for e in running_entries()]


def running_count():
    return len(running_job_ids())


def alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def update_status(j, **kw):
    p = job_dir(j) / "status.json"
    st = read_json(p, {})
    if not isinstance(st, dict):
        st = {}
    st.update(kw)
    st["updated_at"] = now()
    write_json(p, st)
    return st


def _reap_job_entry(c):
    """Return entry if still running; else mark finished from result.json and return None."""
    c = _normalize_running_entry(c)
    if not c:
        return None
    jid, pid = c["job_id"], c.get("pid")
    st = read_json(job_dir(jid) / "status.json", {}) or {}
    if st.get("status") in TERMINAL:
        return None
    if pid and alive(pid):
        return c
    res = read_json(job_dir(jid) / "result.json", None)
    if isinstance(res, dict):
        if str(res.get("status") or "").lower() == "cancelled":
            update_status(
                jid,
                status="cancelled",
                success=False,
                ended_at=st.get("ended_at") or now(),
                reason=res.get("reason", "cancelled"),
            )
        else:
            ok = bool(res.get("success"))
            update_status(
                jid,
                status="completed" if ok else "failed",
                success=ok,
                ended_at=st.get("ended_at") or now(),
                reason=res.get("reason", "worker finished"),
            )
    else:
        update_status(
            jid,
            status="failed",
            success=False,
            ended_at=now(),
            reason="worker process ended without result.json",
        )
    return None


def refresh_background():
    with _jobs_lock:
        ensure_storage()
        kept = []
        for e in load_background():
            live = _reap_job_entry(e)
            if live:
                kept.append(live)
        return save_background(kept)


def refresh_current():
    with _jobs_lock:
        c = _normalize_running_entry(load_current())
        live = _reap_job_entry(c) if c else None
        if live:
            save_current(live)
            return live
        save_current({})
        return None


def refresh_running():
    with _jobs_lock:
        cur = refresh_current()
        bg = refresh_background()
        return {"current": cur, "background": bg, "running_count": running_count()}


def scheduler_snapshot():
    return {
        "queue": load_queue(),
        "current": load_current() or {},
        "background": load_background(),
        "running_count": running_count(),
    }


def _spawn_job_unlocked(jid):
    jid = safe_job_id(jid)
    d = job_dir(jid)
    w = worker_script()
    if not w.exists():
        update_status(
            jid,
            status="failed",
            success=False,
            ended_at=now(),
            reason=f"worker not found: {w}",
        )
        return None, "worker not found"
    cmd = [sys.executable, "-u", str(w), "--job-dir", str(d.resolve())]
    p = subprocess.Popen(
        cmd,
        cwd=str(project_root()),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    entry = {"job_id": jid, "pid": p.pid, "started_at": now(), "cmd": cmd}
    update_status(
        jid,
        status="running",
        success=None,
        pid=p.pid,
        started_at=entry["started_at"],
        reason="worker started",
    )
    return entry, None


def start_next():
    with _jobs_lock:
        ensure_storage()
        cur = refresh_current()
        refresh_background()
        if cur and cur.get("job_id"):
            return {
                "started": False,
                "reason": "job already running",
                "current": cur,
                **scheduler_snapshot(),
            }
        if running_count() >= MAX_PARALLEL_JOBS:
            return {
                "started": False,
                "reason": "parallel job limit",
                "max_parallel_jobs": MAX_PARALLEL_JOBS,
                **scheduler_snapshot(),
            }
        q = load_queue()
        while q:
            jid = q.pop(0)
            st = read_json(job_dir(jid) / "status.json", {}) or {}
            if st.get("status") in TERMINAL:
                continue
            if jid in set(running_job_ids()):
                continue
            save_queue(q)
            entry, err = _spawn_job_unlocked(jid)
            if err:
                return {"started": False, "reason": err, **scheduler_snapshot()}
            save_current(entry)
            return {
                "started": True,
                "current": entry,
                "reason": "worker started",
                **scheduler_snapshot(),
            }
        save_queue(q)
        return {
            "started": False,
            "reason": "queue empty",
            "current": None,
            **scheduler_snapshot(),
        }


def create_job(config):
    with _jobs_lock:
        ensure_storage()
        jid = (
            "job_"
            + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            + "_"
            + uuid.uuid4().hex[:8]
        )
        d = job_dir(jid)
        d.mkdir(parents=True, exist_ok=False)
        t = now()
        shell_exec = (
            config.get("shell_execution")
            if isinstance(config.get("shell_execution"), dict)
            else {}
        )
        task_preview = str(config.get("original_prompt", config.get("task", "")) or "")
        if str(config.get("job_mode") or "") == "memory_inspection":
            task_preview = "[memory inspection] " + task_preview
        st = {
            "job_id": jid,
            "status": "queued",
            "success": None,
            "created_at": t,
            "updated_at": t,
            "started_at": None,
            "ended_at": None,
            "pid": None,
            "reason": "queued",
            "llm_source": config.get("llm_source"),
            "model": config.get("model"),
            "effort": config.get("effort"),
            "max_tokens": config.get("max_tokens"),
            "task_preview": task_preview[:300],
            "shell_mode": shell_exec.get("mode") or "host",
            "docker_container": shell_exec.get("container") or None,
            "job_mode": config.get("job_mode"),
        }
        write_json(d / "config.json", config)
        write_json(d / "status.json", st)
        write_text(d / "stdout.log", "")
        write_text(d / "stderr.log", "")
        write_text(d / "task.txt", config.get("task", ""))
        q = load_queue()
        q.append(jid)
        save_queue(q)
        return jid


def tick():
    with _jobs_lock:
        refresh_running()
        s = start_next()
        return {**scheduler_snapshot(), "started": s}


def reconcile_on_startup():
    """Reap finished workers once at daemon/GUI startup."""
    with _jobs_lock:
        ensure_storage()
        before = scheduler_snapshot()
        refresh_running()
        after = scheduler_snapshot()
        return {"before": before, "after": after}