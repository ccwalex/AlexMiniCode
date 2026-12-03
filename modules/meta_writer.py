MODULE_METADATA = {
    "name": "meta_writer",
    "type": "function",
    "description": "Appends relative file path to metadata and writes metadata to a txt file named after the module.",
    "functions": [
        {
            "name": "meta_writer",
            "inputs": {
                "metadata": "dict, metadata from meta_caller",
                "file_path": "str, path to the module file",
                "output_path": "str or None, path to write",
                "content": "str or None, source content for SHA-256 sidecar hash"
            },
            "outputs": "None"
        }
    ]
}

import hashlib
import os
import json
from cfg import CFG
from track_folders import TrackFolders


METADATA_KEYS = ("name", "type", "description", "functions", "path")
MODULE_HASHES_REL = os.path.join("agent_memory", "core", "module_hashes")


def hash_module_content(content: str) -> str:
    return hashlib.sha256(str(content).encode("utf-8")).hexdigest()


def _legacy_hash_path_for_sidecar(sidecar_path: str) -> str:
    if sidecar_path.endswith(".txt"):
        return sidecar_path[:-4] + ".hash"
    return sidecar_path + ".hash"


def hash_path_for_source(source_rel_path: str) -> str:
    normalized = _normalize_rel(source_rel_path)
    project_root = CFG.PROJECT_ROOT
    return os.path.join(project_root, MODULE_HASHES_REL, normalized + ".hash")


def read_module_hash(source_rel_path: str, legacy_sidecar_path: str | None = None) -> str | None:
    def _read_file(path):
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                stored = handle.read().strip()
            return stored or None
        except Exception:
            return None

    stored = _read_file(hash_path_for_source(source_rel_path))
    if stored:
        return stored

    if legacy_sidecar_path:
        return _read_file(_legacy_hash_path_for_sidecar(legacy_sidecar_path))
    return None


def write_module_hash(source_rel_path: str, content: str) -> None:
    hash_path = hash_path_for_source(source_rel_path)
    os.makedirs(os.path.dirname(hash_path), exist_ok=True)
    digest = hash_module_content(content)
    with open(hash_path, "w", encoding="utf-8") as handle:
        handle.write(digest + "\n")


def remove_module_hash(source_rel_path: str, legacy_sidecar_path: str | None = None) -> None:
    hash_path = hash_path_for_source(source_rel_path)
    if os.path.isfile(hash_path):
        os.remove(hash_path)
    _remove_empty_hash_parents(hash_path)

    if legacy_sidecar_path:
        legacy_path = _legacy_hash_path_for_sidecar(legacy_sidecar_path)
        if os.path.isfile(legacy_path):
            os.remove(legacy_path)


def _remove_empty_hash_parents(hash_file_path: str) -> None:
    project_root = os.path.abspath(CFG.PROJECT_ROOT)
    hashes_root = os.path.abspath(os.path.join(project_root, MODULE_HASHES_REL))
    parent = os.path.dirname(os.path.abspath(hash_file_path))

    while parent and os.path.abspath(parent) != hashes_root:
        try:
            common = os.path.commonpath([parent, hashes_root])
        except Exception:
            break
        if common != hashes_root:
            break
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)


def _read_source_for_hash(project_root: str, relative_path: str) -> str:
    abs_path = os.path.join(project_root, relative_path)
    with open(abs_path, "r", encoding="utf-8") as f:
        return f.read()


def _normalize_rel(path):
    return os.path.normpath(path).replace("\\", "/")


def _strip_code_fences(text):
    text = str(text).strip()
    if not text.startswith("```"):
        return text

    lines = text.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _response_text(raw):
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, dict):
        return ""

    for key in ("content", "text", "output", "response"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value

    message = raw.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        return message["content"]
    if isinstance(message, str) and message.strip():
        return message

    choices = raw.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            msg = first.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                return msg["content"]
            if isinstance(first.get("text"), str):
                return first["text"]

    candidates = raw.get("candidates")
    if isinstance(candidates, list) and candidates:
        first = candidates[0]
        if isinstance(first, dict):
            content = first.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, dict):
                parts = content.get("parts")
                if isinstance(parts, list):
                    joined = "".join(
                        part.get("text", "")
                        for part in parts
                        if isinstance(part, dict)
                    )
                    if joined.strip():
                        return joined

    return ""


def _parse_json_object(text):
    text = _strip_code_fences(text)
    if not text:
        return None

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None

    try:
        parsed = json.loads(text[start : end + 1])
    except Exception:
        return None

    return parsed if isinstance(parsed, dict) else None


def _looks_like_module_metadata(value):
    return isinstance(value, dict) and "name" in value and (
        "functions" in value or "type" in value or "description" in value
    )


def _coerce_metadata_dict(raw):
    if isinstance(raw, str):
        parsed = _parse_json_object(raw)
        return parsed if isinstance(parsed, dict) else {}

    if not isinstance(raw, dict):
        return {}

    if _looks_like_module_metadata(raw):
        return raw

    nested = raw.get("metadata")
    if _looks_like_module_metadata(nested):
        return nested

    text = _response_text(raw)
    if text:
        parsed = _parse_json_object(text)
        if _looks_like_module_metadata(parsed):
            return parsed
        if isinstance(parsed, dict) and _looks_like_module_metadata(parsed.get("metadata")):
            return parsed["metadata"]

    return {}


def sanitize_module_metadata(raw, path=None):
    """Keep only MODULE_METADATA fields plus path. Drop LLM envelope fields."""
    parsed = _coerce_metadata_dict(raw)
    entry = {}

    for key in METADATA_KEYS:
        value = parsed.get(key)
        if value is not None:
            entry[key] = value

    if path:
        entry["path"] = _normalize_rel(path)

    return entry


def _find_tracked_metadata_output(file_path):
    project_root = CFG.PROJECT_ROOT
    abs_file_path = os.path.abspath(os.path.join(project_root, file_path))

    tracker = TrackFolders()
    rows = tracker.get_all()

    best = None

    for row in rows:
        folder_path = row.get("folder_path")
        metadata_path = row.get("metadata_path")

        if not folder_path or not metadata_path:
            continue

        abs_folder = os.path.abspath(os.path.join(project_root, folder_path))

        try:
            common = os.path.commonpath([abs_file_path, abs_folder])
        except Exception:
            continue

        if common != abs_folder:
            continue

        rel_inside = os.path.relpath(abs_file_path, abs_folder)
        candidate = {
            "folder_path": folder_path,
            "metadata_path": metadata_path,
            "rel_inside": _normalize_rel(rel_inside),
            "folder_len": len(abs_folder),
        }

        if best is None or candidate["folder_len"] > best["folder_len"]:
            best = candidate

    if best is None:
        return None

    output_rel = os.path.join(
        best["metadata_path"],
        best["rel_inside"] + ".txt",
    )

    return os.path.abspath(os.path.join(project_root, output_rel))


def meta_writer(
    metadata: dict,
    file_path: str,
    output_path: str | None = None,
    content: str | None = None,
) -> None:
    project_root = CFG.PROJECT_ROOT

    abs_file_path = os.path.abspath(os.path.join(project_root, file_path))
    relative_path = os.path.relpath(abs_file_path, start=project_root)
    relative_path = _normalize_rel(relative_path)

    metadata = sanitize_module_metadata(metadata, path=relative_path)

    if not metadata.get("name"):
        raise ValueError("Metadata missing 'name' key")

    if output_path is None:
        output_path = _find_tracked_metadata_output(relative_path)

    if output_path is None:
        meta_dir = os.path.join(project_root, "agent_memory", "meta")
        output_path = os.path.join(meta_dir, f"{metadata['name']}.txt")

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2, ensure_ascii=False)

    if content is None:
        content = _read_source_for_hash(project_root, relative_path)
    write_module_hash(relative_path, content)


if __name__ == "__main__":
    raw = {
        "name": "example",
        "type": "function",
        "description": "demo",
        "functions": [{"name": "example", "inputs": {}, "outputs": "None"}],
        "llm_source": "opencode",
        "llm_model": "deepseek-v4-flash",
        "fallback_used": False,
        "cursor_params": [],
    }
    cleaned = sanitize_module_metadata(raw, path="modules/example.py")
    assert cleaned == {
        "name": "example",
        "type": "function",
        "description": "demo",
        "functions": [{"name": "example", "inputs": {}, "outputs": "None"}],
        "path": "modules/example.py",
    }
    assert "llm_source" not in cleaned
    assert "llm_model" not in cleaned

    wrapped = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "name": "wrapped",
                            "type": "function",
                            "description": "from llm",
                            "functions": [{"name": "wrapped", "inputs": {}, "outputs": "str"}],
                        }
                    )
                }
            }
        ],
        "llm_source": "cursor",
        "llm_model": "composer",
    }
    from_wrapper = sanitize_module_metadata(wrapped, path="code/wrapped.py")
    assert from_wrapper["name"] == "wrapped"
    assert from_wrapper["path"] == "code/wrapped.py"
    assert "llm_source" not in from_wrapper

    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="meta_writer_hash_")
    try:
        old_root = CFG.PROJECT_ROOT
        CFG.PROJECT_ROOT = tmp
        src_dir = os.path.join(tmp, "code")
        os.makedirs(src_dir, exist_ok=True)
        source_body = "print('hash_test')\n"
        src_path = os.path.join(src_dir, "sample.py")
        with open(src_path, "w", encoding="utf-8") as handle:
            handle.write(source_body)
        sidecar = os.path.join(tmp, "agent_memory", "meta", "sample.py.txt")
        meta_writer(
            {
                "name": "sample",
                "type": "function",
                "description": "demo",
                "functions": [{"name": "sample", "inputs": {}, "outputs": "None"}],
            },
            "code/sample.py",
            output_path=sidecar,
            content=source_body,
        )
        hash_file = hash_path_for_source("code/sample.py")
        assert os.path.isfile(hash_file)
        assert read_module_hash("code/sample.py") == hash_module_content(source_body)
    finally:
        CFG.PROJECT_ROOT = old_root
        shutil.rmtree(tmp, ignore_errors=True)

    print("META_WRITER SANITIZE SELF TEST PASSED")