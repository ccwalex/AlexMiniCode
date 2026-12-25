"""
Cursor SDK chat-only LLM calls for Gen2 agent roles.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from cfg import CFG
from cursor_model_selection import (
    apply_cursor_runtime_params,
    build_cursor_model_value,
    normalize_cursor_params,
    parse_model_selection,
)
from model_config import normalize_effort

MODULE_METADATA = {
    "name": "call_llm_cursor",
    "type": "function",
    "description": "Call Cursor SDK in isolated text-only mode (no built-in tools) and return relay-compatible response dict.",
    "functions": [
        {
            "name": "call_llm_cursor",
            "inputs": {
                "messages": "list[dict[str, str]]",
                "model": "str Cursor model id",
                "thinking": "str effort level",
                "max_tokens": "int",
                "timeout": "int | None",
            },
            "outputs": "dict with content/text fields",
        },
        {
            "name": "cursor_sdk_status",
            "inputs": {},
            "outputs": "dict with installed, version, api_key_set, and capability flags",
        },
        {
            "name": "probe_cursor_conversation",
            "inputs": {
                "model": "str Cursor model id",
                "thinking": "str effort level",
                "cursor_params": "list | None",
            },
            "outputs": "dict reporting bootstrap and resume/continue success",
        },
    ],
}

_AGENT_HANDLES: dict[str, Any] = {}
_AGENT_HANDLES_LOCK = threading.Lock()
_CURSOR_CLIENT: Any = None
_CURSOR_CLIENT_WORKSPACE: str | None = None
_CURSOR_CLIENT_LOCK = threading.Lock()


def _planning_cwd() -> str:
    root = str(getattr(CFG, "PROJECT_ROOT", "") or "").strip()
    if root:
        return os.path.abspath(root)
    return os.path.abspath(".")


def _get_cursor_client():
    """Reuse a workspace-scoped local bridge so Agent.resume finds the same agent."""
    global _CURSOR_CLIENT, _CURSOR_CLIENT_WORKSPACE

    workspace = _planning_cwd()
    with _CURSOR_CLIENT_LOCK:
        if _CURSOR_CLIENT is not None and _CURSOR_CLIENT_WORKSPACE == workspace:
            return _CURSOR_CLIENT

        try:
            from cursor_sdk import CursorClient
        except ImportError:
            return None

        launcher = getattr(CursorClient, "launch_bridge", None)
        if not callable(launcher):
            return None

        try:
            launched = launcher(workspace=workspace)
        except TypeError:
            launched = launcher()
        except Exception as exc:
            print(f"[Cursor] launch_bridge failed: {exc}; using default client")
            return None

        client = launched.__enter__() if hasattr(launched, "__enter__") else launched
        _CURSOR_CLIENT = client
        _CURSOR_CLIENT_WORKSPACE = workspace
        return client


def close_cursor_client() -> None:
    """Release the cached bridge client, if one was launched."""
    global _CURSOR_CLIENT, _CURSOR_CLIENT_WORKSPACE

    with _CURSOR_CLIENT_LOCK:
        client, _CURSOR_CLIENT, _CURSOR_CLIENT_WORKSPACE = _CURSOR_CLIENT, None, None

    exit_fn = getattr(client, "__exit__", None)
    if callable(exit_fn):
        try:
            exit_fn(None, None, None)
        except Exception:
            pass


def forget_cached_agent_handle(agent_id) -> None:
    """Drop the in-process handle without closing so the next call can Agent.resume."""
    with _AGENT_HANDLES_LOCK:
        _AGENT_HANDLES.pop(str(agent_id or "").strip(), None)


def _messages_to_prompt(messages) -> str:
    parts = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user").strip() or "user"
        content = str(item.get("content") or "")
        parts.append(f"<{role}>\n{content}\n</{role}>")
    return "\n\n".join(parts).strip()


def _extract_cursor_text(result) -> str:
    if result is None:
        return ""

    if isinstance(result, str):
        return result

    for attr in ("result", "text", "output", "content"):
        value = getattr(result, attr, None)
        if isinstance(value, str) and value.strip():
            return value

    if isinstance(result, dict):
        for key in ("result", "text", "output", "content"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value

    return str(result)


def _is_cursor_param_error(exc: Exception) -> bool:
    """
    True only for genuine model-parameter rejections.

    Deliberately narrow: a bare "fast" substring also appears in transient
    capacity messages ("... try again fast"), and treating those as param
    errors would retry identical payloads instead of letting llm_fallback
    move to the next model.
    """
    text = str(exc or "").lower()
    if not text:
        return False

    needles = (
        "invalid parameters for registry model",
        "invalid parameter",
        "unknown parameter",
        "unsupported parameter",
        "parameter not supported",
        "invalid model param",
        "model param",
    )
    return any(needle in text for needle in needles)


def _cursor_model_attempts(model_id: str, cursor_params=None, effort=None):
    runtime_params = apply_cursor_runtime_params(model_id, cursor_params, effort)
    stripped_params = [
        item
        for item in normalize_cursor_params(cursor_params)
        if str(item.get("id") or "").strip().lower() != "fast"
    ]

    attempts = []
    seen = set()

    for params in (runtime_params, stripped_params, []):
        key = tuple((item.get("id"), item.get("value")) for item in params)
        if key in seen:
            continue
        seen.add(key)
        attempts.append(params)

    return attempts


def _build_cursor_model(model, cursor_params=None, *, force_params=None, effort=None):
    selection = parse_model_selection(model, cursor_params)
    model_id = selection["id"]

    if force_params is not None:
        params = normalize_cursor_params(force_params)
        if not params:
            return model_id, []

        try:
            from cursor_sdk import ModelParameterValue, ModelSelection
        except ImportError as exc:
            raise RuntimeError(
                "cursor-sdk is not installed. Install with: pip install cursor-sdk"
            ) from exc

        return (
            ModelSelection(
                id=model_id,
                params=[
                    ModelParameterValue(id=item["id"], value=item["value"])
                    for item in params
                ],
            ),
            params,
        )

    params = apply_cursor_runtime_params(model_id, selection.get("params"), effort)
    return build_cursor_model_value(model_id, selection.get("params"), effort), params


def _cursor_api_key() -> str:
    api_key = os.environ.get("CURSOR_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("CURSOR_API_KEY environment variable is not set")
    return api_key


def _build_agent_options(model_value, api_key, cwd=None):
    from cursor_sdk import AgentOptions, LocalAgentOptions

    local_opts = LocalAgentOptions(
        cwd=cwd or _planning_cwd(),
        setting_sources=[],
    )

    # tools=[] is text-only: Gen2 parses /subagent tool calls from the reply.
    # Older cursor-sdk releases do not accept `tools`, so only pass it when the
    # installed AgentOptions declares it; otherwise the agent keeps its default
    # toolset rather than failing every call.
    kwargs = {
        "api_key": api_key,
        "model": model_value,
        "local": local_opts,
    }
    if _supports_kwarg(AgentOptions, "tools"):
        kwargs["tools"] = []
    return AgentOptions(**kwargs)


_SUPPORT_CACHE: dict[str, bool] = {}


def _supports_kwarg(target, name: str) -> bool:
    """True when target's signature accepts `name`; unknown targets assume yes."""
    key = f"{getattr(target, '__module__', '')}.{getattr(target, '__qualname__', target)}.{name}"
    if key in _SUPPORT_CACHE:
        return _SUPPORT_CACHE[key]

    import inspect

    try:
        signature = inspect.signature(target)
    except (TypeError, ValueError):
        _SUPPORT_CACHE[key] = True
        return True

    parameters = signature.parameters
    supported = name in parameters or any(
        item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values()
    )
    _SUPPORT_CACHE[key] = supported
    return supported


def _invoke_agent(factory, *args, **kwargs):
    client = _get_cursor_client()
    if client is not None and _supports_kwarg(factory, "client"):
        kwargs.setdefault("client", client)
    try:
        return factory(*args, **kwargs)
    except TypeError:
        kwargs.pop("client", None)
        return factory(*args, **kwargs)


def _create_cursor_agent(options):
    from cursor_sdk import Agent

    # Older releases take the options object positionally instead of keywords.
    if _supports_kwarg(Agent.create, "model"):
        return _invoke_agent(
            Agent.create,
            api_key=options.api_key,
            model=options.model,
            local=options.local,
            **({"tools": []} if _supports_kwarg(Agent.create, "tools") else {}),
        )
    return _invoke_agent(Agent.create, options)


def _resume_cursor_agent(agent_id, options):
    from cursor_sdk import Agent

    return _invoke_agent(Agent.resume, agent_id, options)


def _run_cursor_prompt(prompt, model_value, api_key, cwd):
    from cursor_sdk import Agent

    options = _build_agent_options(model_value, api_key, cwd)
    return _invoke_agent(Agent.prompt, prompt, options)


def _cursor_response_dict(text: str, model_id: str, used_params, *, agent_id=None) -> dict:
    payload = {
        "content": text,
        "source": "cursor",
        "model": model_id,
        "cursor_params": used_params,
    }
    if agent_id:
        payload["agent_id"] = agent_id
    return payload


def _send_agent_message(agent, message: str):
    run = agent.send(message)
    result = run.wait()
    if getattr(result, "status", None) == "error":
        raise RuntimeError(f"Cursor SDK run failed: {_extract_cursor_text(result)}")
    text = _extract_cursor_text(result)
    if not text.strip():
        text = _extract_cursor_text(getattr(run, "result", None))
    return text


def _resolve_cursor_model(model, cursor_params=None, *, force_params=None, effort=None):
    selection = parse_model_selection(model, cursor_params)
    model_id = selection["id"]
    model_value, used_params = _build_cursor_model(
        model_id,
        selection.get("params"),
        force_params=force_params,
        effort=effort,
    )
    return model_id, model_value, used_params


def _run_with_model_param_attempts(model, cursor_params, runner, effort=None):
    selection = parse_model_selection(model, cursor_params)
    model_id = selection["id"]
    errors = []

    for params in _cursor_model_attempts(model_id, selection.get("params"), effort):
        try:
            return runner(model_id, params)
        except Exception as exc:
            errors.append(f"params={params or 'none'}: {exc}")
            if params and _is_cursor_param_error(exc):
                continue
            raise

    raise RuntimeError(
        "Cursor SDK run failed for all model parameter attempts: "
        + " | ".join(errors)
    )


def _register_agent_handle(agent) -> str:
    agent_id = str(getattr(agent, "agent_id", "") or getattr(agent, "agentId", "") or "").strip()
    if not agent_id:
        raise RuntimeError("Cursor SDK agent did not return an agent id")
    with _AGENT_HANDLES_LOCK:
        _AGENT_HANDLES[agent_id] = agent
    return agent_id


def _get_cached_agent(agent_id: str):
    with _AGENT_HANDLES_LOCK:
        return _AGENT_HANDLES.get(str(agent_id or "").strip())


def _close_agent_handle(agent_id: str) -> None:
    agent_id = str(agent_id or "").strip()
    if not agent_id:
        return
    with _AGENT_HANDLES_LOCK:
        agent = _AGENT_HANDLES.pop(agent_id, None)
    if agent is None:
        return
    close = getattr(agent, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _get_or_resume_agent(agent_id: str, model_value, api_key, cwd):
    agent = _get_cached_agent(agent_id)
    if agent is not None:
        return agent

    options = _build_agent_options(model_value, api_key, cwd)
    agent = _resume_cursor_agent(agent_id, options)
    _register_agent_handle(agent)
    return agent


def bootstrap_cursor_conversation(
    messages,
    model,
    thinking="medium",
    max_tokens=8192,
    timeout=None,
    cursor_params=None,
):
    # The Cursor SDK exposes no per-run output-token cap or call timeout, so
    # max_tokens/timeout are accepted for interface parity and ignored.
    del max_tokens, timeout
    effort = normalize_effort(thinking)

    prompt = _messages_to_prompt(messages)
    if not prompt:
        raise ValueError("messages must contain at least one non-empty prompt")

    api_key = _cursor_api_key()
    cwd = _planning_cwd()

    def _bootstrap(model_id, params):
        resolved_id, model_value, used_params = _resolve_cursor_model(
            model_id,
            cursor_params,
            force_params=params,
            effort=effort,
        )

        options = _build_agent_options(model_value, api_key, cwd)
        agent = _create_cursor_agent(options)
        agent_id = _register_agent_handle(agent)
        text = _send_agent_message(agent, prompt)
        return _cursor_response_dict(text, resolved_id, used_params, agent_id=agent_id)

    return _run_with_model_param_attempts(model, cursor_params, _bootstrap, effort=effort)


def continue_cursor_conversation(
    agent_id,
    message,
    model,
    thinking="medium",
    max_tokens=8192,
    timeout=None,
    cursor_params=None,
):
    del max_tokens, timeout
    effort = normalize_effort(thinking)

    agent_id = str(agent_id or "").strip()
    message = str(message or "").strip()
    if not agent_id:
        raise ValueError("agent_id is required")
    if not message:
        raise ValueError("message must be non-empty")

    api_key = _cursor_api_key()
    cwd = _planning_cwd()

    def _continue(model_id, params):
        resolved_id, model_value, used_params = _resolve_cursor_model(
            model_id,
            cursor_params,
            force_params=params,
            effort=effort,
        )
        agent = _get_or_resume_agent(agent_id, model_value, api_key, cwd)
        text = _send_agent_message(agent, message)
        return _cursor_response_dict(text, resolved_id, used_params, agent_id=agent_id)

    return _run_with_model_param_attempts(model, cursor_params, _continue, effort=effort)


def close_cursor_conversation(agent_id) -> None:
    _close_agent_handle(agent_id)


def call_llm_cursor(
    messages,
    model,
    thinking="medium",
    max_tokens=8192,
    timeout=None,
    cursor_params=None,
):
    api_key = os.environ.get("CURSOR_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("CURSOR_API_KEY environment variable is not set")

    prompt = _messages_to_prompt(messages)
    if not prompt:
        raise ValueError("messages must contain at least one non-empty prompt")

    cwd = _planning_cwd()
    selection = parse_model_selection(model, cursor_params)
    model_id = selection["id"]
    effort = normalize_effort(thinking)

    result = None
    used_params = apply_cursor_runtime_params(model_id, selection.get("params"), effort)
    errors = []

    for params in _cursor_model_attempts(model_id, selection.get("params"), effort):
        try:
            model_value, used_params = _build_cursor_model(
                model_id,
                selection.get("params"),
                force_params=params,
                effort=effort,
            )
            result = _run_cursor_prompt(prompt, model_value, api_key, cwd)
            break
        except Exception as exc:
            errors.append(f"params={params or 'none'}: {exc}")
            if params and _is_cursor_param_error(exc):
                continue
            raise

    if result is None:
        raise RuntimeError(
            "Cursor SDK run failed for all model parameter attempts: "
            + " | ".join(errors)
        )

    if getattr(result, "status", None) == "error":
        raise RuntimeError(f"Cursor SDK run failed: {_extract_cursor_text(result)}")

    text = _extract_cursor_text(result)
    return {
        "content": text,
        "source": "cursor",
        "model": model_id,
        "cursor_params": used_params,
        "effort": effort,
        "effort_applied": _effort_was_applied(model_id, used_params),
    }


def _effort_was_applied(model_id: str, used_params) -> bool:
    """True when a reasoning parameter for the model actually reached the SDK."""
    from cursor_model_selection import EFFORT_PARAM_IDS

    for item in normalize_cursor_params(used_params):
        if str(item.get("id") or "").strip().lower() in EFFORT_PARAM_IDS:
            return True
    return False


def cursor_sdk_status() -> dict:
    """Describe the installed cursor-sdk without performing a model call."""
    status = {
        "installed": False,
        "version": "",
        "error": "",
        "api_key_set": bool(os.environ.get("CURSOR_API_KEY", "").strip()),
        "bridge_available": False,
        "tools_option": False,
        "client_kwarg": False,
    }
    try:
        import cursor_sdk
    except Exception as exc:
        status["error"] = f"cursor-sdk is not importable: {exc}"
        return status

    status["installed"] = True
    status["version"] = str(getattr(cursor_sdk, "__version__", "") or "")
    status["bridge_available"] = callable(getattr(getattr(cursor_sdk, "CursorClient", None), "launch_bridge", None))
    agent_options = getattr(cursor_sdk, "AgentOptions", None)
    agent = getattr(cursor_sdk, "Agent", None)
    if agent_options is not None:
        status["tools_option"] = _supports_kwarg(agent_options, "tools")
    if agent is not None:
        status["client_kwarg"] = _supports_kwarg(agent.create, "client")
    return status


def probe_cursor_conversation(model, thinking="medium", cursor_params=None) -> dict:
    """Exercise create -> send -> resume -> send once and report each step."""
    result = {
        "model": str(model or ""),
        "bootstrap_ok": False,
        "bootstrap_error": "",
        "continue_ok": False,
        "continue_error": "",
        "agent_id": "",
    }
    try:
        boot = bootstrap_cursor_conversation(
            [{"role": "user", "content": "Reply with the single word: ok"}],
            model=model,
            thinking=thinking,
            cursor_params=cursor_params,
        )
    except Exception as exc:
        result["bootstrap_error"] = str(exc)
        return result

    result["bootstrap_ok"] = True
    agent_id = str((boot or {}).get("agent_id") or "").strip()
    result["agent_id"] = agent_id
    if not agent_id:
        result["continue_error"] = "bootstrap returned no agent id"
        return result

    # Drop the in-process handle so the continue path must Agent.resume, which
    # is the case that fails on a machine with a version-skewed SDK.
    forget_cached_agent_handle(agent_id)
    try:
        cont = continue_cursor_conversation(
            agent_id,
            "Reply with the single word: ok",
            model=model,
            thinking=thinking,
            cursor_params=cursor_params,
        )
    except Exception as exc:
        result["continue_error"] = str(exc)
        return result

    result["continue_ok"] = True
    result["continue_agent_id"] = str((cont or {}).get("agent_id") or "")
    return result


if __name__ == "__main__":
    assert _messages_to_prompt(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    ).startswith("<system>")
    assert apply_cursor_runtime_params(
        "composer-2.5",
        [{"id": "fast", "value": "true"}],
    ) == [{"id": "fast", "value": "false"}]
    attempts = _cursor_model_attempts(
        "grok-4.5",
        [{"id": "fast", "value": "true"}],
    )
    assert attempts[0] == [{"id": "fast", "value": "false"}]
    assert attempts[-1] == []
    assert _supports_kwarg(lambda **kwargs: None, "anything") is True
    assert _supports_kwarg(lambda a, b=1: None, "b") is True
    assert _supports_kwarg(lambda a, b=1: None, "tools") is False
    status = cursor_sdk_status()
    assert status["installed"] is False or status["version"] is not None
    print("CALL_LLM_CURSOR SELF TEST PASSED")
