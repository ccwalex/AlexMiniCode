MODULE_METADATA = {
    "name": "apply_declarative_edit_ops",
    "type": "function",
    "description": "Apply declarative /edit ops payloads to a CodeEdit instance.",
    "functions": [
        {
            "name": "apply_declarative_edit_op",
            "inputs": {"code": "CodeEdit", "op": "dict"},
            "outputs": "None",
        },
        {
            "name": "validate_edit_op",
            "inputs": {"op": "dict", "index": "int"},
            "outputs": "None",
        },
        {
            "name": "ALLOWED_EDIT_OPS",
            "inputs": {},
            "outputs": "set",
        },
    ],
}

ALLOWED_EDIT_OPS = {
    "replace_text",
    "replace_lines",
    "delete_lines",
    "insert_before",
    "insert_after",
    "append_inside",
    "delete",
}


def validate_edit_op(op, index=0):
    if not isinstance(op, dict):
        raise ValueError(f"call {index} /edit ops[{index}] must be an object")

    op_name = op.get("op")
    if not isinstance(op_name, str) or op_name not in ALLOWED_EDIT_OPS:
        allowed = ", ".join(sorted(ALLOWED_EDIT_OPS))
        raise ValueError(
            f"call {index} /edit ops[{index}].op must be one of: {allowed}"
        )

    block_id = op.get("block")
    if not isinstance(block_id, str) or not block_id.strip():
        raise ValueError(f"call {index} /edit ops[{index}].block must be a non-empty string")

    if op_name in ("replace_lines", "delete_lines"):
        for field in ("start", "end"):
            value = op.get(field)
            if not isinstance(value, int):
                raise ValueError(
                    f"call {index} /edit ops[{index}] requires int {field} "
                    f"for op {op_name}"
                )

    if op_name == "replace_text":
        if not isinstance(op.get("old"), str) or not op.get("old"):
            raise ValueError(f"call {index} /edit ops[{index}] requires non-empty old")
        if "new" not in op:
            raise ValueError(f"call {index} /edit ops[{index}] requires new")

    if op_name == "replace_lines" and "text" not in op:
        raise ValueError(f"call {index} /edit ops[{index}] requires text for replace_lines")


def apply_declarative_edit_op(code, op):
    validate_edit_op(op, index=0)

    op_name = op["op"]
    block_id = op["block"]

    if op_name == "replace_text":
        code.replace_text(
            block_id,
            op["old"],
            op.get("new", ""),
            all=bool(op.get("all", True)),
        )
    elif op_name == "replace_lines":
        code.replace_lines(
            block_id,
            int(op["start"]),
            int(op["end"]),
            op.get("text", ""),
        )
    elif op_name == "delete_lines":
        code.delete_lines(block_id, int(op["start"]), int(op["end"]))
    elif op_name == "insert_before":
        code.insert_before(block_id, op.get("text", ""))
    elif op_name == "insert_after":
        code.insert_after(block_id, op.get("text", ""))
    elif op_name == "append_inside":
        code.append_inside(block_id, op.get("text", ""))
    elif op_name == "delete":
        code.delete(block_id)
    else:
        raise ValueError(f"Unsupported edit op: {op_name}")