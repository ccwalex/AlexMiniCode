import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "modules"))

from code_edit_core import CodeEdit
from build_block_table import build_block_table
from build_python_block_table import build_python_block_table


def _py_blocks(source):
    return build_python_block_table(source, "t.py", max_depth=10, min_chunk_lines=0)
from edit_transaction import edit_transaction
from verify_edit import verify_edit
from deterministic_code_checker import diff_findings
from unittest.mock import patch


def test_replace_lines_and_leaf_replace_guard():
    source = (
        "def m():\n"
        "    x = 1\n"
        "    y = 2\n"
        "    z = 3\n"
        "    a = 4\n"
        "    b = 5\n"
        "    c = 6\n"
        "    d = 7\n"
        "    e = 8\n"
        "    return x\n"
    )
    blocks = _py_blocks(source)
    code = CodeEdit(source, blocks)

    meth = next(b for b in blocks if b.get("name") == "m")
    line = meth["end_line"] - 1
    code.replace_lines(meth["id"], line, line, "    return 99\n")
    out = code.reconstruct()
    assert "return 99" in out

    parent_source = (
        "def a():\n"
        + "".join(f"    v{i} = {i}\n" for i in range(12))
        + "    return v0\n"
    )

    nested_source = parent_source + (
        "\ndef b():\n"
        + "".join(f"    u{i} = {i}\n" for i in range(12))
        + "    return u0\n"
    )
    nested_blocks = _py_blocks(nested_source)
    mod_block = next(b for b in nested_blocks if b.get("type") == "module")
    try:
        code2 = CodeEdit(nested_source, nested_blocks)
        code2.replace(mod_block["id"], "pass\n")
        assert False, "replace on module with children should fail"
    except ValueError as exc:
        msg = str(exc)
        assert "child block" in msg or "not allowed" in msg


def test_ops_payload_no_exec():
    source = "def f():\n" + "".join(f"    v{i} = {i}\n" for i in range(12)) + "    return 1\n"
    blocks = _py_blocks(source)
    fn_block = next(b for b in blocks if b.get("name") == "f")
    ops = [
        {
            "op": "replace_text",
            "block": fn_block["id"],
            "old": "return 1",
            "new": "return 2",
            "all": True,
        }
    ]
    res = edit_transaction(source, blocks, edit_fns=[], ops=ops)
    assert res["success"], res
    assert "return 2" in res["reconstructed_source"]


def test_replace_text_not_found_hint():
    source = "def f():\n" + "".join(f"    v{i} = {i}\n" for i in range(12)) + "    x = 1\n"
    blocks = _py_blocks(source)
    fn_block = next(b for b in blocks if b.get("name") == "f")
    code = CodeEdit(source, blocks)
    code.replace_text(fn_block["id"], "    x = 2", "    x = 3", all=True)
    try:
        code.reconstruct()
        assert False, "expected replace_text failure"
    except ValueError as exc:
        msg = str(exc)
        assert "replace_lines" in msg
        assert "file line" in msg


def test_innermost_block_line_error():
    source = "def f():\n" + "".join(f"    v{i} = {i}\n" for i in range(12)) + "    return 1\n"
    blocks = _py_blocks(source)
    mod = next(b for b in blocks if b.get("type") == "module")
    fn_block = next(b for b in blocks if b.get("name") == "f")
    code = CodeEdit(source, blocks)
    try:
        code.replace_lines(mod["id"], fn_block["start_line"], fn_block["end_line"], "")
        assert False, "expected innermost block error"
    except ValueError as exc:
        assert "child block" in str(exc)


def test_multiset_diff():
    key = {"code": "X", "message": "m", "rule_id": "r", "severity": "uncovered"}
    base = [key]
    cur = [key, key]
    assert len(diff_findings(base, cur)) == 1


def test_symbol_loss_guard():
    original = "def foo():\n    return 1\n\ndef bar():\n    return 2\n"
    removed = "def foo():\n    return 1\n"
    res = verify_edit("x.py", original, removed, mutation_log=[], use_llm=False)
    assert res["approved"] is False
    assert "bar" in res["reason"]


if __name__ == "__main__":
    test_replace_lines_and_leaf_replace_guard()
    test_ops_payload_no_exec()
    test_replace_text_not_found_hint()
    test_innermost_block_line_error()
    test_multiset_diff()
    test_symbol_loss_guard()
    print("EDIT MECHANISM TESTS PASSED")