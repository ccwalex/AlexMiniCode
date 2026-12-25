//! Deterministic shell-output trimmer.
//!
//! Default mode (`error_only`) is deliberately conservative: successful output
//! passes through byte-for-byte, and even on failure only the lines that belong
//! to an error region are touched. Everything else is left exactly as the
//! command printed it.
//!
//! Inside an error region we remove what a model cannot read: ANSI escapes,
//! caret/underline rows (`^^^^`) that only line up under a monospace cursor,
//! rustc gutter rows, repeated third-party traceback frames, and consecutive
//! duplicate lines.
//!
//! `error_only: false` enables the older whole-capture pipeline (global dedup,
//! head/error/tail budget). Removals are silent; counts are reported in
//! [`TrimStats`].

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

#[derive(Debug, Clone)]
pub struct TrimOptions {
    /// Only touch lines that belong to an error region (default).
    pub error_only: bool,
    /// Character budget for the whole-capture pipeline; ignored when `error_only`.
    pub max_chars: usize,
    pub keep_head_lines: usize,
    pub keep_tail_lines: usize,
    pub collapse_duplicates: bool,
    pub max_line_len: usize,
    pub mark_budget_cut: bool,
}

impl Default for TrimOptions {
    fn default() -> Self {
        Self {
            error_only: true,
            max_chars: 8000,
            keep_head_lines: 5,
            keep_tail_lines: 60,
            collapse_duplicates: true,
            max_line_len: 400,
            mark_budget_cut: true,
        }
    }
}

#[derive(Debug, Default, Clone, Serialize)]
pub struct TrimStats {
    pub input_bytes: usize,
    pub output_bytes: usize,
    pub lines_in: usize,
    pub lines_out: usize,
    pub ansi_stripped: usize,
    pub long_lines_clipped: usize,
    pub carets_dropped: usize,
    pub blank_collapsed: usize,
    pub traceback_frames_dropped: usize,
    pub dup_lines_dropped: usize,
    pub budget_cut: bool,
    pub budget_lines_dropped: usize,
    pub error_regions: usize,
    pub lines_touched: usize,
}

fn ansi_csi() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\x1b\[[0-9;:?]*[ -/]*[@-~]").unwrap())
}

fn ansi_osc() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\x1b\][^\x07]*\x07").unwrap())
}

fn ansi_simple() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\x1b[@-Z\\-_]").unwrap())
}

fn gutter_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(\d*)\s*\|\s*(.*)$").unwrap())
}

fn frame_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#"^\s+File "([^"]+)", line \d+"#).unwrap())
}

fn char_len(s: &str) -> usize {
    s.chars().count()
}

fn clip_chars(s: &str, limit: usize) -> String {
    if char_len(s) <= limit {
        return s.to_string();
    }
    let mut out: String = s.chars().take(limit).collect();
    out.push_str("...");
    out
}

fn leading_ws(s: &str) -> usize {
    s.len() - s.trim_start().len()
}

fn starts_indented(s: &str) -> bool {
    s.starts_with(' ') || s.starts_with('\t')
}

/// Remove ANSI escape sequences. Returns (cleaned, sequences_removed).
fn strip_ansi(input: &str) -> (String, usize) {
    let mut out = input.to_string();
    let mut removed = 0usize;
    for re in [ansi_csi(), ansi_osc(), ansi_simple()] {
        removed += re.find_iter(&out).count();
        let next = re.replace_all(&out, "").into_owned();
        out = next;
    }
    (out, removed)
}

/// Collapse `\r` progress rewrites to the line's final state.
fn last_cr_segment(line: &str) -> &str {
    if !line.contains('\r') {
        return line;
    }
    line.split('\r').filter(|s| !s.is_empty()).last().unwrap_or("")
}

/// Split into physical lines, collapsing `\r` progress rewrites to their final
/// state and trimming trailing whitespace.
fn physical_lines(raw: &str) -> Vec<String> {
    raw.split('\n')
        .map(|line| last_cr_segment(line).trim_end().to_string())
        .collect()
}

enum Action {
    Keep(String),
    Drop,
}

/// Drop caret/underline rows and rustc gutter rows, keeping label text that
/// followed the carets (e.g. `^^^^ expected u32` -> `expected u32`).
fn normalize_line(line: &str) -> Action {
    if line.trim().is_empty() {
        return Action::Keep(String::new());
    }

    let indent = leading_ws(line);
    let body = &line[indent..];
    let run = body.chars().take_while(|c| *c == '^' || *c == '~').count();
    let body_len = char_len(body);

    if run >= 2 && run == body_len {
        return Action::Drop;
    }
    if indent > 0 && run >= 2 {
        let rest: String = body.chars().skip(run).collect();
        let rest = rest.trim();
        if rest.is_empty() {
            return Action::Drop;
        }
        return Action::Keep(format!("{}{}", " ".repeat(indent), rest));
    }

    if let Some(caps) = gutter_re().captures(line) {
        let content = caps.get(2).map(|m| m.as_str()).unwrap_or("");
        let trimmed = content.trim();
        if trimmed.is_empty() {
            return Action::Drop;
        }
        let grun = trimmed.chars().take_while(|c| *c == '^' || *c == '~').count();
        if grun >= 1 {
            let rest: String = trimmed.chars().skip(grun).collect();
            let rest = rest.trim();
            if rest.is_empty() {
                return Action::Drop;
            }
            return Action::Keep(format!("{}{}", " ".repeat(indent), rest));
        }
    }

    Action::Keep(line.to_string())
}

fn collapse_blanks(lines: Vec<String>, stats: &mut TrimStats) -> Vec<String> {
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    let mut prev_blank = false;
    for line in lines {
        let blank = line.trim().is_empty();
        if blank {
            if prev_blank {
                stats.blank_collapsed += 1;
                continue;
            }
            out.push(String::new());
        } else {
            out.push(line);
        }
        prev_blank = blank;
    }
    while out.first().map(|l| l.trim().is_empty()).unwrap_or(false) {
        out.remove(0);
    }
    while out.last().map(|l| l.trim().is_empty()).unwrap_or(false) {
        out.pop();
    }
    out
}

fn is_noise_path(path: &str) -> bool {
    let p = path.replace('\\', "/");
    [
        "site-packages/",
        "dist-packages/",
        "/lib/python3",
        "/lib/python2",
        "/rustlib/",
        "node_modules/",
    ]
    .iter()
    .any(|needle| p.contains(needle))
}

fn traceback_header(line: &str) -> bool {
    line.trim().starts_with("Traceback (most recent call last)")
}

/// Drop traceback frames that live in third-party/runtime libraries, keeping
/// the header, project frames, and the terminal exception line.
fn collapse_tracebacks(lines: Vec<String>, stats: &mut TrimStats) -> Vec<String> {
    let n = lines.len();
    let mut out: Vec<String> = Vec::with_capacity(n);
    let mut i = 0usize;
    while i < n {
        if !traceback_header(&lines[i]) {
            out.push(lines[i].clone());
            i += 1;
            continue;
        }

        // Block = header + indented/blank lines; the first non-indented line is
        // the terminal exception.
        let mut j = i + 1;
        while j < n && (lines[j].trim().is_empty() || starts_indented(&lines[j])) {
            j += 1;
        }

        let mut frames: Vec<Vec<String>> = Vec::new();
        let mut k = i + 1;
        while k < j {
            let base = leading_ws(&lines[k]);
            let mut frame = vec![lines[k].clone()];
            k += 1;
            while k < j && leading_ws(&lines[k]) > base {
                frame.push(lines[k].clone());
                k += 1;
            }
            frames.push(frame);
        }

        let noise: Vec<bool> = frames
            .iter()
            .map(|f| match frame_re().captures(&f[0]) {
                Some(c) => is_noise_path(c.get(1).map(|m| m.as_str()).unwrap_or("")),
                None => false,
            })
            .collect();
        let has_project_frame = noise.iter().any(|x| !*x);
        let last_idx = noise.len().saturating_sub(1);

        out.push(lines[i].clone());
        for (idx, frame) in frames.into_iter().enumerate() {
            if noise[idx] && (has_project_frame || idx != last_idx) {
                stats.traceback_frames_dropped += 1;
                continue;
            }
            out.extend(frame);
        }
        i = j;
    }
    out
}

/// Collapse runs of identical non-blank lines.
fn dedup_consecutive(lines: Vec<String>, stats: &mut TrimStats) -> Vec<String> {
    let mut out: Vec<String> = Vec::with_capacity(lines.len());
    for line in lines {
        if let Some(last) = out.last() {
            if !line.trim().is_empty() && last == &line {
                stats.dup_lines_dropped += 1;
                continue;
            }
        }
        out.push(line);
    }
    out
}

fn dedup_lines(lines: Vec<String>, stats: &mut TrimStats) -> Vec<String> {
    let consec = dedup_consecutive(lines, stats);

    let mut counts: HashMap<String, usize> = HashMap::new();
    for line in &consec {
        if !line.trim().is_empty() {
            *counts.entry(line.clone()).or_insert(0) += 1;
        }
    }

    let mut seen: HashSet<String> = HashSet::new();
    let mut out: Vec<String> = Vec::with_capacity(consec.len());
    for line in consec {
        if !line.trim().is_empty() {
            let count = counts.get(&line).copied().unwrap_or(0);
            if count >= 3 {
                if seen.contains(&line) {
                    stats.dup_lines_dropped += 1;
                    continue;
                }
                seen.insert(line.clone());
            }
        }
        out.push(line);
    }
    out
}

fn is_error_line(line: &str) -> bool {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return false;
    }
    let lower = trimmed.to_lowercase();
    if lower.contains("warning:") {
        return char_len(trimmed) <= 160;
    }
    const KEYS: [&str; 12] = [
        "traceback",
        "exception",
        "error",
        "panic",
        "fatal",
        "failed",
        "failure",
        "assert",
        "segmentation fault",
        "npm err!",
        "cannot find",
        "no such file",
    ];
    KEYS.iter().any(|key| lower.contains(key))
}

/// Lines that belong to an error block but do not contain an error keyword
/// themselves: rustc arrows/gutters/notes, caret rows, Python frames, JS stack
/// entries, pytest's `E   ...` prefix.
fn line_is_continuation(line: &str) -> bool {
    let trimmed = line.trim();
    if trimmed.is_empty() {
        return false;
    }
    let carets = trimmed.chars().all(|c| c == '^' || c == '~');
    if carets && char_len(trimmed) >= 2 {
        return true;
    }
    if trimmed.starts_with("-->") || trimmed.starts_with('|') {
        return true;
    }
    if gutter_re().captures(line).is_some() {
        return true;
    }
    if trimmed.starts_with("= note") || trimmed.starts_with("= help") {
        return true;
    }
    if trimmed.starts_with("note:")
        || trimmed.starts_with("help:")
        || trimmed.starts_with("warning:")
    {
        return true;
    }
    if trimmed.starts_with("File \"") || trimmed.starts_with("at ") {
        return true;
    }
    if trimmed.starts_with("E ") || trimmed == "E" {
        return true;
    }
    false
}

fn count_runs(marked: &[bool]) -> usize {
    let mut runs = 0usize;
    let mut prev = false;
    for &flag in marked {
        if flag && !prev {
            runs += 1;
        }
        prev = flag;
    }
    runs
}

/// Mark the lines that belong to an error region.
///
/// Seeds are error lines and whole traceback blocks. Seeds are dilated once by
/// `context` lines, then the region grows only through lines that look like
/// part of an error block, so ordinary output is never swallowed.
fn error_regions(lines: &[String], context: usize) -> Vec<bool> {
    let n = lines.len();
    let mut marked = vec![false; n];
    if n == 0 {
        return marked;
    }

    let mut seeds = vec![false; n];

    let mut i = 0usize;
    while i < n {
        if traceback_header(&lines[i]) {
            let mut j = i + 1;
            while j < n && (lines[j].trim().is_empty() || starts_indented(&lines[j])) {
                j += 1;
            }
            if j < n {
                j += 1; // terminal exception line
            }
            for k in i..j.min(n) {
                seeds[k] = true;
            }
            i = j;
        } else {
            i += 1;
        }
    }

    for i in 0..n {
        if is_error_line(&lines[i]) {
            seeds[i] = true;
        }
    }

    for i in 0..n {
        if !seeds[i] {
            continue;
        }
        let lo = i.saturating_sub(context);
        let hi = (i + context).min(n - 1);
        for k in lo..=hi {
            marked[k] = true;
        }
    }

    // Grow through continuation lines. This terminates because it only spreads
    // across lines that match an error-block shape.
    loop {
        let mut changed = false;
        for i in 0..n {
            if marked[i] || !line_is_continuation(&lines[i]) {
                continue;
            }
            let adjacent = (i > 0 && marked[i - 1]) || (i + 1 < n && marked[i + 1]);
            if adjacent {
                marked[i] = true;
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }

    marked
}

/// Clean one contiguous error region. Non-region lines never reach this.
fn process_region(run: Vec<String>, opts: &TrimOptions, stats: &mut TrimStats) -> Vec<String> {
    let mut cleaned: Vec<String> = Vec::with_capacity(run.len());
    for line in run {
        stats.lines_touched += 1;
        let (no_ansi, removed) = strip_ansi(&line);
        stats.ansi_stripped += removed;
        match normalize_line(last_cr_segment(&no_ansi)) {
            Action::Keep(text) => cleaned.push(text),
            Action::Drop => stats.carets_dropped += 1,
        }
    }

    let mut out = collapse_tracebacks(cleaned, stats);
    if opts.collapse_duplicates {
        out = dedup_consecutive(out, stats);
    }
    out
}

/// Conservative mode: leave everything outside error regions untouched.
fn trim_error_regions(raw: &str, opts: &TrimOptions) -> (String, TrimStats) {
    let mut stats = TrimStats {
        input_bytes: raw.len(),
        ..TrimStats::default()
    };

    let lines: Vec<String> = raw.split('\n').map(|s| s.to_string()).collect();
    stats.lines_in = lines.len();

    let marked = error_regions(&lines, 2);
    stats.error_regions = count_runs(&marked);

    if stats.error_regions == 0 {
        stats.lines_out = lines.len();
        stats.output_bytes = raw.len();
        return (raw.to_string(), stats);
    }

    let n = lines.len();
    let mut out: Vec<String> = Vec::with_capacity(n);
    let mut i = 0usize;
    while i < n {
        if !marked[i] {
            out.push(lines[i].clone());
            i += 1;
            continue;
        }
        let start = i;
        while i < n && marked[i] {
            i += 1;
        }
        let run: Vec<String> = lines[start..i].to_vec();
        out.extend(process_region(run, opts, &mut stats));
    }

    stats.lines_out = out.len();
    let text = out.join("\n");
    stats.output_bytes = text.len();
    (text, stats)
}

fn line_size(lines: &[String], keep: &[bool]) -> usize {
    let mut total = 0usize;
    let mut first = true;
    for (i, line) in lines.iter().enumerate() {
        if !keep[i] {
            continue;
        }
        if !first {
            total += 1;
        }
        total += char_len(line);
        first = false;
    }
    total
}

/// Keep head, tail, and error blocks; cut the middle under `max_chars`.
fn apply_budget(lines: Vec<String>, opts: &TrimOptions, stats: &mut TrimStats) -> Vec<String> {
    let n = lines.len();
    if n == 0 {
        return lines;
    }
    let all = vec![true; n];
    if line_size(&lines, &all) <= opts.max_chars {
        return lines;
    }

    let head_n = opts.keep_head_lines.min(n);
    let tail_n = opts.keep_tail_lines.min(n);
    let mut keep = vec![false; n];
    let mut essential = vec![false; n];

    for i in 0..head_n {
        keep[i] = true;
    }
    for i in (n - tail_n)..n {
        keep[i] = true;
    }
    for i in 0..n {
        if is_error_line(&lines[i]) {
            essential[i] = true;
            keep[i] = true;
            let lo = i.saturating_sub(2);
            let hi = (i + 2).min(n - 1);
            for k in lo..=hi {
                keep[k] = true;
            }
        }
    }

    let fits = |keep: &Vec<bool>| line_size(&lines, keep) <= opts.max_chars;

    if !fits(&keep) {
        // Oldest tail lines first.
        for i in (n - tail_n)..n {
            if fits(&keep) {
                break;
            }
            if keep[i] && !essential[i] {
                keep[i] = false;
            }
        }
        // Then the deepest head lines.
        for i in (0..head_n).rev() {
            if fits(&keep) {
                break;
            }
            if keep[i] && !essential[i] {
                keep[i] = false;
            }
        }
        // Then any remaining context-only line, bottom up.
        for i in (0..n).rev() {
            if fits(&keep) {
                break;
            }
            if keep[i] && !essential[i] {
                keep[i] = false;
            }
        }
        // Last resort: drop error lines from the bottom up.
        for i in (0..n).rev() {
            if fits(&keep) {
                break;
            }
            if keep[i] {
                keep[i] = false;
            }
        }
    }

    let mut out: Vec<String> = Vec::with_capacity(n);
    let mut pending_drop = false;
    let mut dropped = 0usize;
    for i in 0..n {
        if keep[i] {
            if pending_drop && opts.mark_budget_cut && !out.is_empty() {
                out.push("...".to_string());
            }
            pending_drop = false;
            out.push(lines[i].clone());
        } else {
            pending_drop = true;
            dropped += 1;
        }
    }

    stats.budget_cut = true;
    stats.budget_lines_dropped = dropped;

    let out_all = vec![true; out.len()];
    if line_size(&out, &out_all) > opts.max_chars {
        let joined = out.join("\n");
        let budget = opts.max_chars.saturating_sub(4);
        let tail: String = joined
            .chars()
            .rev()
            .take(budget)
            .collect::<Vec<char>>()
            .into_iter()
            .rev()
            .collect();
        out = vec!["...".to_string(), tail];
    }
    out
}

/// Whole-capture pipeline: normalize every line and cut to a character budget.
fn trim_full(raw: &str, opts: &TrimOptions) -> (String, TrimStats) {
    let mut stats = TrimStats {
        input_bytes: raw.len(),
        ..TrimStats::default()
    };
    stats.lines_in = raw.split('\n').count();

    let (clean, ansi_removed) = strip_ansi(raw);
    stats.ansi_stripped = ansi_removed;

    let mut normalized: Vec<String> = Vec::with_capacity(clean.len());
    for line in physical_lines(&clean) {
        match normalize_line(&line) {
            Action::Keep(text) => normalized.push(text),
            Action::Drop => stats.carets_dropped += 1,
        }
    }

    let mut lines: Vec<String> = Vec::with_capacity(normalized.len());
    for line in normalized {
        if char_len(&line) > opts.max_line_len {
            stats.long_lines_clipped += 1;
            lines.push(clip_chars(&line, opts.max_line_len));
        } else {
            lines.push(line);
        }
    }

    let mut out = collapse_blanks(lines, &mut stats);
    out = collapse_tracebacks(out, &mut stats);
    out = collapse_blanks(out, &mut stats);
    if opts.collapse_duplicates {
        out = dedup_lines(out, &mut stats);
    }
    let out = apply_budget(out, opts, &mut stats);

    stats.lines_out = out.len();
    let text = out.join("\n");
    stats.output_bytes = text.len();
    (text, stats)
}

pub fn trim_shell_output(raw: &str, opts: &TrimOptions) -> (String, TrimStats) {
    if opts.error_only {
        trim_error_regions(raw, opts)
    } else {
        trim_full(raw, opts)
    }
}

#[derive(Debug, Deserialize)]
struct TrimRequest {
    text: String,
    #[serde(default = "default_true")]
    error_only: bool,
    #[serde(default = "default_max_chars")]
    max_chars: usize,
    #[serde(default = "default_keep_head")]
    keep_head_lines: usize,
    #[serde(default = "default_keep_tail")]
    keep_tail_lines: usize,
    #[serde(default = "default_true")]
    collapse_duplicates: bool,
    #[serde(default = "default_max_line_len")]
    max_line_len: usize,
    #[serde(default = "default_true")]
    mark_budget_cut: bool,
}

fn default_max_chars() -> usize {
    8000
}
fn default_keep_head() -> usize {
    5
}
fn default_keep_tail() -> usize {
    60
}
fn default_max_line_len() -> usize {
    400
}
fn default_true() -> bool {
    true
}

pub fn run(req: Result<Value, String>) -> Result<Value, String> {
    let req: TrimRequest =
        serde_json::from_value(req?).map_err(|e| format!("bad trim request: {e}"))?;
    let opts = TrimOptions {
        error_only: req.error_only,
        max_chars: req.max_chars,
        keep_head_lines: req.keep_head_lines,
        keep_tail_lines: req.keep_tail_lines,
        collapse_duplicates: req.collapse_duplicates,
        max_line_len: req.max_line_len,
        mark_budget_cut: req.mark_budget_cut,
    };
    let (text, stats) = trim_shell_output(&req.text, &opts);
    Ok(json!({
        "success": true,
        "text": text,
        "stats": serde_json::to_value(stats).unwrap_or(Value::Null),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn full_opts() -> TrimOptions {
        TrimOptions {
            error_only: false,
            ..TrimOptions::default()
        }
    }

    fn trim(raw: &str) -> String {
        trim_shell_output(raw, &TrimOptions::default()).0
    }

    fn trim_all(raw: &str) -> String {
        trim_shell_output(raw, &full_opts()).0
    }

    // ---- error-only mode (default) ----

    #[test]
    fn leaves_text_without_errors_untouched() {
        let raw = "\x1b[32mok\x1b[0m\nfoo\nfoo\nfoo\n    ^^^^";
        assert_eq!(trim(raw), raw);
    }

    #[test]
    fn leaves_non_error_lines_untouched() {
        let raw = "keep \x1b[31mthis\x1b[0m line\nkeep dup\nkeep dup\npad\npad\nerror: bad\n    ^^^^\ntail";
        let out = trim(raw);
        // Far from the error region: byte-for-byte, ANSI and duplicates intact.
        assert!(out.contains("keep \x1b[31mthis\x1b[0m line"), "{out}");
        assert!(out.contains("keep dup\nkeep dup"), "{out}");
        // Inside the region: caret row gone, error kept.
        assert!(out.contains("error: bad"), "{out}");
        assert!(!out.contains('^'), "{out}");
        assert!(out.ends_with("tail"), "{out}");
    }

    #[test]
    fn strips_ansi_inside_error_region() {
        let raw = "\x1b[31merror: boom\x1b[0m\ntail";
        assert_eq!(trim(raw), "error: boom\ntail");
    }

    #[test]
    fn does_not_cut_long_output() {
        let mut raw = String::from("error: boom\n");
        for i in 0..2000 {
            raw.push_str(&format!("ordinary line {i}\n"));
        }
        let (out, stats) = trim_shell_output(
            &raw,
            &TrimOptions {
                max_chars: 200,
                ..TrimOptions::default()
            },
        );
        assert!(!stats.budget_cut);
        assert!(out.contains("ordinary line 1999"), "output was cut");
    }

    #[test]
    fn drops_caret_underline_lines_in_error_block() {
        let raw = "error message: unexpected token\n                        ^^^^\nnext line";
        assert_eq!(trim(raw), "error message: unexpected token\nnext line");
    }

    #[test]
    fn keeps_caret_label_text() {
        let raw = "error[E0308]: mismatched types\n  |     ^^^^ expected `u32`, found `&str`";
        let out = trim(raw);
        assert!(out.contains("expected `u32`, found `&str`"), "{out}");
        assert!(!out.contains('^'), "{out}");
    }

    #[test]
    fn drops_rustc_gutter_rows_but_keeps_source() {
        let raw = "error[E0308]: mismatched types\n --> src/main.rs:3:5\n  |\n3 |     x\n  |     ^ expected `u32`\n  |";
        let out = trim(raw);
        assert!(out.contains("error[E0308]"), "{out}");
        assert!(out.contains("--> src/main.rs:3:5"), "{out}");
        assert!(out.contains("3 |     x"), "{out}");
        assert!(!out.contains("|     ^"), "{out}");
    }

    #[test]
    fn drops_noise_traceback_frames() {
        let raw = "Traceback (most recent call last):\n  File \"/p/app.py\", line 3, in <module>\n    main()\n  File \"/usr/lib/python3.11/site-packages/pkg/x.py\", line 9, in main\n    boom()\n  File \"/usr/lib/python3.11/site-packages/pkg/y.py\", line 1, in boom\n    raise ValueError('x')\nValueError: x";
        let out = trim(raw);
        assert!(out.contains("app.py"), "{out}");
        assert!(out.contains("ValueError: x"), "{out}");
        assert!(!out.contains("site-packages"), "{out}");
    }

    #[test]
    fn collapses_consecutive_duplicate_error_lines() {
        let raw = "error: boom\nerror: boom\nerror: boom\nend";
        assert_eq!(trim(raw), "error: boom\nend");
    }

    #[test]
    fn is_idempotent() {
        let raw = "ok\n\x1b[32mok2\x1b[0m\nerror message: x\n        ^^^^\n\n\nfoo\nfoo\nfoo\nbar";
        let once = trim(raw);
        assert_eq!(once, trim(&once));
    }

    #[test]
    fn empty_input_is_empty() {
        assert_eq!(trim(""), "");
        assert_eq!(trim("   \n\n  \n"), "   \n\n  \n");
    }

    // ---- whole-capture mode ----

    #[test]
    fn full_mode_strips_ansi_and_collapses_cr_progress() {
        let raw = "\x1b[31m10%\r20%\r100% done\x1b[0m\nplain";
        assert_eq!(trim_all(raw), "100% done\nplain");
    }

    #[test]
    fn full_mode_collapses_duplicate_lines() {
        assert_eq!(trim_all("a\nb\nb\nb\nc\nd\nd\nd\ne"), "a\nb\nc\nd\ne");
    }

    #[test]
    fn full_mode_drops_very_long_caret_rows() {
        let raw = format!(
            "error message: x\n{}\nnext",
            " ".repeat(20) + &"^".repeat(900)
        );
        assert_eq!(trim_all(&raw), "error message: x\nnext");
    }

    #[test]
    fn full_mode_budget_keeps_head_error_and_tail() {
        let mut raw = String::from("head line\n");
        for i in 0..4000 {
            raw.push_str(&format!("noise line {i} with some padding text here\n"));
        }
        raw.push_str("error: the real problem\n");
        for i in 0..200 {
            raw.push_str(&format!("tail line {i}\n"));
        }
        let opts = TrimOptions {
            error_only: false,
            max_chars: 1200,
            ..TrimOptions::default()
        };
        let (out, stats) = trim_shell_output(&raw, &opts);
        assert!(stats.budget_cut);
        assert!(out.contains("head line"), "{out}");
        assert!(out.contains("error: the real problem"), "{out}");
        assert!(out.contains("tail line 199"), "{out}");
        assert!(out.chars().count() <= 1200, "{}", out.chars().count());
    }

    #[test]
    fn full_mode_empty_input_is_empty() {
        assert_eq!(trim_all(""), "");
        assert_eq!(trim_all("   \n\n  \n"), "");
    }
}
