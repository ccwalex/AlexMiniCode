MODULE_METADATA = {
    "name": "run_edit_fn",
    "type": "function",
    "description": "Execute a constrained Python edit function against a CodeEdit-like object.",
    "functions": [
        {
            "name": "run_edit_fn",
            "inputs": {
                "code": "object",
                "edit_fn": "str"
            },
            "outputs": "dict"
        }
    ]
}

import collections
import json
import math
import re
import traceback


def run_edit_fn(code, edit_fn):
    allowed_builtins = {
        "len": len,
        "range": range,
        "str": str,
        "int": int,
        "float": float,
        "bool": bool,
        "list": list,
        "dict": dict,
        "set": set,
        "tuple": tuple,
        "frozenset": frozenset,
        "enumerate": enumerate,
        "zip": zip,
        "min": min,
        "max": max,
        "sum": sum,
        "sorted": sorted,
        "isinstance": isinstance,
        "print": print,
        "chr": chr,
        "ord": ord,
        "abs": abs,
        "round": round,
        "divmod": divmod,
        "any": any,
        "all": all,
        "repr": repr,
        "format": format,
        "hash": hash,
        "id": id,
        "Exception": Exception,
        "ValueError": ValueError,
        "TypeError": TypeError,
        "KeyError": KeyError,
        "IndexError": IndexError,
    }

    global_env = {
        "__builtins__": allowed_builtins,
        "re": re,
        "json": json,
        "math": math,
        "collections": collections,
        "OrderedDict": collections.OrderedDict,
        "defaultdict": collections.defaultdict,
        "Counter": collections.Counter,
    }
    local_env = {}

    try:
        compiled = compile(edit_fn, "<edit_fn>", "exec")
        exec(compiled, global_env, local_env)
        if "edit" not in local_env or not callable(local_env["edit"]):
            return {
                "success": False,
                "code": code,
                "error": "Function 'edit(code)' not defined in edit_fn.",
                "error_line": None,
            }

        result = local_env["edit"](code)
        final_code = result if result is not None else code
        return {"success": True, "code": final_code, "error": None, "error_line": None}
    except Exception as e:
        error_line = None
        for frame in traceback.extract_tb(e.__traceback__):
            if frame.filename == "<edit_fn>":
                error_line = frame.lineno
                break

        message = str(e)
        if error_line is not None:
            message = f"edit_fn line {error_line}: {type(e).__name__}: {message}"

        return {
            "success": False,
            "code": code,
            "error": message,
            "error_line": error_line,
        }