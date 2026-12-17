from code_edit_core import CodeEdit
from run_edit_fn import run_edit_fn
from apply_declarative_edit_ops import apply_declarative_edit_op, validate_edit_op

MODULE_METADATA = {
    "name": "edit_transaction",
    "type": "function",
    "description": "Run declarative ops and/or edit functions sequentially over a CodeEdit instance and return reconstructed source.",
    "functions": [
        {
            "name": "edit_transaction",
            "inputs": {
                "source": "str",
                "block_table": "list[dict]",
                "edit_fns": "list[str]",
                "ops": "list[dict] | None",
            },
            "outputs": "dict",
        }
    ],
}


def _format_errors(errors):
    parts = []

    for entry in errors:
        if isinstance(entry, dict):
            op_index = entry.get("op_index")
            fn_index = entry.get("fn_index")
            block_id = entry.get("block_id")
            error_line = entry.get("error_line")
            message = entry.get("error", "")

            prefix = []
            if op_index is not None:
                prefix.append(f"op[{op_index}]")
            if fn_index is not None:
                prefix.append(f"edit_fn[{fn_index}]")
            if block_id:
                prefix.append(f"block={block_id}")
            if error_line is not None:
                prefix.append(f"edit_fn line {error_line}")

            label = " ".join(prefix)
            parts.append(f"{label}: {message}" if label else str(message))
        else:
            parts.append(str(entry))

    return "; ".join(parts)


def edit_transaction(source, block_table, edit_fns=None, ops=None):
    edit_fns = list(edit_fns or [])
    ops = list(ops or [])

    code = CodeEdit(source, block_table)
    errors = []

    for op_index, op in enumerate(ops):
        try:
            validate_edit_op(op, index=op_index)
            apply_declarative_edit_op(code, op)
        except Exception as e:
            errors.append(
                {
                    "op_index": op_index,
                    "block_id": op.get("block") if isinstance(op, dict) else None,
                    "error": str(e),
                }
            )
            return {
                "success": False,
                "original_source": source,
                "reconstructed_source": None,
                "mutation_log": code.mutation_log,
                "errors": errors,
                "error": _format_errors(errors),
            }

    for fn_index, fn_str in enumerate(edit_fns):
        try:
            res = run_edit_fn(code, fn_str)
        except Exception as e:
            errors.append(
                {
                    "fn_index": fn_index,
                    "error": str(e),
                }
            )
            return {
                "success": False,
                "original_source": source,
                "reconstructed_source": None,
                "mutation_log": code.mutation_log,
                "errors": errors,
                "error": _format_errors(errors),
            }

        if not res.get("success", False):
            error_msg = res.get("error", "Unknown error during edit function")
            errors.append(
                {
                    "fn_index": fn_index,
                    "error": error_msg,
                    "error_line": res.get("error_line"),
                }
            )
            return {
                "success": False,
                "original_source": source,
                "reconstructed_source": None,
                "mutation_log": code.mutation_log,
                "errors": errors,
                "error": _format_errors(errors),
            }

        code = res.get("code")
        if code is None:
            errors.append(
                {
                    "fn_index": fn_index,
                    "error": "Edit function did not return 'code'",
                }
            )
            return {
                "success": False,
                "original_source": source,
                "reconstructed_source": None,
                "mutation_log": code.mutation_log if code else [],
                "errors": errors,
                "error": _format_errors(errors),
            }

    try:
        reconstructed = code.reconstruct()
        return {
            "success": True,
            "original_source": source,
            "reconstructed_source": reconstructed,
            "mutation_log": code.mutation_log,
            "errors": errors,
        }
    except Exception as e:
        errors.append({"error": f"Reconstruction failed: {str(e)}"})
        return {
            "success": False,
            "original_source": source,
            "reconstructed_source": None,
            "mutation_log": code.mutation_log,
            "errors": errors,
            "error": _format_errors(errors),
        }