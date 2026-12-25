#!/usr/bin/env python3
"""Gen2 web GUI with job queue, background runners, tracked-folder registry contexts, file-tree injection, logs, and git."""
import sys

# Keep __pycache__ out of the agent tree and the user's project. This must be
# set before any local import, and it propagates to worker/subagent processes
# and to every /shell child through the inherited environment.
sys.dont_write_bytecode = True
import os
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse, json, shutil, signal, subprocess, threading, time, uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
DEFAULT_MODEL='mini'; DEFAULT_EFFORT='l'; DEFAULT_MAX_TOKENS=16384
DEFAULT_SHELL="""Allow creating and editing project files.
Allow running Python scripts.
Do not allow deleting files unless explicitly requested.
Do not allow shell redirection for file writes."""
TERMINAL={'completed','failed','cancelled'}
MAX_PARALLEL_JOBS=16
_http_server = None
_jobs_lock = threading.RLock()
EXCLUDE_DIRS={'.git','__pycache__','.ipynb_checkpoints','node_modules','.venv','venv','env','.pytest_cache','.mypy_cache','.cursor'}
EXCLUDE_SUFFIXES={'.pyc','.pyo','.png','.jpg','.jpeg','.gif','.webp','.ico','.pdf','.zip','.tar','.gz','.7z','.mp4','.mov','.avi','.sqlite','.db','.parquet','.npy','.npz','.pt','.pth'}
def source_dir(): return Path(__file__).resolve().parent
def project_root(): return source_dir().parent
def modules_dir(): return source_dir()/'modules'
def worker_script(): return source_dir()/'run_gen2_job_worker.py'
def mcp_gateway_script(): return source_dir()/'run_mcp_gateway.py'
def mcp_gateway_log():
    candidates=(jobs_dir()/'mcp_gateway.log', source_dir()/'mcp_gateway.log')
    for candidate in candidates:
        try:
            candidate.parent.mkdir(parents=True,exist_ok=True)
            with open(candidate,'a',encoding='utf-8'): pass
            return candidate
        except Exception: continue
    return source_dir()/'mcp_gateway.log'
def memory_dir(): return project_root()/'agent_memory'
def jobs_dir(): return memory_dir()/'jobs'
def queue_file(): return jobs_dir()/'queue.json'
def current_file(): return jobs_dir()/'current.json'
def background_file(): return jobs_dir()/'background.json'
def now(): return datetime.now(timezone.utc).isoformat()
def ensure_module_path():
    for p in (source_dir(),modules_dir()):
        s=str(p)
        if s not in sys.path: sys.path.insert(0,s)
def read_json(path,default=None):
    p=Path(path)
    if not p.exists(): return default
    try: return json.loads(p.read_text(encoding='utf-8'))
    except Exception: return default
def write_json(path,obj):
    p=Path(path); p.parent.mkdir(parents=True,exist_ok=True); tmp=p.with_suffix(p.suffix+'.tmp'); tmp.write_text(json.dumps(obj,indent=2,ensure_ascii=False),encoding='utf-8'); tmp.replace(p)
def write_text(path,text):
    p=Path(path); p.parent.mkdir(parents=True,exist_ok=True); p.write_text(str(text),encoding='utf-8')
def tail(path,n=50000):
    # Efficient tail: seek near the end instead of reading the whole file.
    p=Path(path)
    if not p.exists(): return ''
    import os as _os
    with p.open('rb') as f:
        f.seek(0,_os.SEEK_END); size=f.tell()
        start=max(0,size-n)
        f.seek(start)
        data=f.read(n)
    text=data.decode('utf-8',errors='replace')
    return text if len(text)<=n else text[-n:]

def log_slice(path, offset=None, cap=50000):
    """Incremental log read. offset=None → full tail (back-compat dict w/ reset=True).
    Otherwise return only bytes after `offset`. Offsets are byte offsets."""
    p=Path(path)
    if not p.exists():
        return {'offset':0,'size':0,'reset':True,'truncated':False,'text':''}
    size=p.stat().st_size
    if offset is None:
        start=max(0,size-cap)
        with p.open('rb') as f:
            f.seek(start); data=f.read(cap)
        return {'offset':size,'size':size,'reset':True,'truncated':size>cap,
                'text':data.decode('utf-8',errors='replace')}
    start=offset
    reset=False
    if not isinstance(start,int) or start<0 or start>size:
        start=max(0,size-cap); reset=True
    with p.open('rb') as f:
        f.seek(start); data=f.read(cap)
    return {'offset':start+len(data),'size':size,'reset':reset,
            'truncated':len(data)>=cap,'text':data.decode('utf-8',errors='replace')}
def resolve_project_path(path):
    root=project_root().resolve(); p=(root/str(path)).resolve()
    if p!=root and root not in p.parents: raise ValueError(f'path escapes project root: {path}')
    return p
def relpath(path):
    root=project_root().resolve(); p=Path(path).resolve()
    if p==root: return '.'
    if root not in p.parents: raise ValueError('outside project root')
    return p.relative_to(root).as_posix()
def ensure_storage():
    jobs_dir().mkdir(parents=True,exist_ok=True)
    if not isinstance(read_json(queue_file(),[]),list): write_json(queue_file(),[])
    if not isinstance(read_json(current_file(),{}),dict): write_json(current_file(),{})
    if not isinstance(read_json(background_file(),[]),list): write_json(background_file(),[])
def safe_job_id(j):
    if not isinstance(j,str) or not j.strip(): raise ValueError('empty job id')
    j=j.strip(); allowed=set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.')
    if any(c not in allowed for c in j): raise ValueError('invalid job id')
    return j
def job_dir(j):
    j=safe_job_id(j); root=jobs_dir().resolve(); p=(root/j).resolve()
    if p!=root and root not in p.parents: raise ValueError('job path escape')
    return p
def load_queue():
    q=read_json(queue_file(),[])
    if not isinstance(q,list): q=[]
    seen=set(); out=[]
    for x in q:
        try: x=safe_job_id(x)
        except Exception: continue
        if x not in seen: out.append(x); seen.add(x)
    if out!=q: write_json(queue_file(),out)
    return out
def save_queue(q): write_json(queue_file(),q)
def load_current():
    c=read_json(current_file(),{})
    return c if isinstance(c,dict) else {}
def save_current(c): write_json(current_file(),c or {})
def load_background():
    bg=read_json(background_file(),[])
    if not isinstance(bg,list): return []
    out=[]; seen=set()
    for e in bg:
        n=_normalize_running_entry(e)
        if not n: continue
        jid=n['job_id']
        if jid in seen: continue
        seen.add(jid); out.append(n)
    return out
def save_background(entries):
    out=[]
    if isinstance(entries,list):
        seen=set()
        for e in entries:
            n=_normalize_running_entry(e)
            if not n or n['job_id'] in seen: continue
            seen.add(n['job_id']); out.append(n)
    write_json(background_file(),out)
    return out
def _normalize_running_entry(c):
    if not isinstance(c,dict): return None
    jid=c.get('job_id')
    if not jid: return None
    try: jid=safe_job_id(jid)
    except Exception: return None
    out=dict(c); out['job_id']=jid
    return out
def running_entries():
    out=[]; seen=set()
    cur=_normalize_running_entry(load_current())
    if cur:
        out.append(cur); seen.add(cur['job_id'])
    for e in load_background():
        if e['job_id'] in seen: continue
        out.append(e); seen.add(e['job_id'])
    return out
def running_job_ids():
    return [e['job_id'] for e in running_entries()]
def running_count():
    return len(running_job_ids())
def _reap_job_entry(c):
    """Return entry if still running; else mark finished from result.json and return None."""
    c=_normalize_running_entry(c)
    if not c: return None
    jid,pid=c['job_id'],c.get('pid')
    st=read_json(job_dir(jid)/'status.json',{}) or {}
    if st.get('status') in TERMINAL: return None
    if pid and alive(pid): return c
    res=read_json(job_dir(jid)/'result.json',None)
    if isinstance(res,dict):
        if str(res.get('status') or '').lower()=='cancelled':
            update_status(jid,status='cancelled',success=False,ended_at=st.get('ended_at') or now(),reason=res.get('reason','cancelled'))
        else:
            ok=bool(res.get('success')); update_status(jid,status='completed' if ok else 'failed',success=ok,ended_at=st.get('ended_at') or now(),reason=res.get('reason','worker finished'))
    else:
        update_status(jid,status='failed',success=False,ended_at=now(),reason='worker process ended without result.json')
    return None
def refresh_background():
    with _jobs_lock:
        ensure_storage()
        kept=[]
        for e in load_background():
            live=_reap_job_entry(e)
            if live: kept.append(live)
        return save_background(kept)
def refresh_running():
    with _jobs_lock:
        cur=refresh_current()
        bg=refresh_background()
        return {'current':cur,'background':bg,'running_count':running_count()}
def scheduler_snapshot():
    return {
        'queue':load_queue(),
        'current':load_current() or {},
        'background':load_background(),
        'running_count':running_count(),
    }
def update_status(j,**kw):
    p=job_dir(j)/'status.json'; st=read_json(p,{})
    if not isinstance(st,dict): st={}
    st.update(kw); st['updated_at']=now(); write_json(p,st); return st
def alive(pid):
    try: pid=int(pid)
    except Exception: return False
    if pid<=0: return False
    try: os.kill(pid,0); return True
    except ProcessLookupError: return False
    except PermissionError: return True
    except Exception: return False
# tracked folders / registry contexts
def metadata_path_for(folder): return 'agent_memory/meta/'+(str(folder).strip().replace('\\','/').strip('/').replace('/','_') or 'root')
def tf_normalize(row):
    row=row or {}
    folder=row.get('folder_path') or row.get('folder') or row.get('path') or ''
    return {'folder_path':folder,'code_type':row.get('code_type') or row.get('type') or '', 'metadata_path':row.get('metadata_path') or row.get('meta_path') or metadata_path_for(folder)}
def tracked_folders():
    ensure_module_path()
    try:
        from modules.track_folders import TrackFolders
        return {'success':True,'folders':[tf_normalize(x) for x in TrackFolders().get_all()]}
    except Exception as e: return {'success':False,'error':str(e),'folders':[]}
def add_tracked(data):
    ensure_module_path(); folder=str(data.get('folder_path','')).strip(); ctype=str(data.get('code_type','py')).strip() or 'py'
    if not folder: raise ValueError('folder_path required')
    resolve_project_path(folder)
    from modules.track_folders import TrackFolders
    tf=TrackFolders(); tf.add_folder(folder,ctype,data.get('metadata_path') or metadata_path_for(folder)); tf.save(); return tracked_folders()
def remove_tracked(data):
    ensure_module_path(); folder=str(data.get('folder_path','')).strip()
    if not folder: raise ValueError('folder_path required')
    from modules.track_folders import TrackFolders
    tf=TrackFolders(); removed=tf.remove_folder(folder); tf.save(); out=tracked_folders(); out['removed']=bool(removed); return out
def registry_contexts():
    out=[]
    for row in tracked_folders().get('folders',[]):
        mp=row.get('metadata_path') or metadata_path_for(row.get('folder_path','')); p=resolve_project_path(mp); files=[]
        if p.exists():
            if p.is_file(): files=[relpath(p)]
            else:
                for x in p.rglob('*'):
                    if x.is_file() and x.stat().st_size<=2_000_000: files.append(relpath(x))
        out.append({**row,'exists':p.exists(),'metadata_files':sorted(files),'file_count':len(files)})
    return out
REGISTRY_FILE_MAX_CHARS = 60000

def _parse_metadata_file_content(text):
    """Parse metadata file text as JSON when possible; otherwise return raw text."""
    try:
        return json.loads(str(text))
    except Exception:
        return str(text)

# Compact mode keeps every module and every function name, but trims prose.
REGISTRY_DESC_MAX_CHARS = 160
REGISTRY_FUNCTION_MAX_COUNT = 40

# Source files worth exposing to the planner. Metadata for other suffixes
# (markdown, json, assets) costs tokens without helping module reuse.
REGISTRY_SOURCE_SUFFIXES = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".html",
    ".htm",
    ".css",
}

REGISTRY_SKIP_FILENAMES = {"__init__.py"}

REGISTRY_MODES = ("compact", "full")
DEFAULT_REGISTRY_MODE = "compact"

def normalize_registry_mode(mode):
    """Coerce a submitted registry mode to a supported value."""
    value = str(mode or "").strip().lower()
    return value if value in REGISTRY_MODES else DEFAULT_REGISTRY_MODE

def _clip_text(value, max_chars):
    """Clip a string, marking the cut so the planner knows it is partial."""
    text = str(value or "").strip()
    if max_chars is None or max_chars <= 0 or len(text) <= max_chars:
        return text
    return text[:max_chars].rstrip() + "…"

def _is_registry_source_path(source_path):
    """True when a metadata entry points at a source file worth injecting."""
    path = str(source_path or "").strip().replace("\\", "/")
    if not path:
        return False
    name = path.rsplit("/", 1)[-1]
    if name in REGISTRY_SKIP_FILENAMES:
        return False
    suffix = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    return suffix in REGISTRY_SOURCE_SUFFIXES

def _registry_entry_full(entry):
    """Full mode: keep inputs/outputs but bound every field, never truncate JSON."""
    functions = entry.get("functions")
    if not isinstance(functions, list):
        functions = []

    bounded = []
    for fn in functions[:REGISTRY_FUNCTION_MAX_COUNT]:
        if not isinstance(fn, dict):
            continue
        bounded.append({
            "name": fn.get("name"),
            "inputs": fn.get("inputs") or {},
            "outputs": fn.get("outputs") or "",
        })

    out = {
        "name": entry.get("name"),
        "type": entry.get("type"),
        "description": _clip_text(entry.get("description"), REGISTRY_DESC_MAX_CHARS),
        "functions": bounded,
    }
    if len(functions) > REGISTRY_FUNCTION_MAX_COUNT:
        out["functions_omitted"] = len(functions) - REGISTRY_FUNCTION_MAX_COUNT
    return out

def _registry_entry_compact(entry):
    """Compact mode: keep every function name (and its input names), drop prose."""
    functions = entry.get("functions")
    if not isinstance(functions, list):
        functions = []

    names = []
    for fn in functions[:REGISTRY_FUNCTION_MAX_COUNT]:
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        inputs = fn.get("inputs")
        if isinstance(inputs, dict) and inputs:
            names.append({name: list(inputs.keys())})
        else:
            names.append(name)

    out = {
        "name": entry.get("name"),
        "description": _clip_text(entry.get("description"), REGISTRY_DESC_MAX_CHARS),
        "functions": names,
    }
    if entry.get("type") and entry.get("type") != "function":
        out["type"] = entry.get("type")
    if len(functions) > REGISTRY_FUNCTION_MAX_COUNT:
        out["functions_omitted"] = len(functions) - REGISTRY_FUNCTION_MAX_COUNT
    return out

def _bounded_registry_entry(entry, mode=DEFAULT_REGISTRY_MODE):
    """Return a dict entry always, bounding fields instead of dropping the module.

    `path` is retained so callers can key by source path; the renderer strips it
    from the value because the dict key already carries it.
    """
    if normalize_registry_mode(mode) == "full":
        bounded = _registry_entry_full(entry)
    else:
        bounded = _registry_entry_compact(entry)
    if entry.get("path"):
        bounded["path"] = entry.get("path")
    return bounded

def _truncate_registry_content(content, max_chars=REGISTRY_FILE_MAX_CHARS, mode=DEFAULT_REGISTRY_MODE):
    """Bound one registry entry by field, preserving the dict shape.

    A raw string slice cannot be embedded in the JSON registry block: the
    consumer skips non-dict entries, so an oversized module used to vanish
    from the prompt entirely. Trimming fields keeps it discoverable.
    """
    if not isinstance(content, dict):
        return {"path": str(content)}

    entry = _bounded_registry_entry(content, mode)
    serialized = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) <= max_chars:
        return entry

    # Still oversized: shrink the description first, then the function list.
    entry["description"] = _clip_text(entry.get("description"), 40)
    functions = entry.get("functions")
    if isinstance(functions, list) and len(functions) > 5:
        dropped = len(functions) - 5
        entry["functions"] = functions[:5]
        entry["functions_omitted"] = int(entry.get("functions_omitted") or 0) + dropped
    return entry

def _source_path_from_metadata(meta_file_path, folder_path, metadata_root):
    """Best-effort source file path derived from metadata file location."""
    try:
        meta_rel = str(meta_file_path).replace("\\", "/")
        root_rel = str(metadata_root).replace("\\", "/").rstrip("/")
        if root_rel and meta_rel.startswith(root_rel + "/"):
            rel = meta_rel[len(root_rel) + 1 :]
        else:
            rel = meta_rel
        if rel.endswith(".txt"):
            rel = rel[:-4]
        folder = str(folder_path or "").strip().rstrip("/")
        if folder and folder != ".":
            return f"{folder}/{rel}" if rel else folder
        return rel or meta_file_path
    except Exception:
        return meta_file_path

def _load_registry_file_entry(meta_file_path, folder_path, metadata_root, mode=DEFAULT_REGISTRY_MODE):
    """Load one metadata file as name/description/functions only, bounded by field."""
    source_path = _source_path_from_metadata(
        meta_file_path,
        folder_path,
        metadata_root,
    )

    try:
        ensure_module_path()
        from modules.meta_writer import sanitize_module_metadata

        p = resolve_project_path(meta_file_path)
        txt = p.read_text(encoding="utf-8", errors="replace")
        content = _parse_metadata_file_content(txt)
        if isinstance(content, dict) and content.get("path"):
            source_path = content["path"]

        # Only metadata files carrying a name describe a real module.
        if not isinstance(content, dict) or not str(content.get("name") or "").strip():
            return None

        entry = sanitize_module_metadata(content, path=source_path)
        if not entry.get("name"):
            return None
        if not entry.get("path"):
            entry["path"] = source_path

        # Drop metadata for files the planner cannot import (assets, md, __init__).
        if not _is_registry_source_path(entry.get("path")):
            return None

        return _truncate_registry_content(entry, mode=mode)

    except Exception as e:
        return {"path": source_path, "error": str(e)}

def _group_registry_files_by_dir(files, folder_path=""):
    """Hoist each directory once so entries only carry the bare file name.

    Repeating the directory on every entry costs tokens with no information:
    the planner can rebuild a path as "<dir>/<file>". Directory keys stay
    project-root-relative so they remain unambiguous next to the folder_path.
    """
    fallback_dir = str(folder_path or "").replace("\\", "/").strip("/") or "."
    dirs = {}
    for path, entry in (files or {}).items():
        normalized = str(path or "").replace("\\", "/").strip("/")
        dir_part, _, name = normalized.rpartition("/")
        if not name:
            continue
        dirs.setdefault(dir_part or fallback_dir, {})[name] = entry
    return dirs

def folder_registry_dict(folder_path, mode=DEFAULT_REGISTRY_MODE, contexts=None):
    """
    Build one tracked-folder registry context as a nested dictionary.

    This is one-turn context, not persistent selected state. Pass a prebuilt
    `contexts` map to avoid rescanning the metadata tree per selected group.
    """
    if contexts is None:
        contexts = registry_contexts()

    ctx = next(
        (x for x in contexts if x.get("folder_path") == folder_path),
        None,
    )

    if not ctx:
        return {
            "folder_path": folder_path,
            "error": "tracked folder not found",
        }

    folder_path = ctx.get("folder_path", "")
    metadata_path = ctx.get("metadata_path", "")
    metadata_files = ctx.get("metadata_files", [])

    files = {}
    for meta_file_path in metadata_files:
        file_entry = _load_registry_file_entry(
            meta_file_path,
            folder_path,
            metadata_path,
            mode=mode,
        )
        if not isinstance(file_entry, dict):
            continue
        key = file_entry.get("path") or meta_file_path
        # Path is the dict key, so drop the duplicated field from the entry.
        files[key] = {k: v for k, v in file_entry.items() if k != "path"}

    block = {
        "folder_path": folder_path,
        "code_type": ctx.get("code_type", ""),
        # Directory is listed once; entries are bare file names under it.
        "files": _group_registry_files_by_dir(files, folder_path),
    }

    if not files:
        block["note"] = (
            f"No registry metadata found for {folder_path}. "
            f"Run Refresh Registries after adding tracked folders."
        )

    return block

def build_registry_context(groups, mode=DEFAULT_REGISTRY_MODE):
    """Build nested registry context for selected tracked folders."""
    contexts = registry_contexts()
    registries = {}
    for group in groups or []:
        block = folder_registry_dict(group, mode=mode, contexts=contexts)
        key = block.get("folder_path") or str(group)
        registries[key] = block
    return {"registries": registries}

def render_module_registry(groups, mode=DEFAULT_REGISTRY_MODE):
    """Render selected tracked folders as one compact module registry JSON block."""
    payload = build_registry_context(groups, mode=mode)
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"<module_registry>\n{compact}\n</module_registry>"


def render_registry_context(groups, mode=DEFAULT_REGISTRY_MODE):
    """Backward-compatible alias for render_module_registry."""
    return render_module_registry(groups, mode=mode)
# file tree / injection
def file_tree_scan_root():
    """GUI file picker scans the project folder that contains agent/."""
    return project_root().resolve()

def file_tree(path='.', include_agent=False, include_agent_memory=False):
    """List one directory for the lazy GUI file picker."""
    root = file_tree_scan_root()
    dirp = resolve_project_path(path or '.')
    if not dirp.is_dir():
        raise ValueError(f'not a directory: {path}')
    dir_rel = relpath(dirp)
    if dir_rel == 'agent' or dir_rel.startswith('agent/'):
        if not include_agent:
            raise ValueError('agent/ is not enabled')
    if dir_rel == 'agent_memory' or dir_rel.startswith('agent_memory/'):
        if not include_agent_memory:
            raise ValueError('agent_memory is not enabled')
        if dir_rel == 'agent_memory/jobs' or dir_rel.startswith('agent_memory/jobs/'):
            raise ValueError('agent_memory/jobs is excluded')

    children = []
    try:
        entries = sorted(os.scandir(dirp), key=lambda e: (not e.is_dir(), e.name.lower()))
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_dir():
            if entry.name in EXCLUDE_DIRS:
                continue
            if dirp == root and entry.name == 'agent' and not include_agent:
                continue
            if entry.name == 'agent_memory' and not include_agent_memory:
                continue
            p = Path(entry.path)
            try:
                r = relpath(p)
            except Exception:
                continue
            if r == 'agent_memory/jobs' or r.startswith('agent_memory/jobs/'):
                continue
            children.append({
                'type': 'dir',
                'name': entry.name,
                'path': r,
                'children': [],
                'loaded': False,
            })
            continue
        if not entry.is_file() or Path(entry.name).suffix.lower() in EXCLUDE_SUFFIXES:
            continue
        p = Path(entry.path)
        try:
            r = relpath(p)
        except Exception:
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            size = 0
        children.append({'type': 'file', 'name': entry.name, 'path': r, 'size': size})

    return {
        'type': 'dir',
        'name': dirp.name if dirp != root else '.',
        'path': dir_rel,
        'children': children,
        'loaded': True,
        'meta': {
        'root': str(root),
        'project_root': str(root),
        'shown': sum(1 for child in children if child['type'] == 'file'),
        'listed': len(children),
        'include_agent': bool(include_agent),
        'include_agent_memory': bool(include_agent_memory),
        },
    }
def read_context_file(path, index):
    """
    Render one file as prompt context.

    Format:
    <file_1 path="...">
    <content>
    ...
    </content>
    <code_table>
    ...
    </code_table>
    </file_1>

    The code_table block is best-effort. If generation fails, it is omitted.
    """

    tag = f"file_{index}"

    try:
        p = resolve_project_path(path)

        if not p.exists() or not p.is_file():
            return (
                f'<{tag} path="{path}">\n'
                f'<content_error>\n'
                f'file not found\n'
                f'</content_error>\n'
                f'</{tag}>'
            )

        txt = p.read_text(encoding="utf-8", errors="replace")

        parts = [
            f'<{tag} path="{path}">',
            '<content>',
            txt,
            '</content>',
        ]

        try:
            code_table = maybe_generate_code_table(path)
            if code_table and str(code_table).strip():
                parts.extend([
                    '<code_table>',
                    str(code_table),
                    '</code_table>',
                ])
        except Exception:
            pass

        parts.append(f'</{tag}>')

        return "\n".join(parts)

    except Exception as e:
        return (
            f'<{tag} path="{path}">\n'
            f'<content_error>\n'
            f'{e}\n'
            f'</content_error>\n'
            f'</{tag}>'
        )
def maybe_generate_code_table(path):
    """
    Best-effort code table generation.

    Return empty string if:
    - file is not code-like,
    - generate_table is unavailable,
    - generation fails.
    """

    suffix = str(path).lower().rsplit(".", 1)[-1] if "." in str(path) else ""

    code_like_suffixes = {
        "py",
        "ts",
        "tsx",
        "js",
        "jsx",
        "html",
        "htm",
        "css",
    }

    if suffix not in code_like_suffixes:
        return ""

    try:
        ensure_module_path()
        from modules.generate_table import generate_table

        table = generate_table([path])

        if not isinstance(table, str):
            return str(table)

        return table

    except Exception:
        return ""
def final_task(prompt, files, groups, registry_mode=DEFAULT_REGISTRY_MODE):
    prompt = str(prompt).strip()
    files = files or []
    groups = groups or []

    parts = []

    parts.append("<user_request>")
    parts.append(prompt)
    parts.append("</user_request>")

    if groups:
        parts.append(render_module_registry(groups, mode=registry_mode))

    if files:
        parts.append("<file_context>")
        for i, path in enumerate(files, start=1):
            parts.append(read_context_file(path, index=i))
        parts.append("</file_context>")

    return "\n\n".join(parts)
def terminate_process_group(pid, grace_seconds=2.0):
    """
    Terminate worker process group.

    Worker is launched with start_new_session=True, so pid is also process group id.
    """
    try:
        pid = int(pid)
    except Exception:
        return False, "invalid pid"

    if pid <= 0:
        return False, "invalid pid"

    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True, "process already exited"
    except Exception as e:
        return False, f"SIGTERM failed: {e}"

    deadline = time.time() + grace_seconds
    while time.time() < deadline:
        if not alive(pid):
            return True, "terminated"
        time.sleep(0.1)

    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True, "terminated after SIGTERM"
    except Exception as e:
        return False, f"SIGKILL failed: {e}"

    return True, "killed"
def stop_current_job():
    with _jobs_lock:
        return _stop_current_job_unlocked()
def _cancel_worker_unlocked(jid, pid, reason_prefix="cancelled by user"):
    ok, msg = terminate_process_group(pid)
    try:
        jid = safe_job_id(jid)
    except Exception as e:
        return {
            "success": False,
            "stopped": False,
            "job_id": jid,
            "pid": pid,
            "reason": f"invalid job id: {e}",
        }
    update_status(
        jid,
        status="cancelled",
        success=False,
        ended_at=now(),
        reason=f"{reason_prefix}: {msg}",
    )
    return {
        "success": bool(ok),
        "stopped": True,
        "job_id": jid,
        "pid": pid,
        "reason": msg,
    }
def _stop_current_job_unlocked():
    ensure_storage()

    cur = load_current()
    jid = cur.get("job_id")
    pid = cur.get("pid")

    if not jid:
        return {
            "success": True,
            "stopped": False,
            "reason": "no current job",
        }

    try:
        jid = safe_job_id(jid)
    except Exception as e:
        save_current({})
        return {
            "success": False,
            "stopped": False,
            "reason": f"invalid current job id: {e}",
        }

    result = _cancel_worker_unlocked(jid, pid)
    save_current({})
    bg = [e for e in load_background() if e.get("job_id") != jid]
    save_background(bg)
    return result
def _remove_background_job_unlocked(jid):
    jid = safe_job_id(jid)
    remaining = [e for e in load_background() if e.get("job_id") != jid]
    save_background(remaining)
    return remaining
def stop_job(data):
    with _jobs_lock:
        ensure_storage()
        refresh_running()
        jid = str((data or {}).get("job_id", "")).strip()
        if not jid:
            raise ValueError("job_id required")
        jid = safe_job_id(jid)
        cur = _normalize_running_entry(load_current())
        if cur and cur.get("job_id") == jid:
            return _stop_current_job_unlocked()
        for e in load_background():
            if e.get("job_id") == jid:
                result = _cancel_worker_unlocked(jid, e.get("pid"))
                _remove_background_job_unlocked(jid)
                return result
        return {
            "success": False,
            "stopped": False,
            "job_id": jid,
            "reason": "job is not running",
        }
def background_current_job():
    with _jobs_lock:
        ensure_storage()
        refresh_running()
        cur = _normalize_running_entry(load_current())
        if not cur:
            return {
                "success": True,
                "backgrounded": False,
                "reason": "no current job",
                **scheduler_snapshot(),
            }
        bg = load_background()
        if cur["job_id"] not in {e.get("job_id") for e in bg}:
            entry = dict(cur)
            entry["backgrounded_at"] = now()
            bg.append(entry)
            save_background(bg)
        save_current({})
        started = start_next()
        snap = scheduler_snapshot()
        return {
            "success": True,
            "backgrounded": True,
            "old_job_id": cur["job_id"],
            "started": started,
            **snap,
        }
def stop_all_jobs():
    with _jobs_lock:
        ensure_storage()

        stop_result = _stop_current_job_unlocked()
        bg = load_background()
        stopped_background = []
        save_background([])
        for e in bg:
            stopped_background.append(
                _cancel_worker_unlocked(
                    e.get("job_id"),
                    e.get("pid"),
                    reason_prefix="cancelled by user",
                )
            )
        queued = load_queue()
        save_queue([])

        for jid in queued:
            try:
                update_status(
                    safe_job_id(jid),
                    status="cancelled",
                    success=False,
                    ended_at=now(),
                    reason="removed from queue by user",
                )
            except Exception:
                pass

        return {
            "success": True,
            "stopped_current": stop_result,
            "stopped_background": stopped_background,
            "cleared_queue": queued,
            "queue_count": len(queued),
        }
def cancel_queued_jobs(data):
    with _jobs_lock:
        ensure_storage()
        refresh_running()

        job_ids = data.get("job_ids") if isinstance(data, dict) else None
        if not isinstance(job_ids, list) or not job_ids:
            raise ValueError("job_ids required")

        running = set(running_job_ids())
        q = load_queue()
        cancelled = []
        skipped = []
        requested = []
        seen = set()

        for raw in job_ids:
            try:
                jid = safe_job_id(str(raw).strip())
            except Exception as e:
                skipped.append({"job_id": raw, "reason": f"invalid job id: {e}"})
                continue
            if jid in seen:
                continue
            seen.add(jid)
            requested.append(jid)

        queued_set = set(q)
        cancel_set = set()
        for jid in requested:
            if jid in running:
                skipped.append({"job_id": jid, "reason": "currently running"})
                continue
            if jid not in queued_set:
                skipped.append({"job_id": jid, "reason": "not in queue"})
                continue
            cancel_set.add(jid)
            cancelled.append(jid)
            update_status(
                jid,
                status="cancelled",
                success=False,
                ended_at=now(),
                reason="removed from queue by user",
            )

        remaining = [x for x in q if x not in cancel_set]
        save_queue(remaining)
        return {
            "success": True,
            "cancelled": cancelled,
            "skipped": skipped,
            "queue": remaining,
            "queue_count": len(remaining),
        }
def _spawn_job_unlocked(jid):
    jid = safe_job_id(jid)
    d = job_dir(jid)
    w = worker_script()
    if not w.exists():
        update_status(jid, status="failed", success=False, ended_at=now(), reason=f"worker not found: {w}")
        return None, "worker not found"
    cmd = [sys.executable, "-u", str(w), "--job-dir", str(d.resolve())]
    p = subprocess.Popen(cmd, cwd=str(project_root()), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    entry = {"job_id": jid, "pid": p.pid, "started_at": now(), "cmd": cmd}
    update_status(jid, status="running", success=None, pid=p.pid, started_at=entry["started_at"], reason="worker started")
    return entry, None
def start_queued_jobs_parallel(data):
    with _jobs_lock:
        ensure_storage()
        refresh_running()

        job_ids = data.get("job_ids") if isinstance(data, dict) else None
        if not isinstance(job_ids, list) or not job_ids:
            raise ValueError("job_ids required")

        running = set(running_job_ids())
        q = load_queue()
        queued_set = set(q)
        started = []
        skipped = []
        requested = []
        seen = set()

        for raw in job_ids:
            try:
                jid = safe_job_id(str(raw).strip())
            except Exception as e:
                skipped.append({"job_id": raw, "reason": f"invalid job id: {e}"})
                continue
            if jid in seen:
                continue
            seen.add(jid)
            requested.append(jid)

        eligible = []
        for jid in requested:
            if jid in running:
                skipped.append({"job_id": jid, "reason": "currently running"})
                continue
            if jid not in queued_set:
                skipped.append({"job_id": jid, "reason": "not in queue"})
                continue
            st = read_json(job_dir(jid) / "status.json", {}) or {}
            if st.get("status") in TERMINAL:
                skipped.append({"job_id": jid, "reason": "not queued"})
                continue
            eligible.append(jid)

        bg = load_background()
        cur = _normalize_running_entry(load_current())
        started_set = set()
        for jid in eligible:
            if running_count() >= MAX_PARALLEL_JOBS:
                skipped.append({"job_id": jid, "reason": "parallel job limit"})
                continue
            entry, err = _spawn_job_unlocked(jid)
            if err:
                skipped.append({"job_id": jid, "reason": err})
                started_set.add(jid)
                continue
            if cur:
                entry["backgrounded_at"] = now()
                bg.append(entry)
                save_background(bg)
                slot = "background"
            else:
                save_current(entry)
                cur = entry
                slot = "current"
            started.append({"job_id": jid, "pid": entry.get("pid"), "slot": slot})
            started_set.add(jid)

        remaining = [x for x in q if x not in started_set]
        save_queue(remaining)
        return {
            "success": True,
            "started": started,
            "started_count": len(started),
            "skipped": skipped,
            **scheduler_snapshot(),
        }
def clear_completed_jobs():
    with _jobs_lock:
        ensure_storage()
        refresh_running()

        running = set(running_job_ids())
        queued = set(load_queue())
        removed = []
        skipped = []

        for ch in list(jobs_dir().iterdir()):
            if not ch.is_dir():
                continue
            try:
                jid = safe_job_id(ch.name)
            except Exception:
                continue
            if jid in running or jid in queued:
                skipped.append({"job_id": jid, "reason": "active or queued"})
                continue
            st = read_json(ch / "status.json", {}) or {}
            if st.get("status") not in TERMINAL:
                skipped.append({"job_id": jid, "reason": "not terminal"})
                continue
            shutil.rmtree(ch, ignore_errors=True)
            removed.append(jid)

        return {
            "success": True,
            "removed": removed,
            "removed_count": len(removed),
            "skipped": skipped,
        }
def shutdown_server():
    jobs_result = stop_all_jobs()
    srv = _http_server
    if srv is None:
        return {"success": False, "reason": "server not initialized", "jobs": jobs_result}

    def _do_shutdown():
        time.sleep(0.3)
        try:
            srv.shutdown()
        except Exception:
            pass

    threading.Thread(target=_do_shutdown, daemon=True).start()
    return {"success": True, "message": "Server shutting down", "jobs": jobs_result}
def restart_config_from_job(job_dir, config):
    ensure_module_path()
    from modules.job_restart import build_restart_config

    return build_restart_config(
        config,
        job_dir,
        final_task_builder=final_task,
    )
def restart_job(data):
    with _jobs_lock:
        ensure_storage()

        jid = str(data.get("job_id", "")).strip()
        if not jid:
            raise ValueError("job_id required")

        jid = safe_job_id(jid)
        d = job_dir(jid)

        if not d.exists():
            raise FileNotFoundError("job not found")

        config = read_json(d / "config.json", None)
        if not isinstance(config, dict):
            raise RuntimeError("job has no valid config.json")

        # If restarting a live job, stop that worker first (foreground or background).
        refresh_running()
        stop_job({"job_id": jid})

        config = restart_config_from_job(d, config)
        new_jid = create_job(config)
        started = start_next()

        return {
            "success": True,
            "old_job_id": jid,
            "new_job_id": new_jid,
            "started": started,
            "reused_rewritten_task": bool(config.get("skip_task_rewrite")),
        }
def restart_current_job():
    with _jobs_lock:
        ensure_storage()

        cur = load_current()
        jid = cur.get("job_id")

        if not jid:
            return {
                "success": False,
                "reason": "no current job to restart",
            }

        jid = safe_job_id(jid)
        d = job_dir(jid)

        config = read_json(d / "config.json", None)
        if not isinstance(config, dict):
            raise RuntimeError("current job has no valid config.json")

        stop_result = _stop_current_job_unlocked()

        config = restart_config_from_job(d, config)
        new_jid = create_job(config)
        started = start_next()

        return {
            "success": True,
            "stopped": stop_result,
            "old_job_id": jid,
            "new_job_id": new_jid,
            "started": started,
            "reused_rewritten_task": bool(config.get("skip_task_rewrite")),
        }
def normalize_submission(data):
    if not isinstance(data,dict): data={}
    job_mode=str(data.get('job_mode') or 'execution').strip() or 'execution'
    prompt=data.get('prompt') or data.get('task') or ''
    inspection_notes=str(data.get('inspection_notes') or data.get('user_notes') or '').strip()
    if job_mode != 'memory_inspection' and not str(prompt).strip():
        raise ValueError('prompt required')
    files=data.get('selected_files') if isinstance(data.get('selected_files'),list) else []
    groups=data.get('selected_registry_groups') if isinstance(data.get('selected_registry_groups'),list) else []
    registry_mode=normalize_registry_mode(data.get('registry_mode'))
    ensure_module_path()
    from modules.model_config import (
        get_role_config,
        normalize_llm_source,
        normalize_role_overrides,
        SUBAGENT_ROLES,
        _normalize_role_entry,
    )
    from modules.cfg import CFG
    planner=get_role_config('main_planner')
    # Single source of truth: model_config.LLM_SOURCES via normalize_llm_source.
    # An unknown/empty submitted source falls back to the planner's source.
    llm_source=(normalize_llm_source(data.get('llm_source') or data.get('source') or planner.get('source'))
                or normalize_llm_source(planner.get('source'))
                or 'opencode')
    model=str(data.get('model') or planner.get('model') or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    effort=str(data.get('effort') or planner.get('effort') or DEFAULT_EFFORT).strip() or DEFAULT_EFFORT
    cursor_params=data.get('cursor_params') if isinstance(data.get('cursor_params'), list) else planner.get('cursor_params')
    try: max_tokens=int(data.get('max_tokens') if data.get('max_tokens') is not None else planner.get('max_tokens') or DEFAULT_MAX_TOKENS)
    except Exception: max_tokens=int(planner.get('max_tokens') or DEFAULT_MAX_TOKENS)
    shell_feedback_context = data.get('shell_feedback_context')
    if shell_feedback_context is None:
        shell_feedback_context = True
    else:
        shell_feedback_context = bool(shell_feedback_context)
    out={'task':final_task(str(prompt).strip(),files,groups,registry_mode=registry_mode),'original_prompt':str(prompt).strip(),'selected_files':files,'selected_registry_groups':groups,'registry_mode':registry_mode,'llm_source':llm_source,'model':model,'effort':effort,'max_tokens':max_tokens,'shell_instruction_prompt':data.get('shell_instruction_prompt') or DEFAULT_SHELL,'shell_feedback_context':shell_feedback_context,'max_iterations':data.get('max_iterations') if data.get('max_iterations') is not None else int(getattr(CFG,'MAX_ITERATIONS',20) or 20),'max_feedback_loops':data.get('max_feedback_loops') if data.get('max_feedback_loops') is not None else int(getattr(CFG,'MAX_FEEDBACK_LOOPS',20) or 20),'max_retries':data.get('max_retries') if data.get('max_retries') is not None else int(getattr(CFG,'MAX_RETRIES',2) or 2)}
    if isinstance(cursor_params, list) and cursor_params:
        out['cursor_params']=cursor_params
    raw_overrides=data.get('role_overrides') if isinstance(data.get('role_overrides'), dict) else {}
    if not raw_overrides and isinstance(data.get('subagent_roles'), dict):
        raw_overrides=data.get('subagent_roles')
    merged_overrides={}
    for role in SUBAGENT_ROLES:
        base=get_role_config(role)
        submitted=raw_overrides.get(role) if isinstance(raw_overrides.get(role), dict) else {}
        short=role.replace('subagent_','',1)
        if not submitted and isinstance(raw_overrides.get(short), dict):
            submitted=raw_overrides.get(short)
        merged={
            'source': submitted.get('source') or submitted.get('llm_source') or base.get('source'),
            'model': submitted.get('model') or base.get('model'),
            'effort': submitted.get('effort') or base.get('effort'),
            'max_tokens': submitted.get('max_tokens') if submitted.get('max_tokens') is not None else base.get('max_tokens'),
            'timeout_seconds': submitted.get('timeout_seconds') if submitted.get('timeout_seconds') is not None else base.get('timeout_seconds'),
        }
        params=submitted.get('cursor_params') if isinstance(submitted.get('cursor_params'), list) else base.get('cursor_params')
        if isinstance(params, list) and params:
            merged['cursor_params']=params
        merged_overrides[role]=_normalize_role_entry(merged, role)
    if merged_overrides:
        if job_mode == 'memory_inspection':
            merged_overrides = {
                k: v
                for k, v in merged_overrides.items()
                if k in ('subagent_review', 'review')
            }
        if merged_overrides:
            out['role_overrides'] = normalize_role_overrides(merged_overrides)
    raw_shell = data.get('shell_execution') if isinstance(data.get('shell_execution'), dict) else {}
    if not raw_shell:
        mode_hint = str(data.get('shell_mode') or data.get('shell_target') or '').strip().lower()
        container_hint = str(data.get('docker_container') or data.get('container') or '').strip()
        workdir_hint = str(data.get('docker_workdir') or data.get('workdir') or '').strip()
        if mode_hint or container_hint:
            raw_shell = {'mode': mode_hint or 'host', 'container': container_hint, 'workdir': workdir_hint}
    ensure_module_path()
    from modules.docker_exec import normalize_shell_execution
    out['shell_execution'] = normalize_shell_execution(raw_shell if raw_shell else {'mode': 'host'})
    out['job_mode'] = job_mode
    if job_mode == 'memory_inspection':
        from modules.memory_inspection_mode import default_inspection_task
        combined_notes = inspection_notes or str(prompt).strip()
        out['inspection_notes'] = combined_notes
        out['skip_task_rewrite'] = True
        out['task'] = default_inspection_task(combined_notes)
        out['original_prompt'] = combined_notes or '[memory inspection]'
    raw_continuity = data.get('job_continuity')
    if raw_continuity:
        from modules.job_continuity import validate_job_continuity_for_submit

        normalized_cont, cont_err = validate_job_continuity_for_submit(
            raw_continuity if isinstance(raw_continuity, dict) else {},
            job_dir_resolver=job_dir,
            terminal_statuses=TERMINAL,
        )
        if cont_err:
            raise ValueError(cont_err)
        out['job_continuity'] = normalized_cont
    return out
# jobs
def create_job(config):
    with _jobs_lock:
        ensure_storage(); jid='job_'+datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:8]; d=job_dir(jid); d.mkdir(parents=True,exist_ok=False); t=now()
        shell_exec=config.get('shell_execution') if isinstance(config.get('shell_execution'),dict) else {}
        task_preview=str(config.get('original_prompt',config.get('task','')) or '')
        if str(config.get('job_mode') or '') == 'memory_inspection':
            task_preview = '[memory inspection] ' + task_preview
        st={'job_id':jid,'status':'queued','success':None,'created_at':t,'updated_at':t,'started_at':None,'ended_at':None,'pid':None,'reason':'queued','llm_source':config.get('llm_source'),'model':config.get('model'),'effort':config.get('effort'),'max_tokens':config.get('max_tokens'),'task_preview':task_preview[:300],'shell_mode':shell_exec.get('mode') or 'host','docker_container':shell_exec.get('container') or None,'job_mode':config.get('job_mode')}
        write_json(d/'config.json',config); write_json(d/'status.json',st); write_text(d/'stdout.log',''); write_text(d/'stderr.log',''); write_text(d/'task.txt',config.get('task',''))
        q=load_queue(); q.append(jid); save_queue(q); return jid
def refresh_current():
    with _jobs_lock:
        c=_normalize_running_entry(load_current())
        live=_reap_job_entry(c) if c else None
        if live:
            save_current(live)
            return live
        save_current({})
        return None
def start_next():
    with _jobs_lock:
        ensure_storage(); cur=refresh_current(); refresh_background()
        if cur and cur.get('job_id'): return {'started':False,'reason':'job already running','current':cur,**scheduler_snapshot()}
        if running_count()>=MAX_PARALLEL_JOBS:
            return {'started':False,'reason':'parallel job limit','max_parallel_jobs':MAX_PARALLEL_JOBS,**scheduler_snapshot()}
        q=load_queue()
        while q:
            jid=q.pop(0)
            st=read_json(job_dir(jid)/'status.json',{}) or {}
            if st.get('status') in TERMINAL:
                continue
            if jid in set(running_job_ids()):
                continue
            save_queue(q)
            entry,err=_spawn_job_unlocked(jid)
            if err:
                return {'started':False,'reason':err,**scheduler_snapshot()}
            save_current(entry)
            return {'started':True,'current':entry,'reason':'worker started',**scheduler_snapshot()}
        save_queue(q)
        return {'started':False,'reason':'queue empty','current':None,**scheduler_snapshot()}
def list_jobs():
    ensure_storage(); out=[]
    for ch in jobs_dir().iterdir():
        if ch.is_dir():
            st=read_json(ch/'status.json',None)
            if isinstance(st,dict): st.setdefault('job_id',ch.name); out.append(st)
    out.sort(key=lambda x:x.get('updated_at') or x.get('created_at') or '',reverse=True); return out
def job_payload(jid):
    d=job_dir(jid)
    if not d.exists(): raise FileNotFoundError('job not found')
    return {'status':read_json(d/'status.json',{}),'config':read_json(d/'config.json',{}),'result':read_json(d/'result.json',None),'effective_config':read_json(d/'effective_config.json',None)}
def job_logs(jid, stdout_offset=None, stderr_offset=None):
    d=job_dir(jid)
    if not d.exists(): raise FileNotFoundError('job not found')
    return {'job_id':safe_job_id(jid),
            'stdout':log_slice(d/'stdout.log',stdout_offset,50000),
            'stderr':log_slice(d/'stderr.log',stderr_offset,20000)}
def job_progress(jid):
    d=job_dir(jid)
    if not d.exists(): raise FileNotFoundError('job not found')
    ensure_module_path()
    from job_progress import parse_steps_jsonl, build_snapshot
    steps_path=d/'steps.jsonl'
    text=''
    if steps_path.exists():
        text=steps_path.read_text(encoding='utf-8',errors='replace')
    events=parse_steps_jsonl(text, max_lines=2000)
    snap=build_snapshot(events)
    batches=snap.get('batches') or {}
    settled={'done','failed','request_feedback','completed'}
    active_batch_id=None
    active_ts=''
    for batch_id, batch in batches.items():
        status=str((batch or {}).get('status') or '')
        ts=str((batch or {}).get('ts') or '')
        if status in settled:
            continue
        if active_batch_id is None or ts>=active_ts:
            active_batch_id=batch_id
            active_ts=ts
    if active_batch_id is None and batches:
        last_ts=''
        for batch_id, batch in batches.items():
            ts=str((batch or {}).get('ts') or '')
            if not last_ts or ts>=last_ts:
                active_batch_id=batch_id
                last_ts=ts
    return {
        'job_id':safe_job_id(jid),
        'snapshot':snap.get('snapshot') or [],
        'batches':batches,
        'active_batch_id':active_batch_id,
        'updated_at':now(),
    }
def tick():
    with _jobs_lock:
        refresh_running(); s=start_next(); return {**scheduler_snapshot(),'started':s}
# subagent API (for calling gen2 from another agent)
def subagent_status():
    with _jobs_lock:
        ensure_storage()
        refresh_running()
        cur = load_current()
        q = load_queue()
        current_job = None
        if cur and cur.get('job_id'):
            try:
                current_job = read_json(job_dir(cur['job_id']) / 'status.json', {})
            except Exception:
                current_job = cur
        background_jobs = []
        for e in load_background():
            try:
                background_jobs.append(read_json(job_dir(e['job_id']) / 'status.json', {}) or e)
            except Exception:
                background_jobs.append(e)
        return {
            'success': True,
            'service': 'gen2_web_gui',
            'project_root': str(project_root()),
            'queue_length': len(q),
            'queue': q,
            'current': cur,
            'current_job': current_job,
            'background': load_background(),
            'background_jobs': background_jobs,
            'running_count': running_count(),
            'worker': str(worker_script()),
        }
def _job_is_terminal(jid):
    st = read_json(job_dir(jid) / 'status.json', {}) or {}
    return st.get('status') in TERMINAL
def _wait_for_job(jid, timeout_seconds=3600, poll_interval_seconds=2):
    jid = safe_job_id(jid)
    deadline = time.time() + max(1, float(timeout_seconds))
    poll = max(0.2, float(poll_interval_seconds))
    last_status = None
    while time.time() < deadline:
        tick()
        st = read_json(job_dir(jid) / 'status.json', {}) or {}
        last_status = st.get('status')
        if last_status in TERMINAL:
            payload = job_payload(jid)
            status = payload.get('status') or {}
            result = payload.get('result')
            terminal_success = bool(status.get('success')) if status.get('success') is not None else bool(result and result.get('success'))
            return {
                'success': terminal_success,
                'timed_out': False,
                'job_id': jid,
                'status': last_status,
                'reason': status.get('reason') or (result.get('reason') if isinstance(result, dict) else ''),
                'job': payload,
            }
        time.sleep(poll)
    st = read_json(job_dir(jid) / 'status.json', {}) or {}
    return {
        'success': False,
        'timed_out': True,
        'job_id': jid,
        'status': st.get('status') or last_status or 'unknown',
        'reason': f'timed out after {timeout_seconds}s',
        'job': job_payload(jid),
    }
def subagent_run(data):
    """
    Run gen2 as a subagent: submit a job and optionally wait for completion.

    Intended for programmatic use from another agent via HTTP or direct import.
    """
    if not isinstance(data, dict):
        data = {}
    wait = data.get('wait', True)
    if isinstance(wait, str):
        wait = wait.strip().lower() not in ('0', 'false', 'no', '')
    timeout_seconds = data.get('timeout_seconds', 3600)
    poll_interval_seconds = data.get('poll_interval_seconds', 2)
    include_logs = bool(data.get('include_logs', False))
    init_if_needed = data.get('init_if_needed', True)
    if isinstance(init_if_needed, str):
        init_if_needed = init_if_needed.strip().lower() not in ('0', 'false', 'no', '')
    if init_if_needed:
        init_agent()
    config = normalize_submission(data)
    jid = create_job(config)
    started = start_next()
    out = {
        'success': True,
        'job_id': jid,
        'started': started,
        'status': 'queued',
        'poll_url': f'/api/job/{jid}',
        'logs_url': f'/api/job/{jid}/logs',
    }
    if not wait:
        tick()
        st = read_json(job_dir(jid) / 'status.json', {}) or {}
        out['status'] = st.get('status') or 'queued'
        return out
    waited = _wait_for_job(jid, timeout_seconds=timeout_seconds, poll_interval_seconds=poll_interval_seconds)
    out.update({
        'success': bool(waited.get('success')),
        'timed_out': bool(waited.get('timed_out')),
        'status': waited.get('status'),
        'reason': waited.get('reason'),
        'result': (waited.get('job') or {}).get('result'),
        'job': waited.get('job'),
    })
    if include_logs:
        out['logs'] = job_logs(jid)
    return out
# actions
def init_agent():
    ensure_module_path()

    from modules.ensure_memory_files import ensure_memory_files
    from modules.ensure_project_git import ensure_project_git

    # Canonical memory initialization.
    ensure_memory_files()

    # Web GUI queue/current files only.
    ensure_storage()

    git_status = ensure_project_git(project_root())

    return {
        "success": True,
        "message": "initialized using ensure_memory_files",
        "project_root": str(project_root()),
        "source_dir": str(source_dir()),
        "memory_dir": str(memory_dir()),
        "jobs_dir": str(jobs_dir()),
        "git": git_status,
    }
def refresh_all():
    ensure_module_path()

    out = {
        "success": True,
        "results": []
    }
    
    try:
        from modules.refresh_registry import refresh_registry

        ok, msg = refresh_registry()
        out["results"].append({
            "name": "refresh_registry",
            "success": bool(ok),
            "message": str(msg),
        })

        if not ok:
            out["success"] = False

    except Exception as e:
        out["success"] = False
        out["results"].append({
            "name": "refresh_registry",
            "success": False,
            "error": str(e),
        })
    
    """
    try:
        try:
            from modules.refresh_modules_registry import refresh_modules_registry
        except Exception:
            from modules.refresh_module_registry import refresh_modules_registry

        res = refresh_modules_registry()
        out["results"].append({
            "name": "refresh_modules_registry",
            "success": True,
            "message": str(res),
        })

    except Exception as e:
        out["success"] = False
        out["results"].append({
            "name": "refresh_modules_registry",
            "success": False,
            "error": str(e),
        })
    """
    return out
def update_registry_api():
    ensure_module_path()

    out = {
        "success": True,
        "results": []
    }

    try:
        from modules.update_registry import update_registry

        ok, msg = update_registry()
        out["results"].append({
            "name": "update_registry",
            "success": bool(ok),
            "message": str(msg),
        })

        if not ok:
            out["success"] = False

    except Exception as e:
        out["success"] = False
        out["results"].append({
            "name": "update_registry",
            "success": False,
            "error": str(e),
        })

    return out
def git_action(data):
    action=str(data.get('action','status')); mp={'status':['status','--short'],'diff':['diff'],'log':['log','--oneline','--graph','--decorate','--all','-n','30'],'add_all':['add','.']}
    mutating={'add_all','commit'}
    if action in mutating:
        with _jobs_lock:
            refresh_running()
            n=running_count()
            if n>1:
                return {
                    'success':False,
                    'cmd':'git '+action,
                    'reason':'refusing git write while multiple jobs are running',
                    'running_count':n,
                    'current':load_current(),
                    'background':load_background(),
                }
    if action=='commit':
        msg=str(data.get('message','')).strip()
        if not msg: raise ValueError('commit message required')
        args=['commit','-m',msg]
    elif action in mp: args=mp[action]
    else: raise ValueError('unsupported git action')
    p=subprocess.run(['git']+args,cwd=str(project_root()),capture_output=True,text=True,timeout=120)
    return {'success':p.returncode==0,'cmd':'git '+' '.join(args),'returncode':p.returncode,'stdout':p.stdout,'stderr':p.stderr}
def opencode_bootstrap_api():
    ensure_module_path()
    from modules.opencode_config import load_opencode_config, public_opencode_config
    from modules.opencode_registry import audit_opencode_transports

    return {
        "success": True,
        "config": public_opencode_config(load_opencode_config()),
        "transport_audit": audit_opencode_transports(),
    }


def opencode_save_api(data):
    ensure_module_path()
    from modules.opencode_config import public_opencode_config, save_opencode_config

    cfg = data.get("config") if isinstance(data, dict) else {}
    saved = save_opencode_config(cfg if isinstance(cfg, dict) else data)
    return {
        "success": True,
        "config": public_opencode_config(saved),
    }


def github_bootstrap_api():
    ensure_module_path()
    from modules.github_git import github_bootstrap
    return github_bootstrap(str(project_root()))
def github_save_api(data):
    ensure_module_path()
    from modules.github_git import github_save_and_bootstrap
    return github_save_and_bootstrap(data, str(project_root()))
def github_test_api(data):
    ensure_module_path()
    from modules.github_config import save_github_config
    from modules.github_git import test_github_login
    cfg = data.get('config') if isinstance(data, dict) else {}
    if cfg:
        saved = save_github_config(cfg)
    else:
        from modules.github_config import load_github_config
        saved = load_github_config()
    from modules.github_config import public_github_config
    result = test_github_login(saved)
    result['config'] = public_github_config(saved)
    return result
def github_remote_api(data):
    ensure_module_path()
    from modules.github_config import load_github_config, save_github_config
    from modules.github_git import configure_github_remote
    cfg = data.get('config') if isinstance(data, dict) else {}
    saved = save_github_config(cfg) if cfg else load_github_config()
    return configure_github_remote(saved, str(project_root()))
def github_clone_api(data):
    ensure_module_path()
    from modules.ensure_project_git import ensure_project_git
    from modules.github_config import load_github_config, save_github_config
    from modules.github_git import clone_github_repo, github_bootstrap
    cfg = data.get('config') if isinstance(data, dict) else {}
    saved = save_github_config(cfg) if cfg else load_github_config()
    result = clone_github_repo(saved, str(project_root()), force=bool(data.get('force')))
    if result.get('success'):
        result['gitignore'] = ensure_project_git(project_root())
    result['status'] = github_bootstrap(str(project_root())).get('status')
    return result
def github_push_api(data):
    ensure_module_path()
    from modules.github_config import load_github_config, save_github_config
    from modules.github_git import github_bootstrap, push_github_repo
    cfg = data.get('config') if isinstance(data, dict) else {}
    saved = save_github_config(cfg) if cfg else load_github_config()
    result = push_github_repo(
        saved,
        str(project_root()),
        message=str(data.get('message') or '').strip() or None,
        add_all=bool(data.get('add_all', True)),
    )
    result['status'] = github_bootstrap(str(project_root())).get('status')
    return result
def llm_memory_api():
    ensure_module_path()
    from modules.llm_memory import format_llm_memory_list, list_entries_public
    return {
        'success': True,
        'entries': list_entries_public(),
        'formatted': format_llm_memory_list(),
    }

# discussion mode
def discussion_gui_defaults():
    ensure_module_path()
    from modules.model_config import get_role_config
    cfg = get_role_config('discussion')
    return {
        'source': cfg.get('source'),
        'model': cfg.get('model'),
        'effort': cfg.get('effort'),
        'max_tokens': cfg.get('max_tokens'),
    }
def discussion_bootstrap():
    ensure_module_path()
    from modules.discussion_mode import discussion_context
    return discussion_context(defaults=discussion_gui_defaults())
def discussion_reset():
    ensure_module_path()
    from modules.discussion_mode import reset_session
    return {'success': True, 'session': reset_session(defaults=discussion_gui_defaults())}
def discussion_post_message(data):
    ensure_module_path()
    from modules.discussion_mode import discussion_send_message, load_session
    defaults = discussion_gui_defaults()
    return discussion_send_message(
        message=str(data.get('message', '')),
        selected_indices=data.get('selected_indices'),
        defaults=defaults,
        session=load_session(),
    )
def discussion_update_settings(data):
    ensure_module_path()
    from modules.discussion_mode import discussion_update_settings, load_session
    return discussion_update_settings(
        defaults=discussion_gui_defaults(),
        session=load_session(),
    )
def discussion_save(data):
    ensure_module_path()
    from modules.discussion_mode import discussion_save_files
    return discussion_save_files(
        project=str(data.get('project', '')),
        plan=str(data.get('plan', '')),
    )
def planning_save(data):
    ensure_module_path()
    from modules.discussion_mode import save_planning_files
    return save_planning_files(
        project=str(data.get('project', '')),
        plan=str(data.get('plan', '')),
    )
def discussion_discard():
    ensure_module_path()
    from modules.discussion_mode import discussion_discard_files
    return discussion_discard_files()
def discussion_resolve(data):
    ensure_module_path()
    from modules.discussion_mode import discussion_resolve_entries
    entries = data.get('resolved_entries') or data.get('entries') or []
    if not isinstance(entries, list):
        raise ValueError('resolved_entries must be a list')
    return discussion_resolve_entries(entries)
def discussion_skip_resolve():
    ensure_module_path()
    from modules.discussion_mode import load_session, save_session
    session = load_session()
    session['phase'] = 'chat'
    save_session(session)
    return {'success': True, 'session': session}
# model config
def model_config_bootstrap():
    ensure_module_path()
    from modules.model_config import (
        load_model_config,
        default_model_config,
        LLM_ROLES,
        ROLE_LABELS,
        SUBAGENT_ROLES,
        LLM_SOURCES,
        PARSE_FALLBACK_KINDS,
        PARSE_FALLBACK_LABELS,
        role_config_summary,
        parse_fallback_summary,
    )
    return {
        'success': True,
        'config': load_model_config(),
        'defaults': default_model_config(),
        'summary': role_config_summary(),
        'parse_fallback_summary': parse_fallback_summary(),
        'roles': [{'id': role, 'label': ROLE_LABELS.get(role, role)} for role in LLM_ROLES],
        'subagent_roles': [{'id': role, 'label': ROLE_LABELS.get(role, role)} for role in SUBAGENT_ROLES],
        'parse_fallback_kinds': [{'id': kind, 'label': PARSE_FALLBACK_LABELS.get(kind, kind)} for kind in PARSE_FALLBACK_KINDS],
        'sources': list(LLM_SOURCES),
    }
def model_config_save(data):
    ensure_module_path()
    from modules.model_config import save_model_config
    config = data.get('config') if isinstance(data, dict) else {}
    if not config:
        config = data
    saved = save_model_config(config)
    return {'success': True, 'config': saved}
def docker_config_bootstrap():
    ensure_module_path()
    from modules.docker_exec import bootstrap_docker_api
    return bootstrap_docker_api()
def docker_config_save(data):
    ensure_module_path()
    from modules.docker_exec import save_docker_config
    config = data.get('config') if isinstance(data, dict) else {}
    if not config:
        config = data
    saved = save_docker_config(config)
    return {'success': True, 'config': saved}
def docker_containers_api():
    ensure_module_path()
    from modules.docker_exec import containers_for_job_picker
    return containers_for_job_picker()
def model_config_list_models(source):
    ensure_module_path()
    from modules.list_llm_models import list_models_for_source
    return list_models_for_source(source)
# http
def _nocache_headers(h):
    h.send_header('Cache-Control','no-store, no-cache, must-revalidate, max-age=0')
    h.send_header('Pragma','no-cache')
    h.send_header('Expires','0')
def jresp(h,obj,status=200):
    b=json.dumps(obj,ensure_ascii=False).encode(); h.send_response(status); h.send_header('Content-Type','application/json; charset=utf-8'); h.send_header('Content-Length',str(len(b))); _nocache_headers(h); h.end_headers(); h.wfile.write(b)
def hresp(h,text,status=200):
    b=text.encode(); h.send_response(status); h.send_header('Content-Type','text/html; charset=utf-8'); h.send_header('Content-Length',str(len(b))); _nocache_headers(h); h.end_headers(); h.wfile.write(b)
def reqjson(h):
    n=int(h.headers.get('Content-Length','0') or 0); return json.loads(h.rfile.read(n).decode()) if n>0 else {}
def load_html():
    p=source_dir()/'gen2_gui.html'
    if p.exists(): return p.read_text(encoding='utf-8')
    return '<html><body><h1>Missing gen2_gui.html</h1></body></html>'
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path=unquote(urlparse(self.path).path)
        try:
            if path=='/': return hresp(self,load_html())
            if path=='/api/jobs': return jresp(self,list_jobs())
            if path=='/api/file_tree':
                params=parse_qs(urlparse(self.path).query)
                flag=lambda k:(params.get(k) or ['0'])[0].lower() in ('1','true','yes','on')
                tree_path=(params.get('path') or ['.'])[0]
                return jresp(self,file_tree(path=tree_path, include_agent=flag('include_agent'), include_agent_memory=flag('include_agent_memory')))
            if path=='/api/tracked_folders': return jresp(self,tracked_folders())
            if path=='/api/registry_contexts': return jresp(self,registry_contexts())
            if path=='/api/subagent/status': return jresp(self,subagent_status())
            if path=='/api/llm_memory': return jresp(self,llm_memory_api())
            if path=='/api/discussion/context': return jresp(self,discussion_bootstrap())
            if path=='/api/model_config': return jresp(self,model_config_bootstrap())
            if path=='/api/docker/config': return jresp(self,docker_config_bootstrap())
            if path=='/api/docker/containers': return jresp(self,docker_containers_api())
            if path=='/api/github': return jresp(self,github_bootstrap_api())
            if path=='/api/opencode': return jresp(self,opencode_bootstrap_api())
            q=urlparse(self.path).query
            if path=='/api/model_config/models':
                params=parse_qs(q)
                source=(params.get('source') or ['opencode'])[0]
                return jresp(self,model_config_list_models(source))
            parts=[p for p in path.split('/') if p]
            if len(parts)==3 and parts[:2]==['api','job']: return jresp(self,job_payload(parts[2]))
            if len(parts)==4 and parts[:2]==['api','job'] and parts[3]=='logs':
                lp=parse_qs(q)
                def _off(name):
                    try: return int((lp.get(name) or [None])[0])
                    except (TypeError,ValueError): return None
                return jresp(self,job_logs(parts[2],_off('stdout_offset'),_off('stderr_offset')))
            if len(parts)==4 and parts[:2]==['api','job'] and parts[3]=='progress': return jresp(self,job_progress(parts[2]))
            return jresp(self,{'error':'not found'},404)
        except Exception as e: return jresp(self,{'error':str(e)},500)
    def do_POST(self):
        path=unquote(urlparse(self.path).path)
        try:
            data=reqjson(self)
            if path=='/api/submit':
                jid=create_job(normalize_submission(data)); started=start_next(); return jresp(self,{'success':True,'job_id':jid,'started':started})
            if path=='/api/tick': return jresp(self,tick())
            if path=='/api/init': return jresp(self,init_agent())
            if path=='/api/refresh_all_registries': return jresp(self,refresh_all())
            if path=='/api/update_registry': return jresp(self,update_registry_api())
            if path=='/api/tracked_folders/add': return jresp(self,add_tracked(data))
            if path=='/api/tracked_folders/remove': return jresp(self,remove_tracked(data))
            if path == "/api/stop_current_job":
                return jresp(self, stop_current_job())
            if path == "/api/background_current_job":
                return jresp(self, background_current_job())
            if path == "/api/stop_job":
                return jresp(self, stop_job(data))
            
            if path == "/api/restart_current_job":
                return jresp(self, restart_current_job())
            
            if path == "/api/restart_job":
                return jresp(self, restart_job(data))
            
            if path == "/api/stop_all_jobs":
                return jresp(self, stop_all_jobs())
            if path == "/api/cancel_queued_jobs":
                return jresp(self, cancel_queued_jobs(data))
            if path == "/api/start_queued_jobs_parallel":
                return jresp(self, start_queued_jobs_parallel(data))
            if path == "/api/clear_completed_jobs":
                return jresp(self, clear_completed_jobs())
            if path == "/api/shutdown":
                return jresp(self, shutdown_server())
            if path == "/api/subagent/run":
                return jresp(self, subagent_run(data))
            if path=='/api/discussion/reset':
                return jresp(self, discussion_reset())
            if path=='/api/discussion/message':
                return jresp(self, discussion_post_message(data))
            if path=='/api/discussion/settings':
                return jresp(self, discussion_update_settings(data))
            if path=='/api/discussion/save':
                return jresp(self, discussion_save(data))
            if path=='/api/planning/save':
                return jresp(self, planning_save(data))
            if path=='/api/discussion/discard':
                return jresp(self, discussion_discard())
            if path=='/api/discussion/resolve':
                return jresp(self, discussion_resolve(data))
            if path=='/api/discussion/skip_resolve':
                return jresp(self, discussion_skip_resolve())
            if path=='/api/model_config/save':
                return jresp(self, model_config_save(data))
            if path=='/api/docker/config/save':
                return jresp(self, docker_config_save(data))
            if path=='/api/git': return jresp(self,git_action(data))
            if path=='/api/opencode/save': return jresp(self, opencode_save_api(data))
            if path=='/api/github/save': return jresp(self,github_save_api(data))
            if path=='/api/github/test': return jresp(self,github_test_api(data))
            if path=='/api/github/remote': return jresp(self,github_remote_api(data))
            if path=='/api/github/clone': return jresp(self,github_clone_api(data))
            if path=='/api/github/push': return jresp(self,github_push_api(data))
            return jresp(self,{'error':'not found'},404)
        except Exception as e: return jresp(self,{'success':False,'error':str(e)},500)
    def log_message(self,fmt,*args): sys.stderr.write('[%s] %s\n'%(self.log_date_time_string(),fmt%args))
def start_mcp_gateway():
    script=mcp_gateway_script()
    if not script.exists():
        print(f'WARNING: MCP gateway not found: {script}',file=sys.stderr); return None
    root=project_root()
    jupyter_public_host=os.environ.get('JUPYTER_PUBLIC_HOST','100.125.87.90')
    jupyter_public_port=os.environ.get('JUPYTER_PUBLIC_PORT','7192')
    gateway_port=str(os.environ.get('MCP_GATEWAY_PORT','7890'))
    public_base=f'http://{jupyter_public_host}:{jupyter_public_port}/proxy/{gateway_port}'
    log_path=mcp_gateway_log(); log_path.parent.mkdir(parents=True,exist_ok=True)
    cmd=[sys.executable,'-u',str(script),'--jupyter','--root',str(root),'--host','127.0.0.1','--port',gateway_port,'--public-base',public_base]
    env=os.environ.copy(); env.setdefault('MCP_GATEWAY_ROOT',str(root))
    try: logf=open(log_path,'a',encoding='utf-8')
    except Exception as e:
        print(f'WARNING: MCP gateway log unavailable ({log_path}): {e}',file=sys.stderr); logf=subprocess.DEVNULL
    p=subprocess.Popen(cmd,cwd=str(source_dir()),env=env,stdout=logf,stderr=subprocess.STDOUT,start_new_session=True)
    time.sleep(0.3)
    if p.poll() is not None:
        print(f'WARNING: MCP gateway exited early (see {log_path})',file=sys.stderr); return None
    print(f'MCP gateway started on 127.0.0.1:{gateway_port} (Jupyter proxy: {public_base}/mcp)')
    print(f'MCP gateway log: {log_path}')
    return p
def stop_mcp_gateway(proc):
    if proc is None: return
    pid=proc.pid
    if not alive(pid): return
    try: os.killpg(os.getpgid(pid),signal.SIGTERM)
    except Exception:
        try: proc.terminate()
        except Exception: pass
    try: proc.wait(timeout=3)
    except Exception:
        try: os.killpg(os.getpgid(pid),signal.SIGKILL)
        except Exception:
            try: proc.kill()
            except Exception: pass
def run_server(host='127.0.0.1',port=7860,start_mcp=True):
    global _http_server
    os.chdir(project_root()); ensure_storage()
    mcp_proc=start_mcp_gateway() if start_mcp else None
    _http_server=ThreadingHTTPServer((host,port),Handler)
    print(f'Gen2 web GUI serving at http://{host}:{port}/'); print(f'Project root: {project_root()}'); print(f'Source dir: {source_dir()}'); print(f'Worker: {worker_script()}'); print(f'JupyterLab proxy: <base>/proxy/{port}/')
    try: _http_server.serve_forever()
    except KeyboardInterrupt: print('\nStopping Gen2 web GUI.')
    finally:
        stop_mcp_gateway(mcp_proc)
        _http_server.server_close()
def main():
    ap=argparse.ArgumentParser(); ap.add_argument('--host',default='127.0.0.1'); ap.add_argument('--port',type=int,default=7860); ap.add_argument('--no-mcp-gateway',action='store_true',help='Do not start the Jupyter MCP gateway alongside the web GUI'); a=ap.parse_args(); run_server(a.host,a.port,start_mcp=not a.no_mcp_gateway)
if __name__=='__main__': main()
