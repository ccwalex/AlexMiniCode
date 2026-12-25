use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::Write;
use std::path::{Component, Path, PathBuf};

#[derive(Debug, Deserialize)]
struct WriteRequest {
    path: String,
    content: String,
    project_root: String,
    #[serde(default)]
    content_hash: Option<String>,
}

#[derive(Debug, Serialize)]
struct WriteResponse {
    success: bool,
    message: String,
}

fn resolve_existing_or_parent(path: &Path) -> Result<PathBuf, String> {
    if path.exists() {
        return path
            .canonicalize()
            .map_err(|e| format!("resolve failed: {e}"));
    }
    let file_name = path
        .file_name()
        .ok_or_else(|| "path must include a file name".to_string())?;
    let parent = path
        .parent()
        .ok_or_else(|| "path must include a parent directory".to_string())?;
    fs::create_dir_all(parent).map_err(|e| format!("mkdir failed: {e}"))?;
    let parent = parent
        .canonicalize()
        .map_err(|e| format!("resolve parent failed: {e}"))?;
    Ok(parent.join(file_name))
}

fn resolve_under_root(project_root: &str, rel: &str) -> Result<PathBuf, String> {
    let root = Path::new(project_root)
        .canonicalize()
        .map_err(|e| format!("invalid project_root: {e}"))?;
    let rel_path = Path::new(rel);
    if rel_path.is_absolute() {
        let full = resolve_existing_or_parent(rel_path)?;
        if full != root && !full.starts_with(&root) {
            return Err("path escapes project root".into());
        }
        return Ok(full);
    }
    let mut joined = root.clone();
    for comp in rel_path.components() {
        match comp {
            Component::ParentDir => return Err("path escapes project root".into()),
            Component::Normal(p) => joined.push(p),
            Component::CurDir => {}
            _ => return Err("invalid path component".into()),
        }
    }
    let full = resolve_existing_or_parent(&joined)?;
    if full != root && !full.starts_with(&root) {
        return Err("path escapes project root".into());
    }
    Ok(full)
}

pub fn run(req: Result<Value, String>) -> Result<Value, String> {
    let req: WriteRequest = serde_json::from_value(req?).map_err(|e| format!("bad request: {e}"))?;
    let full = resolve_under_root(&req.project_root, &req.path)?;
    if let Some(parent) = full.parent() {
        fs::create_dir_all(parent).map_err(|e| format!("mkdir failed: {e}"))?;
    }

    let mut tmp = full.as_os_str().to_os_string();
    tmp.push(".tmp");
    let tmp = PathBuf::from(tmp);
    {
        let mut file = File::create(&tmp).map_err(|e| format!("temp create failed: {e}"))?;
        file.write_all(req.content.as_bytes())
            .map_err(|e| format!("write failed: {e}"))?;
        file.sync_all()
            .map_err(|e| format!("fsync failed: {e}"))?;
    }
    fs::rename(&tmp, &full).map_err(|e| format!("replace failed: {e}"))?;

    if let Some(expected) = req.content_hash.as_ref().map(|s| s.trim()).filter(|s| !s.is_empty()) {
        let on_disk = fs::read(&full).map_err(|e| format!("read-back failed: {e}"))?;
        let mut hasher = Sha256::new();
        hasher.update(&on_disk);
        let actual = format!("{:x}", hasher.finalize());
        if actual != *expected {
            return Ok(serde_json::to_value(WriteResponse {
                success: false,
                message: format!("read-back hash mismatch: expected {expected}, got {actual}"),
            })
            .unwrap());
        }
    }

    Ok(serde_json::to_value(WriteResponse {
        success: true,
        message: format!("written to {}", req.path),
    })
    .unwrap())
}