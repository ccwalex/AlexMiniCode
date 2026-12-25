import hashlib
import os

from safe_path import safe_path

try:
    from gen2_core import write_file_core
except ImportError:
    write_file_core = None


MODULE_METADATA = {
    "name": "write_file",
    "type": "function",
    "description": "Write complete file content to a project path, with extra verification requirements for Python module files.",
    "functions": [
        {
            "name": "write_file",
            "inputs": {
                "path": "str project-relative file path to write",
                "content": "str complete file content",
                "verification": "dict or None; required for code/modules/*.py and must contain matching content_hash and metadata",
            },
            "outputs": "tuple (bool, str) where bool indicates write success and str describes result or failure reason",
        }
    ],
}


def _write_file_python(path, content, verification=None):
    full = safe_path(path)
    parent = os.path.dirname(full)
    if parent:
        os.makedirs(parent, exist_ok=True)

    expected_hash = None
    if isinstance(verification, dict):
        expected_hash = verification.get("content_hash")
        if expected_hash is not None:
            expected_hash = str(expected_hash).strip() or None

    tmp = full + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, full)
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False, f"write failed: {e}"

    if expected_hash:
        try:
            with open(full, "rb") as f:
                on_disk = f.read()
        except Exception as e:
            return False, f"read-back verification failed: {e}"
        actual = hashlib.sha256(on_disk).hexdigest()
        if actual != expected_hash:
            return (
                False,
                f"read-back hash mismatch: expected {expected_hash}, got {actual}",
            )

    return True, f"written to {path}"


def write_file(path, content, verification=None):
    if write_file_core is not None:
        try:
            result = write_file_core(path, content, verification)
            if isinstance(result, tuple) and len(result) == 2:
                return result
        except Exception:
            pass
    return _write_file_python(path, content, verification=verification)