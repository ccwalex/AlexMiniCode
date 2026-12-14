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
ENV_DOCKER_HOST_PATH = "AGENT_DOCKER_HOST_PATH"
ENV_DOCKER_PATH = "AGENT_DOCKER_PATH"
ENV_DOCKER_FALLBACK_HOST = "AGENT_DOCKER_FALLBACK_HOST"

_DOCKER_EXEC_PREFIX_RE = re.compile(r"^\s*docker\s+exec\b", re.IGNORECASE)
_DOCKER_CLI_INNER_RE = re.compile(
    r"(?:^|[\s;&|]|&&)\s*docker\s+(?:exec|run|container|compose|build|create)\b",
    re.IGNORECASE,
)
_PATH_BOUNDARY_BEFORE = frozenset(' \t\n\r"\'=:(,[{')


def _config_path() -> Path:
    return Path(safe_path(CONFIG_REL_PATH))


def default_docker_config() -> dict:
    return {
        "enabled_containers": [],
        "default_container": "",
        "workdir_by_container": {},
        "path_map_by_container": {},
        "default_fallback_host": False,
    }


def _coerce_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return False


def normalize_map_path(path: str) -> str:
    """Normalize a path-map directory (no trailing slash except root)."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    p = os.path.normpath(raw)
    if not p or p == ".":
        return ""
    if p != "/" and p.endswith(os.sep):
        p = p.rstrip(os.sep)
    return p


def normalize_path_map_entry(entry: dict | None) -> dict | None:
    if not isinstance(entry, dict):
        return None
    host_path = normalize_map_path(entry.get("host_path") or "")
    docker_path = normalize_map_path(entry.get("docker_path") or "")
    if not host_path or not docker_path:
        return None
    return {"host_path": host_path, "docker_path": docker_path}


def _is_path_prefix_at(text: str, index: int, src: str) -> bool:
    if not src or not text.startswith(src, index):
        return False
    if index > 0 and text[index - 1] not in _PATH_BOUNDARY_BEFORE:
        return False
    end = index + len(src)
    if end < len(text) and text[end] not in ("/", " ", "\t", "\n", "\r", '"', "'", ")", ",", ";", ":", "|", "&"):
        return False
    return True


def rewrite_path_prefix(text: str, src: str, dst: str) -> str:
    """
    Replace absolute path prefix src with dst in text. Skips mid-token matches.
    """
    src = normalize_map_path(src)
    dst = normalize_map_path(dst)
    if not src or not dst or src == dst:
        return text
    text = str(text or "")
    out: list[str] = []
    i = 0
    while i < len(text):
        if _is_path_prefix_at(text, i, src):
            out.append(dst)
            i += len(src)
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _project_root() -> str:
    try:
        from cfg import CFG

        return str(CFG.PROJECT_ROOT)
    except Exception:
        return os.getcwd()


_AGENT_LABEL_KEYS = {
    "host_path": (
        "agent.host_path",
        "agent.shell.host_path",
        "com.agent.host_path",
    ),
    "docker_path": (
        "agent.docker_path",
        "agent.shell.docker_path",
        "com.agent.docker_path",
    ),
    "workdir": (
        "agent.workdir",
        "agent.shell.workdir",
        "com.agent.workdir",
    ),
}


def parse_bind_spec(bind: str) -> dict | None:
    """
    Parse a HostConfig Binds entry: host-src:container-dst[:mode].
    Named volumes are returned with named_volume=True (skipped for path mapping).
    """
    bind = str(bind or "").strip()
    if not bind or ":" not in bind:
        return None
    parts = bind.rsplit(":", 2)
    if len(parts) == 3:
        src, dest, _mode = parts
    elif len(parts) == 2:
        src, dest = parts
    else:
        return None
    src = src.strip()
    dest = dest.strip()
    if not dest:
        return None
    named = not (src.startswith("/") or src.startswith("."))
    return {
        "source": src,
        "destination": dest,
        "named_volume": named,
    }


def parse_binds_list(binds: list | tuple | None) -> list[dict]:
    out: list[dict] = []
    if not isinstance(binds, (list, tuple)):
        return out
    for item in binds:
        parsed = parse_bind_spec(str(item or ""))
        if not parsed or parsed.get("named_volume"):
            continue
        out.append(
            {
                "source": parsed["source"],
                "destination": parsed["destination"],
            }
        )
    return out


def parse_agent_labels(labels: dict | None) -> dict:
    """Read agent path annotations from Docker container labels."""
    labels = labels if isinstance(labels, dict) else {}
    lower_map = {str(k).lower(): str(v).strip() for k, v in labels.items() if v is not None}
    out: dict[str, str] = {}
    for field, candidates in _AGENT_LABEL_KEYS.items():
        for cand in candidates:
            val = lower_map.get(cand.lower())
            if val:
                out[field] = val
                break
    return out


def container_mounts(container: dict) -> list[dict]:
    """Inspect Mounts plus parsed HostConfig Binds (deduped)."""
    seen: set[tuple[str, str]] = set()
    merged: list[dict] = []
    for m in container.get("mounts") or []:
        if not isinstance(m, dict):
            continue
        src = normalize_map_path(str(m.get("source") or ""))
        dest = normalize_map_path(str(m.get("destination") or ""))
        if not src or not dest:
            continue
        key = (src, dest)
        if key in seen:
            continue
        seen.add(key)
        merged.append({"source": src, "destination": dest})
    launch = container.get("launch") if isinstance(container.get("launch"), dict) else {}
    for m in parse_binds_list(launch.get("Binds")):
        src = normalize_map_path(m["source"])
        dest = normalize_map_path(m["destination"])
        key = (src, dest)
        if key in seen:
            continue
        seen.add(key)
        merged.append({"source": src, "destination": dest})
    return merged


def auto_path_map_from_container(
    container: dict,
    project_root: str | None = None,
) -> dict:
    """
    Auto-detect host/docker path map from labels, then bind mounts.
    Returns host_path, docker_path, optional workdir, and parse_source.
    """
    root = project_root or _project_root()
    labels_parsed = parse_agent_labels(container.get("labels"))
    hp = normalize_map_path(labels_parsed.get("host_path") or "")
    dp = normalize_map_path(labels_parsed.get("docker_path") or "")
    if hp and dp:
        out: dict = {"host_path": hp, "docker_path": dp, "parse_source": "labels"}
        wd = normalize_map_path(labels_parsed.get("workdir") or "")
        if wd:
            out["workdir"] = wd
        return out

    mounts = container_mounts(container)
    suggested = suggest_path_map_from_mounts(mounts, root)
    if suggested:
        out = dict(suggested)
        out["parse_source"] = "binds" if mounts else "mounts"
        wd = normalize_map_path(labels_parsed.get("workdir") or "")
        if wd:
            out["workdir"] = wd
        return out

    wd = normalize_map_path(labels_parsed.get("workdir") or "")
    if wd:
        return {"workdir": wd, "parse_source": "labels"}
    return {}


def suggest_path_map_from_mounts(mounts: list[dict], project_root: str) -> dict:
    """Suggest host_path / docker_path when a bind mount covers project_root."""
    root = normalize_map_path(os.path.abspath(project_root))
    if not root:
        return {}
    for m in mounts:
        if not isinstance(m, dict):
            continue
        src = normalize_map_path(str(m.get("source") or ""))
        dest = normalize_map_path(str(m.get("destination") or ""))
        if not src or not dest:
            continue
        if root == src:
            return {"host_path": root, "docker_path": dest}
        prefix = src + os.sep
        if root.startswith(prefix):
            rel = os.path.relpath(root, src)
            docker_path = normalize_map_path(os.path.join(dest, rel))
            return {"host_path": root, "docker_path": docker_path}
    return {}


def _path_map_for_container_key(cfg: dict, container: str) -> dict | None:
    pmap = cfg.get("path_map_by_container") or {}
    if not isinstance(pmap, dict):
        return None
    container = str(container or "").strip()
    if container in pmap:
        return normalize_path_map_entry(pmap[container])
    for key, entry in pmap.items():
        if str(key).strip() == container:
            return normalize_path_map_entry(entry)
    return None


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
    pmap = config.get("path_map_by_container")
    if isinstance(pmap, dict):
        normalized_pmap: dict[str, dict] = {}
        for k, v in pmap.items():
            key = str(k).strip()
            if not key:
                continue
            entry = normalize_path_map_entry(v if isinstance(v, dict) else None)
            if entry:
                normalized_pmap[key] = entry
        base["path_map_by_container"] = normalized_pmap
    if "default_fallback_host" in config:
        base["default_fallback_host"] = _coerce_bool(config.get("default_fallback_host"))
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


def _extract_mounts(inspect_row: dict | None) -> list[dict]:
    inspect_row = inspect_row if isinstance(inspect_row, dict) else {}
    mounts = inspect_row.get("Mounts")
    if not isinstance(mounts, list):
        return []
    out: list[dict] = []
    for m in mounts:
        if not isinstance(m, dict):
            continue
        source = str(m.get("Source") or "").strip()
        destination = str(m.get("Destination") or "").strip()
        if source and destination:
            out.append({"source": source, "destination": destination})
    return out


def _container_preference_rows(cfg: dict, c: dict) -> dict:
    """Attach workdir, saved path map, and inspect-based suggestions to a container row."""
    name = c.get("name")
    cid = c.get("id")
    wmap = cfg.get("workdir_by_container") or {}
    preferred_workdir = wmap.get(name) or wmap.get(cid) or ""
    pmap = _path_map_for_container_key(cfg, name) or _path_map_for_container_key(cfg, cid or "")
    parsed = auto_path_map_from_container(c)
    suggested = {
        k: parsed[k]
        for k in ("host_path", "docker_path", "workdir")
        if parsed.get(k)
    }
    row_extras = {
        "preferred_workdir": preferred_workdir,
        "path_map": pmap or {},
        "suggested_path_map": suggested,
        "parsed_path_map": parsed,
        "parsed_annotations": parse_agent_labels(c.get("labels")),
    }
    return row_extras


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
    mounts = _extract_mounts(inspect_row)

    out = {
        "id": cid,
        "name": name or cid[:12],
        "image": image,
        "status": status,
        "labels": labels,
        "mounts": mounts,
        "parsed_annotations": parse_agent_labels(labels),
        "launch": {
            "Cmd": launch.get("Cmd"),
            "Entrypoint": launch.get("Entrypoint"),
            "Env": launch.get("Env"),
            "Binds": launch.get("Binds"),
            "Runtime": launch.get("Runtime"),
            "DeviceRequests": launch.get("DeviceRequests"),
            "WorkingDir": launch.get("WorkingDir") or "",
            "Mounts": mounts,
        },
    }
    merged_mounts = container_mounts(out)
    out["mounts"] = merged_mounts
    out["launch"]["Mounts"] = merged_mounts
    out["parsed_path_map"] = auto_path_map_from_container(out)
    return out


def _apply_auto_path_map_from_row(
    c: dict,
    host_path: str,
    docker_path: str,
    workdir: str,
) -> tuple[str, str, str]:
    host_path = normalize_map_path(host_path)
    docker_path = normalize_map_path(docker_path)
    if not workdir:
        ann = parse_agent_labels(c.get("labels"))
        workdir = str(ann.get("workdir") or "").strip()
    if not host_path or not docker_path:
        auto = auto_path_map_from_container(c)
        if auto.get("host_path") and not host_path:
            host_path = normalize_map_path(auto["host_path"])
        if auto.get("docker_path") and not docker_path:
            docker_path = normalize_map_path(auto["docker_path"])
        if not workdir and auto.get("workdir"):
            workdir = str(auto["workdir"]).strip()
    return host_path, docker_path, workdir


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
            row.update(_container_preference_rows(cfg, c))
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
        row.update(_container_preference_rows(cfg, c))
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
    fallback_host = _coerce_bool(raw.get("fallback_host"))
    if not raw.get("fallback_host") and _coerce_bool(cfg.get("default_fallback_host")):
        fallback_host = True
    workdir = str(raw.get("workdir") or "").strip()
    if not workdir:
        wmap = cfg.get("workdir_by_container") or {}
        workdir = str(wmap.get(container) or "").strip()

    host_path = normalize_map_path(raw.get("host_path") or "")
    docker_path = normalize_map_path(raw.get("docker_path") or "")
    if not host_path or not docker_path:
        saved = _path_map_for_container_key(cfg, container)
        if saved:
            host_path = host_path or saved["host_path"]
            docker_path = docker_path or saved["docker_path"]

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
        for c in containers:
            if container not in _container_aliases(c):
                continue
            if not workdir:
                workdir = str(
                    (c.get("launch") or {}).get("WorkingDir") or ""
                ).strip()
            host_path, docker_path, workdir = _apply_auto_path_map_from_row(
                c, host_path, docker_path, workdir
            )
            break

    if not workdir and docker_path:
        workdir = docker_path

    draft = {
        "mode": "docker",
        "container": container,
        "workdir": workdir,
        "host_path": host_path,
        "docker_path": docker_path,
    }
    if fallback_host and not job_path_map_complete(draft):
        return {
            "mode": "host",
            "fallback_host": True,
            "fallback_reason": "project_path_not_mapped",
            "docker_requested": {
                "container": container,
                "workdir": workdir or None,
            },
        }

    out = {"mode": "docker", "container": container, "fallback_host": fallback_host}
    if workdir:
        out["workdir"] = workdir
    if host_path and docker_path:
        out["host_path"] = host_path
        out["docker_path"] = docker_path
    return out


def apply_shell_execution_env(shell_execution: dict | None) -> None:
    """Set process environment for the job worker (subagents inherit via os.environ)."""
    shell_execution = shell_execution if isinstance(shell_execution, dict) else {}
    mode = str(shell_execution.get("mode") or "host").strip().lower()
    os.environ[ENV_SHELL_MODE] = mode if mode in SHELL_MODES else "host"

    container = str(shell_execution.get("container") or "").strip()
    workdir = str(shell_execution.get("workdir") or "").strip()
    host_path = normalize_map_path(shell_execution.get("host_path") or "")
    docker_path = normalize_map_path(shell_execution.get("docker_path") or "")
    fallback_host = _coerce_bool(shell_execution.get("fallback_host"))

    if container:
        os.environ[ENV_DOCKER_CONTAINER] = container
    else:
        os.environ.pop(ENV_DOCKER_CONTAINER, None)

    if workdir:
        os.environ[ENV_DOCKER_WORKDIR] = workdir
    else:
        os.environ.pop(ENV_DOCKER_WORKDIR, None)

    if host_path and docker_path:
        os.environ[ENV_DOCKER_HOST_PATH] = host_path
        os.environ[ENV_DOCKER_PATH] = docker_path
    else:
        os.environ.pop(ENV_DOCKER_HOST_PATH, None)
        os.environ.pop(ENV_DOCKER_PATH, None)

    if fallback_host:
        os.environ[ENV_DOCKER_FALLBACK_HOST] = "1"
    else:
        os.environ.pop(ENV_DOCKER_FALLBACK_HOST, None)


def get_shell_execution_from_env() -> dict:
    mode = str(os.environ.get(ENV_SHELL_MODE) or "host").strip().lower()
    if mode not in SHELL_MODES:
        mode = "host"
    container = str(os.environ.get(ENV_DOCKER_CONTAINER) or "").strip()
    workdir = str(os.environ.get(ENV_DOCKER_WORKDIR) or "").strip()
    host_path = normalize_map_path(os.environ.get(ENV_DOCKER_HOST_PATH) or "")
    docker_path = normalize_map_path(os.environ.get(ENV_DOCKER_PATH) or "")
    if mode != "docker" or not container:
        return {"mode": "host"}
    out = {"mode": "docker", "container": container}
    if workdir:
        out["workdir"] = workdir
    if host_path and docker_path:
        out["host_path"] = host_path
        out["docker_path"] = docker_path
    if shell_execution_fallback_host(out):
        out["fallback_host"] = True
    return out


def docker_llm_shell_rules(spec: dict | None = None) -> str:
    """Planner/debug prompt text: container FS is only the mapped project dir."""
    spec = spec if isinstance(spec, dict) else get_shell_execution_from_env()
    if spec.get("mode") != "docker":
        return ""
    if not job_path_map_complete(spec) and shell_execution_fallback_host(spec):
        return ""
    host_path = normalize_map_path(spec.get("host_path") or "")
    docker_path = normalize_map_path(spec.get("docker_path") or "")
    workdir = str(spec.get("workdir") or docker_path or "").strip()
    lines = [
        "- /shell runs inside a Docker container, not on the host OS.",
        "- Only the mapped project directory exists as a valid workspace in the container.",
        "- Do not explore outside the project directory: parent folders, /Users, /home, "
        "/Volumes, sibling repos, and other host-only paths are a different filesystem "
        "or missing and are invalid.",
        "- Prefer project-relative paths in /shell. /read, /write, and /edit still use "
        "project-root-relative host paths.",
        "- Do not invoke docker CLI from /shell.",
    ]
    if host_path and docker_path:
        lines.insert(
            1,
            f"- Mapped workspace: host `{host_path}` <-> container `{docker_path}`.",
        )
    if workdir:
        lines.append(f"- Container working directory for /shell is `{workdir}`.")
    return "\n".join(lines)


def docker_llm_shell_rules_block(spec: dict | None = None) -> str:
    body = docker_llm_shell_rules(spec)
    if not body:
        return ""
    return f"<docker_shell_rules>\n{body}\n</docker_shell_rules>"


def is_docker_wrapped(cmd: str) -> bool:
    return bool(_DOCKER_EXEC_PREFIX_RE.match(str(cmd or "")))


def contains_disallowed_docker_cli(cmd: str) -> bool:
    """True when inner command tries to invoke docker CLI (bypassing job wrap)."""
    text = str(cmd or "")
    if is_docker_wrapped(text):
        return True
    return bool(_DOCKER_CLI_INNER_RE.search(text))


def command_uses_host_absolute_paths(cmd: str) -> bool:
    """True when cmd references the host project root as an absolute path."""
    root = normalize_map_path(_project_root())
    text = str(cmd or "")
    if not root or root not in text:
        return False
    idx = 0
    while True:
        pos = text.find(root, idx)
        if pos < 0:
            return False
        if _is_path_prefix_at(text, pos, root):
            return True
        idx = pos + 1


def _docker_cli_available() -> tuple[bool, str]:
    ok, out = _run_docker_json(["version", "--format", "{{.Server.Version}}"], timeout=8.0)
    if ok:
        return True, ""
    return False, out or "docker CLI unavailable"


def validate_docker_runtime(spec: dict) -> tuple[bool, str]:
    """
    Check whether job docker shell mode can run now (container allowlist + CLI).
    """
    spec = spec if isinstance(spec, dict) else {}
    if spec.get("mode") != "docker":
        return True, ""
    container = str(spec.get("container") or "").strip()
    if not container:
        return False, "docker shell mode requires a container"
    ok, err = _docker_cli_available()
    if not ok:
        return False, err
    cfg = load_docker_config()
    listed = list_running_containers()
    if not listed.get("success"):
        return False, listed.get("error") or "cannot list docker containers"
    containers = listed.get("containers") or []
    if not _container_is_enabled(container, cfg.get("enabled_containers") or [], containers):
        return False, f"container {container!r} is not enabled for agent jobs"
    if not _resolve_container_ref(container, containers):
        return False, f"container {container!r} is not running"
    return True, ""


def job_path_map_complete(spec: dict | None) -> bool:
    """True when host_path and docker_path are configured for the job."""
    spec = spec if isinstance(spec, dict) else {}
    hp = normalize_map_path(spec.get("host_path") or "")
    dp = normalize_map_path(spec.get("docker_path") or "")
    return bool(hp and dp)


_PATH_MAP_FALLBACK_MSG = (
    "Project path could not be mapped to docker for this container."
)


def shell_execution_fallback_host(spec: dict | None) -> bool:
    spec = spec if isinstance(spec, dict) else get_shell_execution_from_env()
    if _coerce_bool(spec.get("fallback_host")):
        return True
    return os.environ.get(ENV_DOCKER_FALLBACK_HOST, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def docker_shell_policy(cmd: str, spec: dict | None = None) -> dict:
    """
    Decide whether /shell may run and whether to execute on host instead of docker.

    Returns dict: allowed (bool), reason (str), execute_on_host (bool).
    """
    spec = spec if isinstance(spec, dict) else get_shell_execution_from_env()
    fallback = shell_execution_fallback_host(spec)
    cmd = str(cmd or "")

    if contains_disallowed_docker_cli(cmd):
        return {
            "allowed": False,
            "reason": (
                "Docker CLI commands are not allowed in /shell "
                "(use job shell mode docker or host instead of docker exec/run)."
            ),
            "execute_on_host": False,
        }

    if spec.get("mode") != "docker":
        return {"allowed": True, "reason": "host shell mode", "execute_on_host": True}

    ok, err = validate_docker_runtime(spec)
    if not ok:
        return {"allowed": False, "reason": err, "execute_on_host": False}

    if not job_path_map_complete(spec):
        if fallback:
            return {
                "allowed": True,
                "reason": f"{_PATH_MAP_FALLBACK_MSG} Falling back to host.",
                "execute_on_host": True,
            }
        if command_uses_host_absolute_paths(cmd):
            return {
                "allowed": False,
                "reason": (
                    f"{_PATH_MAP_FALLBACK_MSG} Command uses host absolute paths; "
                    "enable fallback to host or configure path mapping."
                ),
                "execute_on_host": False,
            }
        return {
            "allowed": True,
            "reason": "docker shell mode (relative paths; no path map)",
            "execute_on_host": False,
        }

    return {"allowed": True, "reason": "docker shell mode", "execute_on_host": False}


def wrap_command_for_exec_cancellation(inner: str) -> str:
    """
    Wrap a shell command so SIGTERM/SIGINT/SIGHUP inside the exec session
    tears down the whole in-container foreground process group.
    """
    inner = str(inner or "")
    return (
        "set -m; "
        "trap 'kill -TERM 0' TERM INT HUP; "
        f"{inner}"
    )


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

    body = wrap_command_for_exec_cancellation(inner)
    quoted = shlex.quote(body)
    parts = ["docker", "exec"]
    wd = str(workdir or "").strip()
    if wd:
        parts.extend(["-w", wd])
    parts.append(container)
    parts.extend(["bash", "-c", quoted])
    return " ".join(parts)


def maybe_wrap_for_job(cmd: str, *, force_host: bool = False) -> str:
    """Apply docker exec wrap when AGENT_SHELL_MODE=docker."""
    if force_host:
        return cmd
    spec = get_shell_execution_from_env()
    if spec.get("mode") != "docker":
        return cmd
    policy = docker_shell_policy(cmd, spec)
    if policy.get("execute_on_host"):
        return cmd
    inner = str(cmd or "")
    host_path = spec.get("host_path") or ""
    docker_path = spec.get("docker_path") or ""
    if host_path and docker_path:
        inner = rewrite_path_prefix(inner, host_path, docker_path)
    return wrap_docker_exec(
        inner,
        spec.get("container") or "",
        spec.get("workdir"),
    )


def maybe_remap_shell_output(output: str, *, force_host: bool = False) -> str:
    """Rewrite container paths in shell output back to host paths for logs and planner feedback."""
    if force_host:
        return output
    spec = get_shell_execution_from_env()
    if spec.get("mode") != "docker":
        return output
    host_path = spec.get("host_path") or ""
    docker_path = spec.get("docker_path") or ""
    if host_path and docker_path:
        return rewrite_path_prefix(output, docker_path, host_path)
    return output


if __name__ == "__main__":
    print(json.dumps(bootstrap_docker_api(), indent=2)[:2000])