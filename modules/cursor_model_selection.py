"""
Helpers for Cursor SDK model ids and per-model parameter selections.
"""

from __future__ import annotations

import json

MODULE_METADATA = {
    "name": "cursor_model_selection",
    "type": "function",
    "description": "Parse and normalize Cursor model ids with optional per-model params.",
    "functions": [
        {
            "name": "normalize_cursor_params",
            "inputs": {"params": "list | None"},
            "outputs": "list[dict[str, str]]",
        },
        {
            "name": "parse_model_selection",
            "inputs": {"model": "str | dict | None", "cursor_params": "list | None"},
            "outputs": "dict with id and params",
        },
    ],
}


CURSOR_FAST_PARAM_ID = "fast"
CURSOR_FAST_DISABLED_VALUE = "false"

# Cursor models declare their reasoning knob under one of these ids; the id
# differs per model (composer uses "thinking", others "effort"/"reasoning").
EFFORT_PARAM_IDS = ("reasoning_effort", "reasoning", "effort", "thinking")

# Cursor's spellings of each normalized effort level, most specific first.
EFFORT_VALUE_ALIASES = {
    "low": ("low",),
    "medium": ("medium",),
    "high": ("high",),
}
EFFORT_VALUE_ALIASES_EXTRA = {
    "xhigh": ("xhigh", "extra-high"),
    "max": ("max",),
    "off": ("none", "off"),
}

_CURSOR_CATALOG_CACHE: dict | None = None


def normalize_cursor_params(params) -> list[dict[str, str]]:
    out = []
    if not isinstance(params, list):
        return out

    for item in params:
        if not isinstance(item, dict):
            continue
        param_id = str(item.get("id") or "").strip()
        value = str(item.get("value") if item.get("value") is not None else "").strip()
        if param_id:
            out.append({"id": param_id, "value": value})
    return out


def _param_id(item: dict) -> str:
    return str((item or {}).get("id") or "").strip().lower()


def _param_definitions(model_item):
    params = getattr(model_item, "parameters", None)
    if params is None and isinstance(model_item, dict):
        params = model_item.get("parameters")
    return params or ()


def _param_definition_id(param) -> str:
    if isinstance(param, dict):
        return str(param.get("id") or "").strip()
    return str(getattr(param, "id", "") or "").strip()


def _param_definition_values(param) -> list[str]:
    if isinstance(param, dict):
        values = param.get("values")
    else:
        values = getattr(param, "values", None)
    out = []
    for value in values or ():
        if isinstance(value, dict):
            raw = value.get("value")
        else:
            raw = getattr(value, "value", value)
        if raw is not None and str(raw).strip():
            out.append(str(raw).strip())
    return out


def load_cursor_model_catalog() -> dict:
    """Return {model_id: catalog item} from Cursor.models.list(), or {} on failure."""
    global _CURSOR_CATALOG_CACHE
    if _CURSOR_CATALOG_CACHE is not None:
        return _CURSOR_CATALOG_CACHE

    catalog: dict = {}
    try:
        from cursor_sdk import Cursor

        raw = Cursor.models.list()
        items = raw.get("models") if isinstance(raw, dict) else raw
        for item in items or ():
            if isinstance(item, dict):
                model_id = str(item.get("id") or "").strip()
            else:
                model_id = str(getattr(item, "id", "") or "").strip()
            if model_id:
                catalog[model_id] = item
    except Exception:
        catalog = {}

    _CURSOR_CATALOG_CACHE = catalog
    return catalog


def reset_cursor_model_catalog() -> None:
    global _CURSOR_CATALOG_CACHE
    _CURSOR_CATALOG_CACHE = None


def resolve_cursor_effort_params(model_id: str, effort, catalog=None) -> list[dict[str, str]]:
    """
    Map a normalized effort level onto the model's own reasoning parameter.

    Returns [] when the model is not in the catalog or takes no matching value,
    so callers never send a parameter the account's model does not declare.
    """
    level = str(effort or "").strip().lower()
    if not level:
        return []

    aliases = EFFORT_VALUE_ALIASES.get(level) or EFFORT_VALUE_ALIASES_EXTRA.get(level) or ()
    if not aliases:
        return []

    model_id = str(model_id or "").strip()
    if not model_id:
        return []

    catalog = load_cursor_model_catalog() if catalog is None else catalog
    item = catalog.get(model_id)
    if item is None:
        return []

    for param in _param_definitions(item):
        param_id = _param_definition_id(param)
        if param_id.lower() not in EFFORT_PARAM_IDS:
            continue
        values = _param_definition_values(param)
        for alias in aliases:
            for value in values:
                if value.lower() == alias:
                    return [{"id": param_id, "value": value}]
    return []


def apply_cursor_runtime_params(model_id: str, cursor_params=None, effort=None) -> list[dict[str, str]]:
    """
    Normalize Cursor params for Gen2 runtime calls.

    Strip any fast=true selection and force fast=false for Composer, Grok,
    and all other Cursor models. When `effort` is given, add the model's own
    reasoning parameter unless the caller already supplied one.
    """
    model_id = str(model_id or "").strip()
    params = [
        item
        for item in normalize_cursor_params(cursor_params)
        if _param_id(item) != CURSOR_FAST_PARAM_ID
    ]

    has_effort = any(_param_id(item) in EFFORT_PARAM_IDS for item in params)
    if effort and not has_effort:
        params.extend(resolve_cursor_effort_params(model_id, effort))

    params.append({"id": CURSOR_FAST_PARAM_ID, "value": CURSOR_FAST_DISABLED_VALUE})
    return params


def build_cursor_model_value(model_id: str, cursor_params=None, effort=None):
    """
    Build a Cursor SDK model value with runtime params applied.

    Always returns a ModelSelection when runtime params are present.
    """
    model_id = str(model_id or "").strip() or "auto"
    params = apply_cursor_runtime_params(model_id, cursor_params, effort)

    if not params:
        return model_id

    try:
        from cursor_sdk import ModelParameterValue, ModelSelection
    except ImportError as exc:
        raise RuntimeError(
            "cursor-sdk is not installed. Install with: pip install cursor-sdk"
        ) from exc

    return ModelSelection(
        id=model_id,
        params=[ModelParameterValue(id=item["id"], value=item["value"]) for item in params],
    )


def parse_model_selection(model=None, cursor_params=None) -> dict:
    """
    Return a normalized Cursor model selection.

    Accepts:
    - plain model id string
    - JSON object string: {"id": "...", "params": [...]}
    - dict with id/params
    """
    params = normalize_cursor_params(cursor_params)
    model_id = ""

    if isinstance(model, dict):
        model_id = str(model.get("id") or model.get("model") or "").strip()
        if not params:
            params = normalize_cursor_params(model.get("params"))
    else:
        raw = str(model or "").strip()
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                model_id = str(parsed.get("id") or parsed.get("model") or "").strip()
                if not params:
                    params = normalize_cursor_params(parsed.get("params"))
            else:
                model_id = raw
        else:
            model_id = raw

    if not model_id:
        model_id = "auto"

    return {
        "id": model_id,
        "params": params,
    }


def model_selection_label(model_id: str, params: list[dict[str, str]] | None = None) -> str:
    model_id = str(model_id or "").strip() or "auto"
    params = normalize_cursor_params(params)
    if not params:
        return model_id

    bits = []
    for item in params:
        param_id = item.get("id") or ""
        value = item.get("value") or ""
        if param_id and value:
            bits.append(f"{param_id}={value}")
        elif param_id:
            bits.append(param_id)

    suffix = ", ".join(bits)
    return f"{model_id} ({suffix})" if suffix else model_id


def selections_equal(left: dict, right: dict) -> bool:
    left_id = str((left or {}).get("id") or "").strip()
    right_id = str((right or {}).get("id") or "").strip()
    return left_id == right_id and normalize_cursor_params((left or {}).get("params")) == normalize_cursor_params(
        (right or {}).get("params")
    )


if __name__ == "__main__":
    assert parse_model_selection("composer-2.5") == {
        "id": "composer-2.5",
        "params": [],
    }
    assert apply_cursor_runtime_params(
        "composer-2.5",
        [{"id": "fast", "value": "true"}],
    ) == [{"id": "fast", "value": "false"}]
    assert apply_cursor_runtime_params("grok-4.5") == [{"id": "fast", "value": "false"}]

    fake_catalog = {
        "composer-2.5": {
            "id": "composer-2.5",
            "parameters": [
                {
                    "id": "thinking",
                    "values": [{"value": "low"}, {"value": "high"}],
                }
            ],
        },
        "grok-4.5": {
            "id": "grok-4.5",
            "parameters": [
                {"id": "reasoning_effort", "values": [{"value": "low"}, {"value": "medium"}]}
            ],
        },
    }
    assert resolve_cursor_effort_params("composer-2.5", "high", catalog=fake_catalog) == [
        {"id": "thinking", "value": "high"}
    ]
    assert resolve_cursor_effort_params("grok-4.5", "medium", catalog=fake_catalog) == [
        {"id": "reasoning_effort", "value": "medium"}
    ]
    # Unknown model, or a level the model does not declare, must not emit a param.
    assert resolve_cursor_effort_params("unknown-model", "high", catalog=fake_catalog) == []
    assert resolve_cursor_effort_params("grok-4.5", "high", catalog=fake_catalog) == []

    # Runtime params append the resolved effort before the forced fast=false.
    _CURSOR_CATALOG_CACHE = fake_catalog
    try:
        assert apply_cursor_runtime_params("composer-2.5", None, "high") == [
            {"id": "thinking", "value": "high"},
            {"id": "fast", "value": "false"},
        ]
        # An explicitly supplied reasoning param wins over the effort argument.
        assert apply_cursor_runtime_params(
            "composer-2.5",
            [{"id": "thinking", "value": "low"}],
            "high",
        ) == [
            {"id": "thinking", "value": "low"},
            {"id": "fast", "value": "false"},
        ]
    finally:
        reset_cursor_model_catalog()

    assert parse_model_selection(
        '{"id":"composer-2.5","params":[{"id":"fast","value":"true"}]}'
    ) == {
        "id": "composer-2.5",
        "params": [{"id": "fast", "value": "true"}],
    }
    assert model_selection_label("composer-2.5", [{"id": "fast", "value": "true"}]) == "composer-2.5 (fast=true)"
    print("CURSOR_MODEL_SELECTION SELF TEST PASSED")
