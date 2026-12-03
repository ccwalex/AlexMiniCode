"""
Docker exec shell execution: list containers, preferences, command wrapping.

v1: attach to running containers via docker exec only. Labels/launch metadata
is returned raw for later annotation parsing and LLM auto-routing.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from copy import deepcopy
from pathlib import Path

from safe_path import safe_path

MODULE_METADATA = {
    "name": "docker_exec",
    "type": "function",
    "description": "List Docker containers, persist allowlists, wrap shell commands for docker exec.",
    "functions": [
        {
            "name": "wrap_docker_exec",
            "inputs": {"cmd": "str", "container": "str", "workdir": "optional str"},
            "outputs": "str wrapped command",
        },
    ],
}

CONFIG_REL_PATH = "agent_memory/docker_config.json"
SHELL_MODES = ("host", "docker")
RESERVED_MODES = ("auto",)

ENV_SHELL_MODE = "AGENT_SHELL_MODE"
ENV_DOCKER_CONTAINER = "AGENT_DOCKER_CONTAINER"
ENV_DOCKER_WORKDIR = "AGENT_DOCKER_WORKDIR"

_DOCKER_EXEC_PREFIX_RE = re.compile(r"^\s*docker\s+exec\b", re.IGNORECASE)


def _config_path() -> Path:
    return Path(safe_path(CONFIG_REL_PATH))


def default_docker_config() -> dict:
    return {
        "enabled_containers": [],
        "default_container": "",
        "workdir_by_container": {},
    }


def normalize_docker_config(config: dict | None) -> dict:
    base = default_docker_config()
    if not isinstance(config, dict):
        return deepcopy(base)
    enabled = config.get("enabled_containers")
    if not isinstance(enabled, list):
        enabled = []
    base["enabled_containers"] = [
        str(x).strip() for x in enabled if str(x or "").strip()
    ]
    base["default_container"] = str(config.get("default_container") or "").strip()
    wmap = config.get("workdir_by_container")
    if isinstance(wmap, dict):
        base["workdir_by_container"] = {
            str(k).strip(): str(v).strip()
            for k, v in wmap.items()
            if str(k).strip() and str(v).strip()
        }
    return base


def load_docker_config() -> dict:
    path = _config_path()
    if not path.exists():
        return default_docker_config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default_docker_config()
    return normalize_docker_config(raw)


def save_docker_config(config: dict) -> dict:
    normalized = normalize_docker_config(config)
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(normalized, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return normalized


def _run_docker_json(args: list[str], timeout: float = 30.0) -> tuple[bool, str]:
    cmd = ["docker", *args]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return False, "docker CLI not found on PATH"
    except subprocess.TimeoutExpired:
        return False, "docker command timed out"
    except Exception as e:
        return False, str(e)
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        return False, err or f"docker exited {result.returncode}"
    return True, result.stdout


def _strip_leading_slash(name: str) -> str:
    return name.lstrip("/")


def _container_aliases(entry: dict) -> set[str]:
    aliases: set[str] = set()
    cid = str(entry.get("id") or "").strip()
    name = str(entry.get("name") or "").strip()
    if cid:
        aliases.add(cid)
        if len(cid) >= 12:
            aliases.add(cid[:12])
    if name:
        aliases.add(name)
        aliases.add(_strip_leading_slash(name))
    return {a for a in aliases if a}


def _extract_launch(inspect_row: dict | None) -> dict:
    inspect_row = inspect_row if isinstance(inspect_row, dict) else {}
    cfg = inspect_row.get("Config") if isinstance(inspect_row.get("Config"), dict) else {}
    host = inspect_row.get("HostConfig") if isinstance(inspect_row.get("HostConfig"), dict) else {}
    labels = cfg.get("Labels") if isinstance(cfg.get("Labels"), dict) else {}
    return {
        "Cmd": cfg.get("Cmd"),
        "Entrypoint": cfg.get("Entrypoint"),
        "Env": cfg.get("Env"),
        "WorkingDir": cfg.get("WorkingDir") or "",
        "labels": labels,
        "Binds": host.get("Binds"),
        "Runtime": host.get("Runtime"),
        "DeviceRequests": host.get("DeviceRequests"),
    }


def _merge_ps_inspect(ps_row: dict, inspect_by_id: dict[str, dict]) -> dict:
    cid = str(ps_row.get("ID") or ps_row.get("Id") or "").strip()
    names_raw = str(ps_row.get("Names") or "").strip()
    name = ""
    if names_raw:
        first = names_raw.split(",")[0].strip()
        name = _strip_leading_slash(first)

    inspect_row = inspect_by_id.get(cid) or inspect_by_id.get(cid[:12]) or {}
    launch = _extract_launch(inspect_row)
    if not launch.get("WorkingDir") and inspect_row:
        launch = _extract_launch(inspect_row)

    labels = launch.get("labels") or {}
    if not isinstance(labels, dict):
        labels = {}

    image = str(ps_row.get("Image") or "").strip()
    status = str(ps_row.get("Status") or ps_row.get("State") or "").strip()

    out = {
        "id": cid,
        "name": name or cid[:12],
        "image": image,
        "status": status,
        "labels": labels,
        "launch": {
            "Cmd": launch.get("Cmd"),
            "Entrypoint": launch.get("Entrypoint"),
            "Env": launch.get("Env"),
            "Binds": launch.get("Binds"),
            "Runtime": launch.get("Runtime"),
            "DeviceRequests": launch.get("DeviceRequests"),
            "WorkingDir": launch.get("WorkingDir") or "",
        },
    }
    return out


def list_running_containers(*, include_inspect: bool = True) -> dict:
    """
    Return running containers from docker ps, optionally enriched with inspect.
    """
    ok, out = _run_docker_json(["ps", "--format", "{{json .}}"])
    if not ok:
        return {"success": False, "error": out, "containers": []}

    ps_rows: list[dict] = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ps_rows.append(json.loads(line))
        except Exception:
            continue

    inspect_by_id: dict[str, dict] = {}
    if include_inspect and ps_rows:
        ids = [
            str(r.get("ID") or r.get("Id") or "").strip()
            for r in ps_rows
            if str(r.get("ID") or r.get("Id") or "").strip()
        ]
        if ids:
            ok2, out2 = _run_docker_json(["inspect", *ids], timeout=60.0)
            if ok2:
                try:
                    for row in json.loads(out2):
                        if not isinstance(row, dict):
                            continue
                        iid = str(row.get("Id") or "").strip()
                        if iid:
                            inspect_by_id[iid] = row
                            inspect_by_id[iid[:12]] = row
                except Exception:
                    pass

    containers = [_merge_ps_inspect(r, inspect_by_id) for r in ps_rows]
    return {"success": True, "containers": containers, "error": None}


def _container_is_enabled(container_ref: str, enabled: list[str], containers: list[dict]) -> bool:
    ref = str(container_ref or "").strip()
    if not ref:
        return False
    enabled_set = {str(x).strip() for x in enabled if str(x).strip()}
    if ref in enabled_set:
        return True
    for c in containers:
        if ref in _container_aliases(c):
            aliases = _container_aliases(c)
            if aliases & enabled_set:
                return True
    return False


def _resolve_container_ref(container_ref: str, containers: list[dict]) -> str | None:
    ref = str(container_ref or "").strip()
    if not ref:
        return None
    for c in containers:
        aliases = _container_aliases(c)
        if ref in aliases:
            return c.get("name") or ref
    for c in containers:
        name = str(c.get("name") or "")
        if name and (name == ref or _strip_leading_slash(name) == _strip_leading_slash(ref)):
            return name
    return None


def containers_for_job_picker() -> dict:
    """
    Enabled AND currently running containers for the job submit dropdown.
    """
    cfg = load_docker_config()
    listed = list_running_containers()
    if not listed.get("success"):
        return listed

    all_c = listed.get("containers") or []
    enabled = cfg.get("enabled_containers") or []
    picked = []
    for c in all_c:
        if _container_is_enabled(c.get("name") or c.get("id"), enabled, all_c):
            row = dict(c)
            row["enabled"] = True
            wmap = cfg.get("workdir_by_container") or {}
            row["preferred_workdir"] = wmap.get(c.get("name")) or wmap.get(c.get("id")) or ""
            picked.append(row)

    return {
        "success": True,
        "containers": picked,
        "default_container": cfg.get("default_container") or "",
        "config": cfg,
    }


def bootstrap_docker_api() -> dict:
    cfg = load_docker_config()
    listed = list_running_containers()
    containers = listed.get("containers") or []
    enabled_set = set(cfg.get("enabled_containers") or [])

    annotated = []
    for c in containers:
        row = dict(c)
        row["enabled"] = _container_is_enabled(
            c.get("name") or c.get("id"),
            list(enabled_set),
            containers,
        )
        wmap = cfg.get("workdir_by_container") or {}
        row["preferred_workdir"] = (
            wmap.get(c.get("name")) or wmap.get(c.get("id")) or ""
        )
        annotated.append(row)

    return {
        "success": listed.get("success", False),
        "error": listed.get("error"),
        "containers": annotated,
        "config": cfg,
        "modes": list(SHELL_MODES),
    }


def normalize_shell_execution(
    raw: dict | None,
    *,
    validate_running: bool = True,
) -> dict:
    """
    Normalize job shell_execution snapshot. Raises ValueError on invalid docker selection.
    """
    if not isinstance(raw, dict):
        return {"mode": "host"}

    mode = str(raw.get("mode") or "host").strip().lower()
    if mode in RESERVED_MODES:
        raise ValueError(f'shell_execution mode "{mode}" is not implemented yet')
    if mode not in SHELL_MODES:
        raise ValueError(f'invalid shell_execution mode: {mode!r}')

    if mode == "host":
        return {"mode": "host"}

    container = str(raw.get("container") or "").strip()
    if not container:
        raise ValueError("shell_execution.container required when mode is docker")

    cfg = load_docker_config()
    workdir = str(raw.get("workdir") or "").strip()
    if not workdir:
        wmap = cfg.get("workdir_by_container") or {}
        workdir = str(wmap.get(container) or "").strip()

    if validate_running:
        listed = list_running_containers()
        if not listed.get("success"):
            raise ValueError(f"cannot validate container: {listed.get('error')}")

        containers = listed.get("containers") or []
        if not _container_is_enabled(container, cfg.get("enabled_containers") or [], containers):
            raise ValueError(
                f"container {container!r} is not enabled or not running"
            )
        resolved = _resolve_container_ref(container, containers)
        if not resolved:
            raise ValueError(f"container {container!r} is not running")
        container = resolved
        if not workdir:
            for c in containers:
                if container in _container_aliases(c):
                    workdir = str(
                        (c.get("launch") or {}).get("WorkingDir") or ""
                    ).strip()
                    break

    out = {"mode": "docker", "container": container}
    if workdir:
        out["workdir"] = workdir
    return out


def apply_shell_execution_env(shell_execution: dict | None) -> None:
    """Set process environment for the job worker (subagents inherit via os.environ)."""
    shell_execution = shell_execution if isinstance(shell_execution, dict) else {}
    mode = str(shell_execution.get("mode") or "host").strip().lower()
    os.environ[ENV_SHELL_MODE] = mode if mode in SHELL_MODES else "host"

    container = str(shell_execution.get("container") or "").strip()
    workdir = str(shell_execution.get("workdir") or "").strip()

    if container:
        os.environ[ENV_DOCKER_CONTAINER] = container
    else:
        os.environ.pop(ENV_DOCKER_CONTAINER, None)

    if workdir:
        os.environ[ENV_DOCKER_WORKDIR] = workdir
    else:
        os.environ.pop(ENV_DOCKER_WORKDIR, None)


def get_shell_execution_from_env() -> dict:
    mode = str(os.environ.get(ENV_SHELL_MODE) or "host").strip().lower()
    if mode not in SHELL_MODES:
        mode = "host"
    container = str(os.environ.get(ENV_DOCKER_CONTAINER) or "").strip()
    workdir = str(os.environ.get(ENV_DOCKER_WORKDIR) or "").strip()
    if mode != "docker" or not container:
        return {"mode": "host"}
    out = {"mode": "docker", "container": container}
    if workdir:
        out["workdir"] = workdir
    return out


def is_docker_wrapped(cmd: str) -> bool:
    return bool(_DOCKER_EXEC_PREFIX_RE.match(str(cmd or "")))


def wrap_docker_exec(cmd: str, container: str, workdir: str | None = None) -> str:
    """
    Wrap inner shell command for docker exec. Caller must not pass already-wrapped commands.
    """
    inner = str(cmd or "")
    container = str(container or "").strip()
    if not container:
        raise ValueError("container required for docker exec wrap")

    if is_docker_wrapped(inner):
        return inner

    quoted = shlex.quote(inner)
    parts = ["docker", "exec", "-i"]
    wd = str(workdir or "").strip()
    if wd:
        parts.extend(["-w", wd])
    parts.append(container)
    parts.extend(["bash", "-lc", quoted])
    return " ".join(parts)


def maybe_wrap_for_job(cmd: str) -> str:
    """Apply docker exec wrap when AGENT_SHELL_MODE=docker."""
    spec = get_shell_execution_from_env()
    if spec.get("mode") != "docker":
        return cmd
    return wrap_docker_exec(
        cmd,
        spec.get("container") or "",
        spec.get("workdir"),
    )


if __name__ == "__main__":
    print(json.dumps(bootstrap_docker_api(), indent=2)[:2000])