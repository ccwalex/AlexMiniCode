use crate::python_bridge;
use serde_json::{json, Value};

pub fn run(req: Result<Value, String>) -> Result<Value, String> {
    let payload = req?;
    match python_bridge::build_block_table(&payload) {
        Ok(value) => Ok(value),
        Err(err) => Ok(json!({
            "success": false,
            "error": err,
        })),
    }
}

pub fn apply_edits(req: Result<Value, String>) -> Result<Value, String> {
    let payload = req?;
    match python_bridge::apply_edits(&payload) {
        Ok(value) => Ok(value),
        Err(err) => Ok(json!({
            "success": false,
            "error": err,
        })),
    }
}