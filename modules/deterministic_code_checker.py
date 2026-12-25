from collections import Counter
import json
import re
import tomllib

MODULE_METADATA = {
    "name": "deterministic_code_checker",
    "type": "function",
    "description": "Deterministic pre-write/pre-edit checks for Python via vendored python_checker.",
    "functions": [
        {
            "name": "deterministic_code_check",
            "inputs": {
                "path": "str project-relative file path",
                "content": "str proposed file content",
            },
            "outputs": "dict with approved, escalate, status, reason, checks, and findings",
        }
    ],
}


def _get_check_source():
    try:
        from python_checker import check_source
        return check_source
    except ImportError as exc:
        raise ImportError(
            "Vendored python_checker failed to load. Install dependencies: "
            "pip install -r requirements.txt"
        ) from exc


def _serialize_findings(result):
    if result is None:
        return []
    findings = getattr(result, "findings", None) or []
    serialized = []
    for finding in findings:
        if hasattr(finding, "to_dict"):
            serialized.append(finding.to_dict())
        elif isinstance(finding, dict):
            serialized.append(finding)
    return serialized


def _finding_key(finding):
    if isinstance(finding, dict):
        return (
            str(finding.get("code", "")),
            str(finding.get("message", "")),
            str(finding.get("rule_id", "")),
        )
    return (str(finding), "", "")


def diff_findings(baseline_findings, current_findings):
    baseline = baseline_findings if isinstance(baseline_findings, list) else []
    current = current_findings if isinstance(current_findings, list) else []

    baseline_counts = Counter(_finding_key(f) for f in baseline)
    seen_counts = Counter()
    new_findings = []

    for finding in current:
        key = _finding_key(finding)
        seen_counts[key] += 1
        if seen_counts[key] > baseline_counts.get(key, 0):
            new_findings.append(finding)

    return new_findings


def _finding_severity(finding):
    if not isinstance(finding, dict):
        return "error"
    severity = finding.get("severity", "error")
    return str(severity).lower()


def classify_new_findings(new_findings):
    has_error = any(_finding_severity(f) == "error" for f in new_findings)
    if has_error:
        return "error"
    return "ok"


def _format_checker_reason(status, findings):
    if not findings:
        return f"checker status: {status}"
    parts = []
    for finding in findings[:5]:
        if isinstance(finding, dict):
            line = finding.get("line", "?")
            code = finding.get("code", "")
            message = finding.get("message", "")
            parts.append(f"line {line} [{code}]: {message}")
        else:
            parts.append(str(finding))
    suffix = ""
    if len(findings) > 5:
        suffix = f" (+{len(findings) - 5} more)"
    return f"checker {status}: " + "; ".join(parts) + suffix


def _reject(status, reason, checks, findings=None, escalate=False):
    return {
        "approved": False,
        "escalate": bool(escalate),
        "status": status,
        "reason": reason,
        "checks": checks,
        "findings": findings or [],
    }


def _approve(status, reason, checks, findings=None, warnings=None):
    out = {
        "approved": True,
        "escalate": False,
        "status": status,
        "reason": reason,
        "checks": checks,
        "findings": findings or [],
    }
    if warnings:
        out["warnings"] = warnings
    return out


def _suffix(path):
    path = str(path or "").lower()
    if "." not in path:
        return ""
    return "." + path.rsplit(".", 1)[-1]


def _bracket_balance_ok(content):
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    in_str = None
    escape = False
    for ch in content:
        if in_str:
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            continue
        if ch in pairs:
            stack.append(pairs[ch])
            continue
        if ch in (")", "]", "}"):
            if not stack or stack[-1] != ch:
                return False
            stack.pop()
    return not stack and in_str is None


def _check_json(path, content):
    checks = ["json_parse"]
    try:
        json.loads(content)
    except json.JSONDecodeError as exc:
        return _reject(
            "error",
            f"Invalid JSON: {exc}",
            checks,
            findings=[
                {
                    "line": getattr(exc, "lineno", 1),
                    "code": "JSON_DECODE",
                    "message": str(exc),
                    "severity": "error",
                }
            ],
        )
    return _approve("ok", "Passed JSON parse.", checks)


def _check_yaml(path, content):
    checks = ["yaml_parse"]
    try:
        import yaml
    except ImportError:
        return _approve(
            "skipped",
            "PyYAML not installed; YAML check skipped.",
            checks,
            warnings=["PyYAML not installed"],
        )
    try:
        yaml.safe_load(content)
    except yaml.YAMLError as exc:
        return _reject(
            "error",
            f"Invalid YAML: {exc}",
            checks,
            findings=[
                {
                    "line": 1,
                    "code": "YAML_DECODE",
                    "message": str(exc),
                    "severity": "error",
                }
            ],
        )
    return _approve("ok", "Passed YAML parse.", checks)


def _check_toml(path, content):
    checks = ["toml_parse"]
    try:
        tomllib.loads(content.encode("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        return _reject(
            "error",
            f"Invalid TOML: {exc}",
            checks,
            findings=[
                {
                    "line": 1,
                    "code": "TOML_DECODE",
                    "message": str(exc),
                    "severity": "error",
                }
            ],
        )
    return _approve("ok", "Passed TOML parse.", checks)


def _check_html(path, content):
    checks = ["html_parse"]
    try:
        from build_html_block_table import BlockHTMLParser
    except ImportError:
        return _approve("skipped", "HTML checker unavailable.", checks)

    lines = content.splitlines()
    parser = BlockHTMLParser(lines)
    try:
        parser.feed(content)
        parser.close()
    except Exception as exc:
        return _reject(
            "error",
            f"Invalid HTML: {exc}",
            checks,
            findings=[
                {
                    "line": 1,
                    "code": "HTML_PARSE",
                    "message": str(exc),
                    "severity": "error",
                }
            ],
        )
    if parser.stack:
        return _reject(
            "error",
            "Unclosed HTML tags.",
            checks,
            findings=[
                {
                    "line": 1,
                    "code": "HTML_UNCLOSED",
                    "message": "unclosed elements remain on stack",
                    "severity": "error",
                }
            ],
        )
    return _approve("ok", "Passed HTML structure check.", checks)


def _check_js_like(path, content):
    checks = ["bracket_balance"]
    if not _bracket_balance_ok(content):
        return _reject(
            "error",
            "Unbalanced brackets or unclosed string literal.",
            checks,
            findings=[
                {
                    "line": 1,
                    "code": "BRACKET_BALANCE",
                    "message": "bracket/string balance failed",
                    "severity": "error",
                }
            ],
        )
    suffix = _suffix(path)
    if suffix in (".tsx", ".jsx"):
        open_tags = len(re.findall(r"<[A-Za-z][A-Za-z0-9]*\b", content))
        close_tags = len(re.findall(r"</[A-Za-z][A-Za-z0-9]*>", content))
        self_close = len(re.findall(r"<[A-Za-z][A-Za-z0-9]*[^>]*/>", content))
        if open_tags > close_tags + self_close + 5:
            return _reject(
                "error",
                "Possible unclosed JSX tags (heuristic).",
                checks,
                findings=[
                    {
                        "line": 1,
                        "code": "JSX_BALANCE",
                        "message": "jsx open/close tag heuristic failed",
                        "severity": "error",
                    }
                ],
            )
    return _approve("ok", "Passed bracket/JSX balance check.", checks)


def _check_non_python(path, content):
    suffix = _suffix(path)
    if suffix == ".json":
        return _check_json(path, content)
    if suffix in (".yaml", ".yml"):
        return _check_yaml(path, content)
    if suffix == ".toml":
        return _check_toml(path, content)
    if suffix in (".html", ".htm"):
        return _check_html(path, content)
    if suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
        return _check_js_like(path, content)
    return _approve("skipped", f"No deterministic checker for {suffix or 'extensionless'} files.", [])


def _check_python(path, content):
    checks = ["python_checker"]
    try:
        check_source = _get_check_source()
    except ImportError as exc:
        return _approve(
            "skipped",
            str(exc),
            checks,
            warnings=[str(exc)],
        )

    result = check_source(content, path=path, ruff=True)
    status = getattr(getattr(result, "status", None), "value", None) or str(
        getattr(result, "status", "ok")
    )
    findings = _serialize_findings(result)

    if status == "error":
        return _reject(
            "error",
            _format_checker_reason(status, findings),
            checks,
            findings=findings,
        )

    if status == "uncovered":
        return _approve(
            "ok",
            "Passed syntax checks; library typing findings are advisory only.",
            checks,
            findings=findings,
            warnings=findings,
        )

    return _approve(
        "ok",
        "Passed python_checker.",
        checks,
        findings=findings,
    )


def deterministic_code_check(path, content):
    if not isinstance(path, str) or not path.strip():
        return _reject("error", "Path must be a non-empty string.", [])

    if not isinstance(content, str) or not content.strip():
        return _reject("error", "Content must be a non-empty string.", [])

    if path.endswith(".py"):
        return _check_python(path, content)
    return _check_non_python(path, content)


def deterministic_code_check_against_baseline(path, content, baseline_findings):
    if not isinstance(path, str) or not path.strip():
        return _reject("error", "Path must be a non-empty string.", [])

    if not isinstance(content, str) or not content.strip():
        return _reject("error", "Content must be a non-empty string.", [])

    if not path.endswith(".py"):
        return deterministic_code_check(path, content)

    checks = ["python_checker"]
    try:
        check_source = _get_check_source()
    except ImportError as exc:
        return _approve(
            "skipped",
            str(exc),
            checks,
            warnings=[str(exc)],
        )

    result = check_source(content, path=path, ruff=True)
    findings = _serialize_findings(result)
    new_findings = diff_findings(baseline_findings or [], findings)
    status = classify_new_findings(new_findings)

    if status == "error":
        return _reject(
            "error",
            _format_checker_reason(status, new_findings),
            checks,
            findings=new_findings,
        )

    uncovered_new = [
        f for f in new_findings if _finding_severity(f) == "uncovered"
    ]
    if uncovered_new:
        if baseline_findings and findings and not new_findings:
            reason = (
                "Passed deterministic content verification "
                "(all findings pre-existing in original source)."
            )
        else:
            reason = (
                "Passed deterministic content verification; "
                "new library typing findings are advisory only."
            )
        return _approve(
            "ok",
            reason,
            checks,
            findings=findings,
            warnings=uncovered_new,
        )

    if baseline_findings and findings and not new_findings:
        reason = (
            "Passed deterministic content verification "
            "(all findings pre-existing in original source)."
        )
    else:
        reason = "Passed python_checker."

    return _approve(
        "ok",
        reason,
        checks,
        findings=findings,
    )