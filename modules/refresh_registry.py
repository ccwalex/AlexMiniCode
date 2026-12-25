MODULE_METADATA = {
    "name": "refresh_registry",
    "type": "function",
    "description": "Regenerate all tracked-folder module metadata files and rebuild global metadata JSON.",
    "functions": [
        {
            "name": "refresh_registry",
            "inputs": {},
            "outputs": "tuple (bool, str)"
        }
    ]
}

import os
import json
import traceback

from track_folders import TrackFolders
from meta_caller import meta_caller
from meta_writer import (
    meta_writer,
    sanitize_module_metadata,
    hash_module_content,
    read_module_hash,
    write_module_hash,
    remove_module_hash,
)
from read_file import read_file
from cfg import CFG
from safe_path import safe_path


EXCLUDED_DIRS = {
    ".git",
    "__pycache__",
    ".ipynb_checkpoints",
    "node_modules",
    ".venv",
    "venv",
    "env",
    ".pytest_cache",
    ".mypy_cache",
}

EXCLUDED_SUFFIXES = {
    ".pyc", ".pyo",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico",
    ".pdf", ".zip", ".tar", ".gz", ".7z",
    ".mp4", ".mov", ".avi",
    ".sqlite", ".db",
    ".parquet", ".npy", ".npz", ".pt", ".pth",
}

CODE_TYPE_EXTENSIONS = {
    "py": {".py"},
    "python": {".py"},
    "html": {".html", ".htm"},
    "react": {".tsx", ".jsx", ".ts", ".js"},
    "ts": {".ts", ".tsx", ".js", ".jsx"},
    "js": {".js", ".jsx", ".ts", ".tsx"},
    "md": {".md"},
}


def _should_skip_dir(dirname):
    return dirname in EXCLUDED_DIRS


def _should_scan_file(path, code_type):
    suffix = os.path.splitext(path)[1].lower()

    if suffix in EXCLUDED_SUFFIXES:
        return False

    allowed = CODE_TYPE_EXTENSIONS.get(str(code_type).lower().strip())

    if allowed is None:
        # Unknown code type: allow common text/code files.
        return suffix in {
            ".py", ".js", ".jsx", ".ts", ".tsx",
            ".html", ".htm", ".css",
            ".md", ".txt", ".json", ".yaml", ".yml",
            ".sh",
        }

    return suffix in allowed


def _safe_metadata_path(metadata_path, rel_path_in_folder):
    """
    Expected metadata location for one file.

    Example:
        folder_path = code
        metadata_path = agent_memory/meta/code
        source file = code/a/b.py
        rel_path_in_folder = a/b.py

    Result:
        agent_memory/meta/code/a/b.py.txt
    """
    expected_rel = os.path.join(metadata_path, rel_path_in_folder + ".txt")
    return safe_path(expected_rel)


def _metadata_exists(metadata_path, rel_path_in_folder):
    expected = _safe_metadata_path(metadata_path, rel_path_in_folder)
    return os.path.exists(expected), expected


def _sidecar_has_metadata(meta_sidecar_path):
    try:
        with open(meta_sidecar_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return isinstance(data, dict) and bool(data.get("name"))
    except Exception:
        return False


def _write_metadata_fallback(metadata, expected_meta_full, rel_file_path, content=None):
    """
    meta_writer is the canonical writer. This fallback only writes to the exact
    expected path if meta_writer did not create it.
    """
    os.makedirs(os.path.dirname(expected_meta_full), exist_ok=True)

    data = sanitize_module_metadata(metadata, path=rel_file_path)
    if not data.get("name"):
        return

    with open(expected_meta_full, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    if content is not None:
        write_module_hash(rel_file_path, content)


def _normalize_rel(path):
    return os.path.normpath(str(path or "")).replace("\\", "/")


def _source_full_for_sidecar(abs_folder_path, abs_meta_dir, meta_file_path, meta_data=None):
    """
    Map a sidecar file back to its source module path.

    Sidecar agent_memory/meta/code/a/b.py.txt -> source code/a/b.py
    """
    if isinstance(meta_data, dict) and meta_data.get("path"):
        source_rel = _normalize_rel(meta_data.get("path"))
        try:
            return safe_path(source_rel)
        except Exception:
            return os.path.normpath(os.path.join(CFG.PROJECT_ROOT, source_rel))

    if not abs_folder_path:
        return None

    rel_in_meta = _normalize_rel(os.path.relpath(meta_file_path, abs_meta_dir))
    if rel_in_meta.startswith(".."):
        return None
    if not rel_in_meta.endswith(".txt"):
        return None

    rel_in_folder = rel_in_meta[:-4]
    return os.path.normpath(os.path.join(abs_folder_path, rel_in_folder.replace("/", os.sep)))


def _sidecar_source_exists(abs_folder_path, abs_meta_dir, meta_file_path, meta_data=None):
    candidates = []

    inferred = _source_full_for_sidecar(
        abs_folder_path,
        abs_meta_dir,
        meta_file_path,
        meta_data=None,
    )
    if inferred:
        candidates.append(inferred)

    from_json = _source_full_for_sidecar(
        abs_folder_path,
        abs_meta_dir,
        meta_file_path,
        meta_data,
    )
    if from_json and from_json not in candidates:
        candidates.append(from_json)

    if not candidates:
        return True

    return any(os.path.exists(path) for path in candidates)


def _remove_empty_sidecar_parents(meta_file_path, abs_meta_dir):
    parent = os.path.dirname(meta_file_path)
    abs_meta_dir = os.path.abspath(abs_meta_dir)

    while parent and os.path.abspath(parent) != abs_meta_dir:
        try:
            common = os.path.commonpath(
                [os.path.abspath(parent), abs_meta_dir]
            )
        except Exception:
            break
        if common != abs_meta_dir:
            break
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)


def _prune_stale_sidecars(abs_folder_path, abs_meta_dir):
    """
    Delete metadata sidecars whose corresponding source files no longer exist.
    """
    removed = 0
    errors = []

    if not abs_folder_path or not os.path.isdir(abs_meta_dir):
        return removed, errors

    for root, dirs, files in os.walk(abs_meta_dir):
        dirs[:] = [d for d in dirs if not _should_skip_dir(d)]

        for filename in files:
            if not filename.endswith(".txt"):
                continue

            meta_file_path = os.path.join(root, filename)
            source_full = _source_full_for_sidecar(
                abs_folder_path,
                abs_meta_dir,
                meta_file_path,
            )

            if source_full is None or os.path.exists(source_full):
                continue

            try:
                os.remove(meta_file_path)
                source_rel = _normalize_rel(
                    os.path.relpath(source_full, CFG.PROJECT_ROOT)
                )
                remove_module_hash(source_rel, legacy_sidecar_path=meta_file_path)
                removed += 1
                _remove_empty_sidecar_parents(meta_file_path, abs_meta_dir)
            except Exception as e:
                errors.append(
                    f"Could not remove stale sidecar {meta_file_path}: {e}"
                )

    return removed, errors


def _rebuild_global_metadata(tracked_folders):
    global_metadata = {}

    for folder in tracked_folders:
        meta_dir = folder.get("metadata_path") or folder.get("meta_path")
        folder_path = folder.get("folder_path") or folder.get("folder") or folder.get("path")

        if not meta_dir:
            continue

        try:
            abs_meta_dir = safe_path(meta_dir)
        except Exception:
            continue

        if not os.path.exists(abs_meta_dir):
            continue

        try:
            abs_folder_path = safe_path(folder_path) if folder_path else None
        except Exception:
            abs_folder_path = None

        for root, dirs, files in os.walk(abs_meta_dir):
            dirs[:] = [d for d in dirs if not _should_skip_dir(d)]

            for filename in files:
                if not filename.endswith(".txt"):
                    continue

                meta_file_path = os.path.join(root, filename)

                try:
                    with open(meta_file_path, "r", encoding="utf-8") as f:
                        meta_data = json.load(f)

                    if not _sidecar_source_exists(
                        abs_folder_path,
                        abs_meta_dir,
                        meta_file_path,
                        meta_data,
                    ):
                        continue

                    rel_meta_path = os.path.relpath(meta_file_path, CFG.PROJECT_ROOT)
                    rel_meta_path = rel_meta_path.replace("\\", "/")

                    key = rel_meta_path
                    if isinstance(meta_data, dict):
                        source_path = meta_data.get("path") or rel_meta_path
                        global_metadata[key] = sanitize_module_metadata(
                            meta_data,
                            path=source_path,
                        )
                    else:
                        continue

                except Exception:
                    continue

    output_rel = os.path.join("agent_memory", "core", "metadata.json")
    output_full = safe_path(output_rel)
    os.makedirs(os.path.dirname(output_full), exist_ok=True)

    # Compact JSON: this file is injected into prompts verbatim by the verifier
    # and Gen1 registry readers, and indentation costs ~37% more tokens.
    with open(output_full, "w", encoding="utf-8") as f:
        json.dump(global_metadata, f, ensure_ascii=False, separators=(",", ":"))


def run_registry_metadata_pass(overwrite=False, summary_verb="refreshed"):
    """
    Scan tracked folders, generate module metadata sidecars, prune sidecars
    whose source files are gone, then rebuild metadata.json.

    overwrite=False: generate metadata when a sidecar is missing or its source
    hash mismatches; stamp hashes for legacy sidecars without LLM regen.
    overwrite=True: regenerate metadata for every scanned file. On generate/write
    failure, leave any existing sidecar in place.
    """

    track_manager = TrackFolders()
    tracked_folders = track_manager.get_all()

    generated = 0
    regenerated = 0
    hash_stamped = 0
    existing = 0
    failed = 0
    scanned = 0
    skipped = 0
    removed = 0
    errors = []

    for folder in tracked_folders:
        folder_path = folder.get("folder_path") or folder.get("folder") or folder.get("path")
        code_type = folder.get("code_type") or folder.get("type") or ""
        metadata_path = folder.get("metadata_path") or folder.get("meta_path")

        if not folder_path or not metadata_path:
            skipped += 1
            continue

        try:
            abs_folder_path = safe_path(folder_path)
        except Exception as e:
            failed += 1
            errors.append(f"Invalid folder path {folder_path}: {e}")
            continue

        try:
            abs_meta_dir = safe_path(metadata_path)
        except Exception as e:
            failed += 1
            errors.append(f"Invalid metadata path {metadata_path}: {e}")
            continue

        if os.path.exists(abs_folder_path):
            for root, dirs, files in os.walk(abs_folder_path):
                dirs[:] = [d for d in dirs if not _should_skip_dir(d)]

                for filename in files:
                    abs_file_path = os.path.join(root, filename)

                    if not _should_scan_file(abs_file_path, code_type):
                        skipped += 1
                        continue

                    scanned += 1

                    try:
                        project_root_real = os.path.realpath(CFG.PROJECT_ROOT)
                        abs_file_real = os.path.realpath(abs_file_path)
                        rel_file_path = os.path.relpath(abs_file_real, project_root_real)
                        rel_file_path = rel_file_path.replace("\\", "/")

                        rel_path_in_folder = os.path.relpath(abs_file_path, abs_folder_path)
                        rel_path_in_folder = rel_path_in_folder.replace("\\", "/")

                        exists, expected_meta_full = _metadata_exists(
                            metadata_path,
                            rel_path_in_folder
                        )
                        had_sidecar = exists

                        success, content = read_file(rel_file_path)

                        if not success:
                            failed += 1
                            errors.append(f"Could not read {rel_file_path}: {content}")
                            continue

                        if not overwrite:
                            current_hash = hash_module_content(content)
                            stored_hash = (
                                read_module_hash(
                                    rel_file_path,
                                    legacy_sidecar_path=expected_meta_full,
                                )
                                if exists
                                else None
                            )

                            if exists and stored_hash == current_hash:
                                existing += 1
                                continue

                            if (
                                exists
                                and stored_hash is None
                                and _sidecar_has_metadata(expected_meta_full)
                            ):
                                write_module_hash(rel_file_path, content)
                                hash_stamped += 1
                                continue

                        metadata = meta_caller(path=rel_file_path, content=content)

                        if not isinstance(metadata, dict) or metadata.get("error") or not metadata.get("name"):
                            failed += 1
                            reason = (
                                metadata.get("error")
                                if isinstance(metadata, dict)
                                else f"meta_caller returned {type(metadata).__name__}"
                            )
                            errors.append(f"Could not generate metadata for {rel_file_path}: {reason}")
                            continue

                        writer_ok = True
                        try:
                            meta_writer(metadata, rel_file_path, content=content)
                        except Exception as e:
                            writer_ok = False
                            errors.append(f"meta_writer failed for {rel_file_path}: {e}")
                            if exists:
                                failed += 1
                                continue

                        if not os.path.exists(expected_meta_full):
                            _write_metadata_fallback(
                                metadata=metadata,
                                expected_meta_full=expected_meta_full,
                                rel_file_path=rel_file_path,
                                content=content,
                            )
                        elif overwrite and writer_ok:
                            _write_metadata_fallback(
                                metadata=metadata,
                                expected_meta_full=expected_meta_full,
                                rel_file_path=rel_file_path,
                                content=content,
                            )

                        if had_sidecar:
                            regenerated += 1
                        else:
                            generated += 1

                    except Exception as e:
                        failed += 1
                        errors.append(
                            f"Metadata refresh failed for {abs_file_path}: {e}\n"
                            f"{traceback.format_exc()}"
                        )
        else:
            failed += 1
            errors.append(f"Tracked folder does not exist: {folder_path}")

        if os.path.isdir(abs_meta_dir):
            pruned, prune_errors = _prune_stale_sidecars(abs_folder_path, abs_meta_dir)
            removed += pruned
            if prune_errors:
                failed += len(prune_errors)
                errors.extend(prune_errors)

    try:
        _rebuild_global_metadata(tracked_folders)
    except Exception as e:
        failed += 1
        errors.append(f"Error writing global metadata: {str(e)}")

    ok = failed == 0

    summary = (
        f"Metadata registry {summary_verb}: "
        f"tracked_folders={len(tracked_folders)}, "
        f"scanned={scanned}, "
        f"existing={existing}, "
        f"generated={generated}, "
        f"regenerated={regenerated}, "
        f"hash_stamped={hash_stamped}, "
        f"removed={removed}, "
        f"skipped={skipped}, "
        f"failed={failed}"
    )

    if errors:
        summary += "\n\nErrors:\n" + "\n".join(errors[:20])

    return ok, summary


def refresh_registry():
    """
    Refresh metadata registry by regenerating all tracked module metadata files
    and rebuilding global metadata JSON.

    Important:
    - `TrackFolders` is the source of tracked folder configuration.
    - Existing sidecars are overwritten with newly generated metadata.
    - On generate/write failure, existing sidecar files are left in place.
    - Sidecars whose source files no longer exist are deleted before rebuild.
    - Files are scanned because they are inside a tracked folder; do not call
      `is_tracked()` on absolute file directories, since that silently skips files.
    """
    return run_registry_metadata_pass(overwrite=True, summary_verb="refreshed")


if __name__ == "__main__":
    ok, msg = refresh_registry()
    print(ok)
    print(msg)
