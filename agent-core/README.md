# gen2-core

Rust sidecar for Gen2 deterministic operations (JSON stdin/stdout protocol).

## Build

```bash
cd agent-core && cargo build --release
```

Binary: `target/release/gen2-core`

## Subcommands

| Subcommand | Status |
|------------|--------|
| `write-file` | Sandboxed write + read-back SHA-256 |
| `check` | Full `deterministic_code_check` via Python bridge when available; native JSON/YAML/TOML/HTML/JS fallbacks |
| `verify` | Baseline-aware Python check for `.py`; otherwise same as `check` |
| `block-table` | `build_block_table` via Python bridge (`GEN2_MODULES` or auto-detect) |
| `apply-edits` | `edit_transaction` via Python bridge |
| `trim-shell` | Native shell-output trimmer. Default `error_only` mode leaves text without errors byte-for-byte and touches only error regions (strips ANSI, caret/underline rows, rustc gutters, third-party traceback frames, consecutive duplicate lines). `error_only: false` enables the whole-capture pipeline with a head/error/tail character budget |
| `serve` | Scheduler loop calling `job_store.tick` via Python (`once: true` for a single tick) |

Environment:

- `GEN2_CORE` / `GEN2_CORE_BIN` — used by the Python shim (`modules/gen2_core.py`)
- `GEN2_MODULES` — path to `agent/modules` for bridge subcommands
- `GEN2_PYTHON` — Python executable (default `python3`)

## Python shim

[`modules/gen2_core.py`](../modules/gen2_core.py) invokes the binary when present.
Set `GEN2_CORE=off` to disable. Set `GEN2_CORE_BIN` to override binary path.