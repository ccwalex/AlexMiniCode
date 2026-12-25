use crate::python_bridge;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::Path;

#[derive(Debug, Deserialize)]
struct CheckRequest {
    path: String,
    content: String,
}

#[derive(Debug, Serialize)]
struct Finding {
    line: u32,
    code: String,
    message: String,
    severity: String,
}

#[derive(Debug, Serialize)]
struct CheckResponse {
    approved: bool,
    status: String,
    reason: String,
    escalate: bool,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    checks: Vec<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    findings: Vec<Finding>,
    #[serde(skip_serializing_if = "Option::is_none")]
    warnings: Option<Vec<Value>>,
}

fn suffix(path: &str) -> String {
    let path = path.to_lowercase();
    if let Some((_, ext)) = path.rsplit_once('.') {
        if !ext.is_empty() && !path.ends_with('.') {
            return format!(".{ext}");
        }
    }
    String::new()
}

fn reject(
    status: &str,
    reason: impl Into<String>,
    checks: Vec<String>,
    findings: Vec<Finding>,
) -> Value {
    serde_json::to_value(CheckResponse {
        approved: false,
        status: status.into(),
        reason: reason.into(),
        escalate: false,
        checks,
        findings,
        warnings: None,
    })
    .unwrap()
}

fn approve(
    status: &str,
    reason: impl Into<String>,
    checks: Vec<String>,
    warnings: Option<Vec<Value>>,
) -> Value {
    serde_json::to_value(CheckResponse {
        approved: true,
        status: status.into(),
        reason: reason.into(),
        escalate: false,
        checks,
        findings: vec![],
        warnings,
    })
    .unwrap()
}

fn validate_inputs(path: &str, content: &str) -> Option<Value> {
    if path.trim().is_empty() {
        return Some(reject(
            "error",
            "Path must be a non-empty string.",
            vec![],
            vec![],
        ));
    }
    if content.trim().is_empty() {
        return Some(reject(
            "error",
            "Content must be a non-empty string.",
            vec![],
            vec![],
        ));
    }
    None
}

fn bracket_balance_ok(content: &str) -> bool {
    let pairs = [('(', ')'), ('[', ']'), ('{', '}')];
    let mut stack: Vec<char> = Vec::new();
    let mut in_str: Option<char> = None;
    let mut escape = false;

    for ch in content.chars() {
        if let Some(q) = in_str {
            if escape {
                escape = false;
                continue;
            }
            if ch == '\\' {
                escape = true;
                continue;
            }
            if ch == q {
                in_str = None;
            }
            continue;
        }
        if matches!(ch, '\'' | '"' | '`') {
            in_str = Some(ch);
            continue;
        }
        if let Some((_, close)) = pairs.iter().find(|(open, _)| *open == ch) {
            stack.push(*close);
            continue;
        }
        if matches!(ch, ')' | ']' | '}') {
            if stack.pop() != Some(ch) {
                return false;
            }
        }
    }
    in_str.is_none() && stack.is_empty()
}

fn check_json(_path: &str, content: &str) -> Value {
    let checks = vec!["json_parse".into()];
    match serde_json::from_str::<Value>(content) {
        Ok(_) => approve("ok", "Passed JSON parse.", checks, None),
        Err(e) => reject(
            "error",
            format!("Invalid JSON: {e}"),
            checks,
            vec![Finding {
                line: e.line().max(1) as u32,
                code: "JSON_DECODE".into(),
                message: e.to_string(),
                severity: "error".into(),
            }],
        ),
    }
}

fn check_yaml(_path: &str, content: &str) -> Value {
    let checks = vec!["yaml_parse".into()];
    match serde_yaml::from_str::<Value>(content) {
        Ok(_) => approve("ok", "Passed YAML parse.", checks, None),
        Err(e) => reject(
            "error",
            format!("Invalid YAML: {e}"),
            checks,
            vec![Finding {
                line: 1,
                code: "YAML_DECODE".into(),
                message: e.to_string(),
                severity: "error".into(),
            }],
        ),
    }
}

fn check_toml(_path: &str, content: &str) -> Value {
    let checks = vec!["toml_parse".into()];
    match toml::from_str::<toml::Table>(content) {
        Ok(_) => approve("ok", "Passed TOML parse.", checks, None),
        Err(e) => reject(
            "error",
            format!("Invalid TOML: {e}"),
            checks,
            vec![Finding {
                line: 1,
                code: "TOML_DECODE".into(),
                message: e.to_string(),
                severity: "error".into(),
            }],
        ),
    }
}

fn check_html(_path: &str, content: &str) -> Value {
    let checks = vec!["html_parse".into()];
    let void_tags = [
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
        "source", "track", "wbr",
    ];
    let tag_re = Regex::new(r"(?i)<\s*(/?)\s*([a-zA-Z][a-zA-Z0-9]*)\b[^>]*?(/?)\s*>")
        .unwrap();
    let mut stack: Vec<String> = Vec::new();

    for cap in tag_re.captures_iter(content) {
        let closing = cap.get(1).map(|m| !m.as_str().is_empty()).unwrap_or(false);
        let tag = cap.get(2).map(|m| m.as_str().to_ascii_lowercase()).unwrap_or_default();
        let self_close = cap.get(3).map(|m| !m.as_str().is_empty()).unwrap_or(false)
            || cap
                .get(0)
                .map(|m| m.as_str().trim_end_matches('>').ends_with('/'))
                .unwrap_or(false);

        if void_tags.contains(&tag.as_str()) || self_close {
            continue;
        }
        if closing {
            if stack.pop().as_deref() != Some(tag.as_str()) {
                return reject(
                    "error",
                    format!("Invalid HTML: mismatched closing tag </{tag}>"),
                    checks.clone(),
                    vec![Finding {
                        line: 1,
                        code: "HTML_PARSE".into(),
                        message: format!("mismatched closing tag </{tag}>"),
                        severity: "error".into(),
                    }],
                );
            }
        } else {
            stack.push(tag);
        }
    }

    if !stack.is_empty() {
        return reject(
            "error",
            "Unclosed HTML tags.",
            checks,
            vec![Finding {
                line: 1,
                code: "HTML_UNCLOSED".into(),
                message: "unclosed elements remain on stack".into(),
                severity: "error".into(),
            }],
        );
    }

    approve("ok", "Passed HTML structure check.", checks, None)
}

fn check_js_like(path: &str, content: &str) -> Value {
    let checks = vec!["bracket_balance".into()];
    if !bracket_balance_ok(content) {
        return reject(
            "error",
            "Unbalanced brackets or unclosed string literal.",
            checks,
            vec![Finding {
                line: 1,
                code: "BRACKET_BALANCE".into(),
                message: "bracket/string balance failed".into(),
                severity: "error".into(),
            }],
        );
    }

    let suf = suffix(path);
    if suf == ".tsx" || suf == ".jsx" {
        let open_re = Regex::new(r"<[A-Za-z][A-Za-z0-9]*\b").unwrap();
        let close_re = Regex::new(r"</[A-Za-z][A-Za-z0-9]*>").unwrap();
        let self_re = Regex::new(r"<[A-Za-z][A-Za-z0-9]*[^>]*/>").unwrap();
        let open_tags = open_re.find_iter(content).count();
        let close_tags = close_re.find_iter(content).count();
        let self_close = self_re.find_iter(content).count();
        if open_tags > close_tags + self_close + 5 {
            return reject(
                "error",
                "Possible unclosed JSX tags (heuristic).",
                checks,
                vec![Finding {
                    line: 1,
                    code: "JSX_BALANCE".into(),
                    message: "jsx open/close tag heuristic failed".into(),
                    severity: "error".into(),
                }],
            );
        }
    }

    approve("ok", "Passed bracket/JSX balance check.", checks, None)
}

fn rust_check(path: &str, content: &str) -> Value {
    if path.ends_with(".py") {
        return approve(
            "skipped",
            "Python checker requires GEN2_PYTHON and agent modules; unavailable in Rust-only fallback.",
            vec!["python_checker".into()],
            Some(vec![json!("Python checker unavailable in Rust-only fallback")]),
        );
    }

    match suffix(path).as_str() {
        ".json" => check_json(path, content),
        ".yaml" | ".yml" => check_yaml(path, content),
        ".toml" => check_toml(path, content),
        ".html" | ".htm" => check_html(path, content),
        ".ts" | ".tsx" | ".js" | ".jsx" | ".mjs" | ".cjs" => check_js_like(path, content),
        ext => approve(
            "skipped",
            format!(
                "No deterministic checker for {} files.",
                if ext.is_empty() { "extensionless" } else { ext }
            ),
            vec![],
            None,
        ),
    }
}

pub fn run(req: Result<Value, String>) -> Result<Value, String> {
    let req: CheckRequest = serde_json::from_value(req?).map_err(|e| format!("bad request: {e}"))?;
    if let Some(resp) = validate_inputs(&req.path, &req.content) {
        return Ok(resp);
    }

    if let Ok(py) = python_bridge::deterministic_check(&req.path, &req.content) {
        return Ok(py);
    }

    Ok(rust_check(&req.path, &req.content))
}

#[derive(Debug, Deserialize)]
struct VerifyRequest {
    path: String,
    content: String,
    #[serde(default)]
    baseline_findings: Option<Value>,
}

pub fn verify(req: Result<Value, String>) -> Result<Value, String> {
    let req: VerifyRequest =
        serde_json::from_value(req?).map_err(|e| format!("bad request: {e}"))?;
    if let Some(resp) = validate_inputs(&req.path, &req.content) {
        return Ok(resp);
    }

    if Path::new(&req.path).extension().and_then(|s| s.to_str()) == Some("py") {
        if let Ok(py) = python_bridge::invoke_json(
            &serde_json::json!({
                "path": req.path,
                "content": req.content,
                "baseline_findings": req.baseline_findings,
            }),
            VERIFY_BASELINE_PROGRAM,
        ) {
            return Ok(py);
        }
    }

    run(Ok(serde_json::json!({
        "path": req.path,
        "content": req.content,
    })))
}

const VERIFY_BASELINE_PROGRAM: &str = r#"
import json, sys
sys.path.insert(0, r"{{MODULES}}")
from deterministic_code_checker import deterministic_code_check_against_baseline
req = json.load(sys.stdin)
print(json.dumps(deterministic_code_check_against_baseline(
    req["path"],
    req["content"],
    req.get("baseline_findings"),
)))
"#;