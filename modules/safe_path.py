import os

from cfg import CFG


def safe_path(path):
    """
    Resolve a project-relative path under CFG.PROJECT_ROOT.

    Absolute paths are returned as realpath without containment checks so job
    dirs and explicit absolute targets keep working.
    """
    if not path or not isinstance(path, str):
        raise ValueError("path must be a non-empty string")

    path = path.strip()
    root = os.path.realpath(CFG.PROJECT_ROOT)

    if os.path.isabs(path):
        return os.path.realpath(path)

    full = os.path.realpath(os.path.join(root, path))
    if full != root and not full.startswith(root + os.sep):
        raise ValueError(f"path escapes project root: {path}")
    return full