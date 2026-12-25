"""
Global per-role LLM configuration for Gen2 agent components.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import contextvars

from cfg import CFG
from safe_path import safe_path

MODULE_METADATA = {
    "name": "model_config",
    "type": "function",
    "description": "Load, save, and resolve global per-role LLM settings (source, model, effort, max_tokens, timeout_seconds).",
    "functions": [
        {
            "name": "get_role_config",
            "inputs": {"role": "str role name"},
            "outputs": "dict with source, model, effort, max_tokens, timeout_seconds",
        },
        {
            "name": "load_model_config",
            "inputs": {},
            "outputs": "dict with roles mapping",
        },
        {
            "name": "save_model_config",
            "inputs": {"config": "dict"},
            "outputs": "dict saved config",
        },
    ],
}

LLM_SOURCES = ("opencode", "cursor")

LEGACY_RELAY_MODELS = {
    "mini",
    "nova",
    "5.3-codex",
    "luna",
    "terra",
    "pro",
    "gemini-3.5-flash",
}

LLM_ROLES = (
    "main_planner",
    "subagent_review",
    "subagent_implement",
    "meta_writer",
    "verifier",
    "local_repair",
    "debug",
    "context_rewriter",
    "discussion",
)

ROLE_LABELS = {
    "main_planner": "Main planner",
    "subagent_review": "Subagent — review",
    "subagent_implement": "Subagent — implement",
    "meta_writer": "Meta writer",
    "verifier": "Verifier",
    "local_repair": "Local repair",
    "debug": "Debug",
    "context_rewriter": "Task rewriter",
    "discussion": "Discussion mode",
}

PARSE_FALLBACK_KINDS = (
    "execution",
    "verifier",
)

PARSE_FALLBACK_LABELS = {
    "execution": "Execution (planner + debug)",
    "verifier": "Verifier",
}

CONFIG_REL_PATH = "agent_memory/model_config.json"
SUBAGENT_ROLES = ("subagent_review", "subagent_implement")

# Wall-clock budget per role. This is the single source of truth: the planner
# no longer picks its own /subagent timeout, and LLM calls read the same value
# instead of a hardcoded per-call constant.
ROLE_TIMEOUT_DEFAULTS = {
    "main_planner": 240,
    "subagent_review": 1200,
    "subagent_implement": 3000,
    "meta_writer": 240,
    "verifier": 240,
    "local_repair": 240,
    "debug": 240,
    "context_rewriter": 240,
    "discussion": 240,
}
MIN_ROLE_TIMEOUT_SECONDS = 10
MAX_ROLE_TIMEOUT_SECONDS = 86400
_role_overrides: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "llm_role_overrides",
    default=None,
)
_job_llm_config: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "job_llm_config",
    default=None,
)


def _config_path() -> Path:
    return Path(safe_path(CONFIG_REL_PATH))


def normalize_llm_source(source) -> str | None:
    value = str(source or "").strip().lower()
    if not value:
        return None
    if value == "relay":
        return "opencode"
    if value in LLM_SOURCES:
        return value
    return None


def normalize_effort(effort) -> str:
    if effort is None:
        effort = getattr(CFG, "DEFAULT_EFFORT", "m")

    value = str(effort).strip().lower()
    if value == "l":
        return "low"
    if value == "m":
        return "medium"
    if value == "h":
        return "high"
    if value in ("low", "medium", "high"):
        return value
    return "medium"


def effort_selector_value(effort) -> str:
    normalized = normalize_effort(effort)
    return {"low": "l", "medium": "m", "high": "h"}[normalized]


def normalize_role_timeout_seconds(value, role: str | None = None) -> int:
    """Normalize a stored per-role timeout setting.

    Stored as an int where `0` means "no deadline" — the LLM call or subagent
    worker runs until it finishes or the user stops it. Missing/invalid values
    fall back to that role's default; positive values are clamped so a typo
    cannot pin a worker for weeks.
    """
    if value is None or value == "" or isinstance(value, bool):
        return int(ROLE_TIMEOUT_DEFAULTS.get(str(role or "").strip(), 0) or 0)
    try:
        seconds = int(float(value))
    except Exception:
        return int(ROLE_TIMEOUT_DEFAULTS.get(str(role or "").strip(), 0) or 0)
    if seconds <= 0:
        return 0
    return max(MIN_ROLE_TIMEOUT_SECONDS, min(seconds, MAX_ROLE_TIMEOUT_SECONDS))


def resolve_role_timeout_seconds(role_cfg, role: str | None = None):
    """Turn a stored role timeout into a usable value: int, or None = unlimited."""
    entry = role_cfg if isinstance(role_cfg, dict) else {}
    seconds = normalize_role_timeout_seconds(entry.get("timeout_seconds"), role)
    return seconds if seconds > 0 else None


def _default_role_config(role: str) -> dict:
    defaults = {
        "source": "opencode",
        "model": getattr(CFG, "DEFAULT_MODEL", "mini"),
        "effort": effort_selector_value(getattr(CFG, "DEFAULT_EFFORT", "m")),
        "max_tokens": int(getattr(CFG, "DEFAULT_MAX_TOKENS", 16384)),
    }

    if role == "meta_writer":
        defaults.update(
            {
                "model": getattr(CFG, "METAWRITER_MODEL", "mini"),
                "effort": effort_selector_value(getattr(CFG, "METAWRITER_EFFORT", "m")),
                "max_tokens": int(getattr(CFG, "METAWRITER_TOKENS", 4096)),
            }
        )
    elif role == "context_rewriter":
        defaults.update(
            {
                "model": getattr(CFG, "BACKGROUND_CONTEXT_MODEL", "mini"),
                "effort": effort_selector_value(getattr(CFG, "BACKGROUND_CONTEXT_EFFORT", "l")),
                "max_tokens": int(getattr(CFG, "BACKGROUND_CONTEXT_MAX_TOKENS", 4096)),
            }
        )
    elif role == "local_repair":
        defaults.update({"max_tokens": 8192})
    elif role == "verifier":
        defaults.update({"effort": "l", "max_tokens": 4096})
    elif role == "discussion":
        defaults.update({"effort": "l"})
    elif role == "subagent_review":
        defaults.update({"effort": "m", "max_tokens": 8192})

    defaults["timeout_seconds"] = int(ROLE_TIMEOUT_DEFAULTS.get(role, 0) or 0)
    return defaults


def _default_parse_fallback(kind: str) -> dict:
    if kind == "verifier":
        return _default_role_config("verifier")
    return _default_role_config("main_planner")


def default_model_config() -> dict:
    return {
        "roles": {role: _default_role_config(role) for role in LLM_ROLES},
        "parse_fallbacks": {
            kind: _default_parse_fallback(kind) for kind in PARSE_FALLBACK_KINDS
        },
    }


def _normalize_role_entry(entry: dict | None, role: str) -> dict:
    from cursor_model_selection import normalize_cursor_params

    base = _default_role_config(role)
    entry = entry if isinstance(entry, dict) else {}

    source = str(entry.get("source") or base["source"]).strip().lower()
    if source == "relay":
        source = "opencode"
    if source not in LLM_SOURCES:
        source = base["source"]

    if isinstance(entry, dict) and "model" in entry and not str(entry.get("model") or "").strip():
        model = ""
    else:
        model = str(entry.get("model") or base["model"]).strip() or base["model"]
    if source == "opencode" and model and model in LEGACY_RELAY_MODELS:
        model = getattr(CFG, "DEFAULT_MODEL", "deepseek-v4-flash")
    effort = effort_selector_value(entry.get("effort") or base["effort"])
    cursor_params = normalize_cursor_params(entry.get("cursor_params"))

    try:
        max_tokens = int(entry.get("max_tokens") if entry.get("max_tokens") is not None else base["max_tokens"])
    except Exception:
        max_tokens = int(base["max_tokens"])

    if max_tokens <= 0:
        max_tokens = int(base["max_tokens"])

    out = {
        "source": source,
        "model": model,
        "effort": effort,
        "max_tokens": max_tokens,
        "timeout_seconds": normalize_role_timeout_seconds(
            entry.get("timeout_seconds"), role
        ),
    }
    # Keep cursor_params regardless of the current source: they are part of the
    # user's saved selection, and dropping them makes a cursor -> opencode ->
    # cursor round trip silently lose the chosen variant.
    if cursor_params:
        out["cursor_params"] = cursor_params
    return out


def normalize_model_config(config: dict | None) -> dict:
    base = default_model_config()
    config = config if isinstance(config, dict) else {}
    roles_in = config.get("roles") if isinstance(config.get("roles"), dict) else {}
    if isinstance(roles_in.get("subagent_explore"), dict) and "subagent_review" not in roles_in:
        roles_in = dict(roles_in)
        roles_in["subagent_review"] = roles_in["subagent_explore"]

    roles_out = {}
    for role in LLM_ROLES:
        roles_out[role] = _normalize_role_entry(roles_in.get(role), role)

    fallbacks_in = (
        config.get("parse_fallbacks")
        if isinstance(config.get("parse_fallbacks"), dict)
        else {}
    )
    fallbacks_out = {}
    for kind in PARSE_FALLBACK_KINDS:
        template_role = "verifier" if kind == "verifier" else "main_planner"
        fallbacks_out[kind] = _normalize_role_entry(
            fallbacks_in.get(kind),
            template_role,
        )

    return {
        "roles": roles_out,
        "parse_fallbacks": fallbacks_out,
    }


def load_model_config() -> dict:
    path = _config_path()
    if not path.exists():
        return default_model_config()

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default_model_config()

    return normalize_model_config(raw)


def save_model_config(config: dict) -> dict:
    normalized = normalize_model_config(config)
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(normalized, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return normalized


def get_parse_fallback(kind: str) -> dict:
    kind = str(kind or "").strip()
    if kind not in PARSE_FALLBACK_KINDS:
        raise ValueError(f"unknown parse fallback kind: {kind}")

    config = load_model_config()
    entry = (config.get("parse_fallbacks") or {}).get(kind) or _default_parse_fallback(kind)
    template_role = "verifier" if kind == "verifier" else "main_planner"
    entry = _normalize_role_entry(entry, template_role)
    entry = deepcopy(entry)
    entry["effort_normalized"] = normalize_effort(entry["effort"])
    return entry


def normalize_role_overrides(overrides: dict | None) -> dict:
    raw = overrides if isinstance(overrides, dict) else {}
    cleaned = {}
    for role, entry in raw.items():
        role_id = str(role or "").strip()
        if role_id not in LLM_ROLES:
            continue
        cleaned[role_id] = _normalize_role_entry(entry, role_id)
    return cleaned


@contextmanager
def role_override_scope(overrides: dict | None):
    token = _role_overrides.set(normalize_role_overrides(overrides) or None)
    try:
        yield
    finally:
        _role_overrides.reset(token)


@contextmanager
def job_llm_config_scope(llm_source=None, model=None, cursor_params=None):
    config = {}
    normalized_source = normalize_llm_source(llm_source)
    if normalized_source:
        config["llm_source"] = normalized_source
    model_text = str(model or "").strip()
    if model_text:
        config["model"] = model_text
    if isinstance(cursor_params, list) and cursor_params:
        config["cursor_params"] = cursor_params
    token = _job_llm_config.set(config or None)
    try:
        yield config
    finally:
        _job_llm_config.reset(token)


def get_job_llm_config() -> dict:
    current = _job_llm_config.get()
    return dict(current) if isinstance(current, dict) else {}


def get_role_config(role: str) -> dict:
    role = str(role or "").strip()
    if role not in LLM_ROLES:
        raise ValueError(f"unknown LLM role: {role}")

    overrides = _role_overrides.get() or {}
    if role in overrides:
        entry = deepcopy(overrides[role])
    else:
        config = load_model_config()
        entry = config.get("roles", {}).get(role) or _default_role_config(role)
        entry = _normalize_role_entry(entry, role)
        entry = deepcopy(entry)
    entry["effort_normalized"] = normalize_effort(entry["effort"])
    return entry


def role_config_summary() -> dict:
    from cursor_model_selection import model_selection_label, normalize_cursor_params

    config = load_model_config()
    out = {}
    for role in LLM_ROLES:
        entry = config["roles"][role]
        model_label = entry["model"]
        if entry.get("source") == "cursor":
            model_label = model_selection_label(entry["model"], entry.get("cursor_params"))
        out[role] = {
            **entry,
            "label": ROLE_LABELS.get(role, role),
            "effort_label": normalize_effort(entry["effort"]),
            "model_label": model_label,
            "timeout_label": (
                f"{entry['timeout_seconds']}s"
                if int(entry.get("timeout_seconds") or 0) > 0
                else "no limit"
            ),
        }
    return out


def parse_fallback_summary() -> dict:
    from cursor_model_selection import model_selection_label

    config = load_model_config()
    out = {}
    for kind in PARSE_FALLBACK_KINDS:
        entry = config["parse_fallbacks"][kind]
        model_label = entry["model"]
        if entry.get("source") == "cursor":
            model_label = model_selection_label(entry["model"], entry.get("cursor_params"))
        out[kind] = {
            **entry,
            "label": PARSE_FALLBACK_LABELS.get(kind, kind),
            "effort_label": normalize_effort(entry["effort"]),
            "model_label": model_label,
        }
    return out


if __name__ == "__main__":
    cfg = default_model_config()
    assert set(cfg["roles"]) == set(LLM_ROLES)
    assert set(cfg["parse_fallbacks"]) == set(PARSE_FALLBACK_KINDS)
    assert get_role_config("main_planner")["source"] == "opencode"
    with role_override_scope({"subagent_review": {"model": "override-model", "source": "cursor"}}):
        overridden = get_role_config("subagent_review")
        assert overridden["model"] == "override-model"
        assert overridden["source"] == "cursor"
    assert get_role_config("subagent_review")["model"] != "override-model"
    assert get_parse_fallback("execution")["model"]
    assert normalize_llm_source("opencode") == "opencode"
    assert normalize_llm_source("relay") == "opencode"
    assert normalize_llm_source("") is None
    with job_llm_config_scope(llm_source="opencode", model="job-model"):
        job_cfg = get_job_llm_config()
        assert job_cfg["llm_source"] == "opencode"
        assert job_cfg["model"] == "job-model"
    assert get_job_llm_config() == {}
    saved = save_model_config(cfg)
    assert saved["roles"]["debug"]["model"] == "deepseek-v4-flash"
    empty_model = save_model_config(
        {
            "roles": {
                **saved["roles"],
                "debug": {**saved["roles"]["debug"], "model": ""},
            }
        }
    )
    assert empty_model["roles"]["debug"]["model"] == ""
    # Per-role timeouts live in Model Config: 0 means unlimited, never a hidden constant.
    assert saved["roles"]["subagent_review"]["timeout_seconds"] == 1200
    assert resolve_role_timeout_seconds(saved["roles"]["subagent_review"], "subagent_review") == 1200
    unlimited = save_model_config(
        {
            "roles": {
                **saved["roles"],
                "subagent_review": {**saved["roles"]["subagent_review"], "timeout_seconds": 0},
            }
        }
    )
    assert unlimited["roles"]["subagent_review"]["timeout_seconds"] == 0
    assert resolve_role_timeout_seconds(unlimited["roles"]["subagent_review"], "subagent_review") is None
    clamped = normalize_role_timeout_seconds(5, "subagent_review")
    assert clamped == MIN_ROLE_TIMEOUT_SECONDS
    save_model_config(saved)
    print("MODEL_CONFIG SELF TEST PASSED")
