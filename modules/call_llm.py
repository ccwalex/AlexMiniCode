from cfg import CFG

MODULE_METADATA = {
    "name": "call_llm",
    "type": "function",
    "description": "Call LLM via OpenCode Go or Cursor SDK using global per-role configuration, with model-specific fallback chains on transient Cursor failures.",
    "functions": [
        {
            "name": "call_llm",
            "inputs": {
                "messages": "list[dict[str, str]]",
                "max_tokens": "int",
                "thinking": "str",
                "provider": "str | None",
                "model": "str | None",
                "gemini_config": "dict | None",
                "timeout": "int | None"
            },
            "outputs": "dict",
            "description": "OpenCode-only LLM call kept for backward compatibility."
        },
        {
            "name": "call_llm_role",
            "inputs": {
                "role": "str configured role name",
                "messages": "list[dict[str, str]]",
                "max_tokens": "int | None",
                "thinking": "str | None",
                "model": "str | None",
                "source": "str | None",
                "provider": "str | None",
                "timeout": "int | None",
                "cursor_params": "list | None Cursor model selection parameters",
                "session_id": "str | None OpenCode session id override",
            },
            "outputs": "dict",
            "description": "Dispatch LLM call using saved role configuration."
        }
    ]
}


def call_llm(
    messages: list[dict[str, str]],
    max_tokens: int,
    thinking: str,
    provider: str | None,
    model: str | None,
    gemini_config: dict | None,
    timeout: int | None
) -> dict:
    from call_llm_opencode import call_llm_opencode

    return call_llm_opencode(
        messages=messages,
        model=model,
        thinking=thinking,
        max_tokens=max_tokens,
        timeout=timeout,
    )


def _role_timeout(role: str, timeout=None):
    if timeout is not None:
        return timeout

    # Model Config is the source of truth: a per-role timeout_seconds of 0 means
    # "no deadline" and must not silently fall back to a hardcoded constant.
    try:
        from model_config import get_role_config, resolve_role_timeout_seconds

        role_cfg = get_role_config(role)
        if "timeout_seconds" in role_cfg:
            return resolve_role_timeout_seconds(role_cfg, role)
    except Exception:
        pass

    timeout_key = {
        "main_planner": "planner_call",
        "debug": "debug_call",
        "context_rewriter": "background_context_call",
        "discussion": "discussion_call",
        "verifier": "verifier_call",
        "meta_writer": "planner_call",
        "local_repair": "planner_call",
    }.get(role, "planner_call")
    return CFG.get_timeout(timeout_key, 240)


def _emit_llm_routing(role: str, result: dict):
    if not isinstance(result, dict):
        return
    try:
        from job_progress import emit_llm_routing

        emit_llm_routing(
            role=role,
            llm_source=result.get("llm_source") or result.get("source"),
            llm_model=result.get("llm_model") or result.get("model"),
            transport=result.get("transport"),
            endpoint_path=result.get("endpoint_path"),
            primary_transport=result.get("primary_transport"),
            transport_source=result.get("transport_source"),
            transport_fallback_used=result.get("transport_fallback_used"),
            fallback_used=result.get("fallback_used"),
            fallback_from=result.get("fallback_from"),
        )
    except Exception as exc:
        # Routing telemetry must never break a job, but a silent failure hides
        # a broken progress feed; log once per exception type.
        print(f"[LLM Routing] progress event failed for role={role}: {exc}", flush=True)


def _call_llm_attempt(
    *,
    source: str,
    model,
    messages,
    max_tokens,
    thinking,
    provider=None,
    timeout=None,
    gemini_config=None,
    cursor_params=None,
    session_id=None,
):
    from call_llm_cursor import call_llm_cursor
    from call_llm_opencode import call_llm_opencode
    from model_registry import normalize_model_name

    source = str(source or "opencode").strip().lower()

    if source == "cursor":
        return call_llm_cursor(
            messages=messages,
            model=model,
            thinking=thinking,
            max_tokens=max_tokens,
            timeout=timeout,
            cursor_params=cursor_params,
        )

    resolved_model = normalize_model_name(model)
    return call_llm_opencode(
        messages=messages,
        model=resolved_model,
        thinking=thinking,
        max_tokens=max_tokens,
        timeout=timeout,
        session_id=session_id,
    )


def call_llm_role(
    role: str,
    messages: list[dict[str, str]],
    max_tokens=None,
    thinking=None,
    model=None,
    source=None,
    provider=None,
    timeout=None,
    gemini_config=None,
    cursor_params=None,
    session_id=None,
):
    from model_config import get_role_config, normalize_effort
    from llm_fallback import build_fallback_chain, format_fallback_attempt, is_retryable_llm_error
    from cursor_model_selection import normalize_cursor_params

    cfg = get_role_config(role)

    source = str(source or cfg.get("source") or "opencode").strip().lower()
    model = model if model is not None else cfg.get("model")
    thinking = thinking if thinking is not None else normalize_effort(cfg.get("effort"))
    max_tokens = int(max_tokens if max_tokens is not None else cfg.get("max_tokens") or 8192)
    timeout = _role_timeout(role, timeout)
    if cursor_params is None:
        cursor_params = normalize_cursor_params(cfg.get("cursor_params"))
    else:
        cursor_params = normalize_cursor_params(cursor_params)
    # cursor_params are retained in Model Config across source switches; they
    # only mean anything to the Cursor backend.
    if source != "cursor":
        cursor_params = []

    chain = build_fallback_chain(source, model, cursor_params=cursor_params)
    errors = []

    for index, attempt in enumerate(chain):
        attempt_source = attempt["source"]
        attempt_model = attempt["model"]
        attempt_params = normalize_cursor_params(attempt.get("cursor_params"))
        label = format_fallback_attempt(attempt)

        try:
            result = _call_llm_attempt(
                source=attempt_source,
                model=attempt_model,
                messages=messages,
                max_tokens=max_tokens,
                thinking=thinking,
                provider=provider,
                timeout=timeout,
                gemini_config=gemini_config,
                cursor_params=attempt_params,
                session_id=session_id,
            )
        except Exception as exc:
            errors.append(f"{label}: {exc}")
            has_next = index < len(chain) - 1
            if has_next and is_retryable_llm_error(exc):
                print(
                    f"[LLM Fallback] {label} failed with retryable error; "
                    f"trying {format_fallback_attempt(chain[index + 1])}"
                )
                continue
            if has_next:
                print(
                    f"[LLM Fallback] {label} failed with non-retryable error; "
                    "not trying further fallbacks"
                )
            raise

        if index > 0:
            print(f"[LLM Fallback] succeeded with {label}")

        if isinstance(result, dict):
            result = dict(result)
            result["llm_source"] = attempt_source
            result["llm_model"] = attempt_model
            if attempt_params:
                result["cursor_params"] = attempt_params
            if index > 0:
                result["fallback_used"] = True
                result["fallback_from"] = format_fallback_attempt(chain[0])
            else:
                result["fallback_used"] = False

            _emit_llm_routing(role, result)

        return result

    if errors:
        raise RuntimeError("all LLM fallback attempts failed: " + " | ".join(errors))

    raise RuntimeError("no LLM fallback attempts were made")
