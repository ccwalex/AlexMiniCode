use serde_json::Value;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

pub fn modules_dir() -> Result<PathBuf, String> {
    if let Ok(p) = std::env::var("GEN2_MODULES") {
        let path = PathBuf::from(p);
        if path.is_dir() {
            return Ok(path);
        }
        return Err(format!("GEN2_MODULES is not a directory: {}", path.display()));
    }

    let exe = std::env::current_exe().map_err(|e| format!("current_exe failed: {e}"))?;
    let exe = exe
        .canonicalize()
        .map_err(|e| format!("canonicalize exe failed: {e}"))?;

    if let Some(agent_root) = agent_root_from_exe(&exe) {
        let modules = agent_root.join("modules");
        if modules.is_dir() {
            return Ok(modules);
        }
    }

  // `cargo run` from agent-core/: cwd-based fallback
    if let Ok(cwd) = std::env::current_dir() {
        let modules = cwd.join("modules");
        if modules.is_dir() {
            return Ok(modules);
        }
        let modules = cwd.parent().map(|p| p.join("modules"));
        if let Some(m) = modules {
            if m.is_dir() {
                return Ok(m);
            }
        }
    }

    Err("could not locate agent modules/ directory (set GEN2_MODULES)".into())
}

fn agent_root_from_exe(exe: &Path) -> Option<PathBuf> {
    let mut it = exe.ancestors();
    it.next()?; // bin dir (release/debug)
    it.next()?; // target
    it.next()?; // agent-core
    it.next().map(|p| p.to_path_buf())
}

fn python_bin() -> String {
    std::env::var("GEN2_PYTHON")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_else(|| "python3".to_string())
}

pub fn invoke_json(stdin_payload: &Value, program: &str) -> Result<Value, String> {
    let modules = modules_dir()?;
    let modules_s = modules.to_string_lossy().replace('\\', "\\\\");

    let mut child = Command::new(python_bin())
        .arg("-c")
        .arg(program.replace("{{MODULES}}", &modules_s))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("failed to spawn python for gen2 bridge: {e}"))?;

    if let Some(mut stdin) = child.stdin.take() {
        let bytes = serde_json::to_vec(stdin_payload)
            .map_err(|e| format!("encode request failed: {e}"))?;
        stdin
            .write_all(&bytes)
            .map_err(|e| format!("write stdin failed: {e}"))?;
    }

    let output = child
        .wait_with_output()
        .map_err(|e| format!("python bridge wait failed: {e}"))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!(
            "python bridge failed (exit {}): {}",
            output.status.code().unwrap_or(-1),
            stderr.trim()
        ));
    }

    let stdout = String::from_utf8(output.stdout)
        .map_err(|e| format!("python bridge stdout not utf-8: {e}"))?;
    let trimmed = stdout.trim();
    if trimmed.is_empty() {
        return Err("python bridge returned empty stdout".into());
    }
    serde_json::from_str(trimmed).map_err(|e| format!("python bridge json parse failed: {e}"))
}

const CHECK_PROGRAM: &str = r#"
import json, sys
sys.path.insert(0, r"{{MODULES}}")
from deterministic_code_checker import deterministic_code_check
req = json.load(sys.stdin)
print(json.dumps(deterministic_code_check(req["path"], req["content"])))
"#;

const BLOCK_TABLE_PROGRAM: &str = r#"
import json, sys
sys.path.insert(0, r"{{MODULES}}")
from build_block_table import build_block_table
req = json.load(sys.stdin)
blocks = build_block_table(
    req["source"],
    req.get("path", ""),
    req.get("code_type"),
    int(req.get("max_depth", 10)),
    int(req.get("min_chunk_lines", 1)),
)
print(json.dumps({"success": True, "blocks": blocks}))
"#;

const APPLY_EDITS_PROGRAM: &str = r#"
import json, sys
sys.path.insert(0, r"{{MODULES}}")
from edit_transaction import edit_transaction
req = json.load(sys.stdin)
out = edit_transaction(
    req["source"],
    req.get("block_table") or req.get("blocks") or [],
    req.get("edit_fns"),
    req.get("ops"),
)
print(json.dumps(out))
"#;

const TICK_PROGRAM: &str = r#"
import json, sys
sys.path.insert(0, r"{{MODULES}}")
from job_store import reconcile_on_startup, tick
req = json.load(sys.stdin)
if req.get("reconcile"):
    print(json.dumps({"reconcile": reconcile_on_startup()}))
else:
    print(json.dumps(tick()))
"#;

pub fn deterministic_check(path: &str, content: &str) -> Result<Value, String> {
    invoke_json(
        &serde_json::json!({"path": path, "content": content}),
        CHECK_PROGRAM,
    )
}

pub fn build_block_table(payload: &Value) -> Result<Value, String> {
    invoke_json(payload, BLOCK_TABLE_PROGRAM)
}

pub fn apply_edits(payload: &Value) -> Result<Value, String> {
    invoke_json(payload, APPLY_EDITS_PROGRAM)
}

pub fn scheduler_tick(reconcile: bool) -> Result<Value, String> {
    invoke_json(&serde_json::json!({"reconcile": reconcile}), TICK_PROGRAM)
}