mod block_table;
mod check;
mod python_bridge;
mod shell_trim;
mod write_file;

use clap::{Parser, Subcommand};
use serde_json::Value;
use std::io::{self, Read};

#[derive(Parser)]
#[command(name = "gen2-core", about = "Gen2 deterministic core sidecar")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    #[command(name = "write-file")]
    WriteFile,
    Check,
    #[command(name = "block-table")]
    BlockTable,
    #[command(name = "apply-edits")]
    ApplyEdits,
    Verify,
    #[command(name = "trim-shell")]
    TrimShell,
    Serve,
}

fn read_stdin_json() -> Result<Value, String> {
    let mut buf = String::new();
    io::stdin()
        .read_to_string(&mut buf)
        .map_err(|e| format!("stdin read failed: {e}"))?;
    serde_json::from_str(&buf).map_err(|e| format!("stdin json parse failed: {e}"))
}

fn main() {
    let cli = Cli::parse();
    let result = match cli.command {
        Commands::WriteFile => write_file::run(read_stdin_json()),
        Commands::Check => check::run(read_stdin_json()),
        Commands::BlockTable => block_table::run(read_stdin_json()),
        Commands::ApplyEdits => block_table::apply_edits(read_stdin_json()),
        Commands::Verify => check::verify(read_stdin_json()),
        Commands::TrimShell => shell_trim::run(read_stdin_json()),
        Commands::Serve => scheduler::run(read_stdin_json()),
    };

    match result {
        Ok(value) => {
            println!("{}", serde_json::to_string(&value).unwrap_or_else(|_| "{}".into()));
        }
        Err(err) => {
            eprintln!("{err}");
            let payload = serde_json::json!({"success": false, "error": err});
            println!("{}", payload);
            std::process::exit(1);
        }
    }
}

mod scheduler {
    use crate::python_bridge;
    use serde::{Deserialize, Serialize};
    use serde_json::Value;
    use std::thread;
    use std::time::Duration;

    #[derive(Debug, Deserialize)]
    struct ServeRequest {
        #[serde(default = "default_interval")]
        interval_seconds: f64,
        #[serde(default)]
        once: bool,
        #[serde(default = "default_true")]
        reconcile_on_start: bool,
    }

    fn default_interval() -> f64 {
        2.0
    }

    fn default_true() -> bool {
        true
    }

    #[derive(Debug, Serialize)]
    struct ServeResponse {
        success: bool,
        mode: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        tick: Option<Value>,
        #[serde(skip_serializing_if = "Option::is_none")]
        reconcile: Option<Value>,
        #[serde(skip_serializing_if = "Option::is_none")]
        error: Option<String>,
    }

    pub fn run(req: Result<Value, String>) -> Result<Value, String> {
        let req: ServeRequest =
            serde_json::from_value(req?).map_err(|e| format!("bad serve request: {e}"))?;
        let interval = if req.interval_seconds.is_finite() && req.interval_seconds > 0.0 {
            req.interval_seconds
        } else {
            2.0
        };

        let mut reconcile = None;
        if req.reconcile_on_start {
            reconcile = Some(
                python_bridge::scheduler_tick(true)
                    .map_err(|e| format!("reconcile failed: {e}"))?,
            );
        }

        if req.once {
            let tick = python_bridge::scheduler_tick(false)
                .map_err(|e| format!("tick failed: {e}"))?;
            return Ok(serde_json::to_value(ServeResponse {
                success: true,
                mode: "once".into(),
                tick: Some(tick),
                reconcile,
                error: None,
            })
            .unwrap());
        }

        loop {
            if let Err(err) = python_bridge::scheduler_tick(false) {
                eprintln!("scheduler tick error: {err}");
            }
            thread::sleep(Duration::from_secs_f64(interval));
        }
    }
}