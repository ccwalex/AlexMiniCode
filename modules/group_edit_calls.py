MODULE_METADATA = {
    "name": "group_edit_calls",
    "type": "function",
    "description": "Group /edit calls by file path.",
    "functions": [
        {
            "name": "group_edit_calls",
            "inputs": {
                "api_calls": "list[dict]"
            },
            "outputs": "dict"
        }
    ]
}

def group_edit_calls(api_calls):
    grouped = {}
    for call in api_calls:
        if call.get("url") != "/edit":
            continue

        payload = call.get("payload", {})
        path = payload.get("path")
        edit_fn = payload.get("edit_fn")
        edit_fns = payload.get("edit_fns")
        ops = payload.get("ops")

        if not path:
            raise ValueError("Edit call missing payload.path")

        has_fn = bool(edit_fn) or (
            isinstance(edit_fns, list) and any(isinstance(fn, str) and fn.strip() for fn in edit_fns)
        )
        has_ops = isinstance(ops, list) and len(ops) > 0

        if not has_fn and not has_ops:
            raise ValueError(
                f"Edit call for {path} missing payload.edit_fn, edit_fns, or ops"
            )

        entry = grouped.setdefault(path, {"edit_fns": [], "ops": []})

        if isinstance(edit_fns, list):
            entry["edit_fns"].extend(edit_fns)
        if isinstance(edit_fn, str) and edit_fn.strip():
            entry["edit_fns"].append(edit_fn)
        if isinstance(ops, list):
            entry["ops"].extend(ops)

    return grouped