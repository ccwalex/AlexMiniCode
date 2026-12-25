"""Deterministic shell-output trimmer (Python fallback for gen2-core `trim-shell`).

Default mode (``error_only``) is deliberately conservative: text without errors
passes through byte-for-byte, and even when errors are present only the lines
that belong to an error region are touched. Everything else is left exactly as
the command printed it.

Inside an error region we remove what a model cannot read: ANSI escapes,
caret/underline rows (``^^^^``) that only line up under a monospace cursor,
rustc gutter rows, repeated third-party traceback frames, and consecutive
duplicate lines.

``error_only=False`` enables the whole-capture pipeline (global dedup,
head/error/tail budget). Removals are silent; counts live in ``stats``.
"""

from __future__ import annotations

import re

import gen2_core

MODULE_METADATA = {
    "name": "trim_shell_output",
    "type": "function",
    "description": "Trim noise from shell error regions (ANSI, caret rows, rustc gutters, third-party traceback frames, consecutive duplicate lines) while leaving non-error output untouched.",
    "functions": [
        {
            "name": "trim_shell_output",
            "inputs": {
                "text": "str raw combined stdout/stderr",
                "error_only": "bool optional touch only lines inside error regions (default True)",
                "max_chars": "int optional whole-capture character budget, ignored when error_only (default 8000)",
                "keep_head_lines": "int optional leading lines kept by the budget pass (default 5)",
                "keep_tail_lines": "int optional trailing lines kept by the budget pass (default 60)",
                "collapse_duplicates": "bool optional dedupe repeated lines (default True)",
                "max_line_len": "int optional clip for single mega-lines (default 400)",
                "mark_budget_cut": "bool optional emit a '...' line where the middle was cut (default True)",
                "use_core": "bool optional try the gen2-core binary first (default True)",
            },
            "outputs": "dict with success bool, text string, and stats dict",
        }
    ],
}

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\x1b[@-Z\\-_]"
)
_GUTTER_RE = re.compile(r"^\s*(\d*)\s*\|\s*(.*)$")
_FRAME_RE = re.compile(r'^\s+File "([^"]+)", line \d+')

_NOISE_PATHS = (
    "site-packages/",
    "dist-packages/",
    "/lib/python3",
    "/lib/python2/",
    "/rustlib/",
    "node_modules/",
)

_ERROR_KEYS = (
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
)


def _leading_ws(text):
    return len(text) - len(text.lstrip())


def _indented(text):
    return text.startswith((" ", "\t"))


def _is_noise_path(path):
    normalized = path.replace("\\", "/")
    return any(needle in normalized for needle in _NOISE_PATHS)


def _is_error_line(line):
    stripped = line.strip()
    if not stripped:
        return False
    lower = stripped.lower()
    if "warning:" in lower:
        return len(stripped) <= 160
    return any(key in lower for key in _ERROR_KEYS)


def _is_continuation_line(line):
    stripped = line.strip()
    if not stripped:
        return False
    carets = all(ch in "^~" for ch in stripped)
    if carets and len(stripped) >= 2:
        return True
    if stripped.startswith("-->") or stripped.startswith("|"):
        return True
    if _GUTTER_RE.match(line):
        return True
    if stripped.startswith(("= note", "= help")):
        return True
    if stripped.startswith(("note:", "help:", "warning:")):
        return True
    if stripped.startswith(('File "', "at ")):
        return True
    if stripped.startswith("E ") or stripped == "E":
        return True
    return False


def _last_cr_segment(line):
    if "\r" not in line:
        return line
    parts = [segment for segment in line.split("\r") if segment]
    return parts[-1] if parts else ""


def _strip_ansi(text):
    return _ANSI_RE.sub("", text), len(_ANSI_RE.findall(text))


def _normalize_line(line, stats):
    """Return the cleaned line, or None when the whole line should be dropped."""
    if not line.strip():
        return line

    indent = _leading_ws(line)
    body = line[indent:]
    run = len(body) - len(body.lstrip("^~"))
    if run >= 2 and run == len(body):
        stats["carets_dropped"] += 1
        return None
    if indent > 0 and run >= 2:
        rest = body[run:].strip()
        if not rest:
            stats["carets_dropped"] += 1
            return None
        return " " * indent + rest

    match = _GUTTER_RE.match(line)
    if match:
        stripped = match.group(2).strip()
        if not stripped:
            stats["carets_dropped"] += 1
            return None
        grun = len(stripped) - len(stripped.lstrip("^~"))
        if grun >= 1:
            rest = stripped[grun:].strip()
            if not rest:
                stats["carets_dropped"] += 1
                return None
            return " " * indent + rest

    return line


def _collapse_tracebacks(lines, stats):
    out = []
    index = 0
    total = len(lines)
    while index < total:
        if not lines[index].strip().startswith("Traceback (most recent call last)"):
            out.append(lines[index])
            index += 1
            continue

        end = index + 1
        while end < total and (not lines[end].strip() or _indented(lines[end])):
            end += 1

        frames = []
        cursor = index + 1
        while cursor < end:
            base = _leading_ws(lines[cursor])
            frame = [lines[cursor]]
            cursor += 1
            while cursor < end and _leading_ws(lines[cursor]) > base:
                frame.append(lines[cursor])
                cursor += 1
            frames.append(frame)

        noise = []
        for frame in frames:
            match = _FRAME_RE.match(frame[0])
            noise.append(bool(match) and _is_noise_path(match.group(1)))
        has_project_frame = any(not flag for flag in noise)
        last_index = len(noise) - 1

        out.append(lines[index])
        for position, frame in enumerate(frames):
            if noise[position] and (has_project_frame or position != last_index):
                stats["traceback_frames_dropped"] += 1
                continue
            out.extend(frame)
        index = end
    return out


def _dedup_consecutive(lines, stats):
    out = []
    for line in lines:
        if out and line.strip() and out[-1] == line:
            stats["dup_lines_dropped"] += 1
            continue
        out.append(line)
    return out


def _dedup_global(lines, stats):
    consec = _dedup_consecutive(lines, stats)

    counts = {}
    for line in consec:
        if line.strip():
            counts[line] = counts.get(line, 0) + 1

    seen = set()
    out = []
    for line in consec:
        if line.strip() and counts.get(line, 0) >= 3:
            if line in seen:
                stats["dup_lines_dropped"] += 1
                continue
            seen.add(line)
        out.append(line)
    return out


def _collapse_blanks(lines, stats):
    out = []
    prev_blank = False
    for line in lines:
        blank = not line.strip()
        if blank:
            if prev_blank:
                stats["blank_collapsed"] += 1
                continue
            out.append("")
        else:
            out.append(line)
        prev_blank = blank
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return out


def _error_regions(lines, context=2):
    """Mark lines belonging to an error region.

    Seeds are error lines and whole traceback blocks. Seeds are dilated once by
    ``context`` lines, then the region grows only through lines that look like
    part of an error block, so ordinary output is never swallowed.
    """
    total = len(lines)
    marked = [False] * total
    if not total:
        return marked

    seeds = [False] * total
    index = 0
    while index < total:
        if lines[index].strip().startswith("Traceback (most recent call last)"):
            end = index + 1
            while end < total and (not lines[end].strip() or _indented(lines[end])):
                end += 1
            if end < total:
                end += 1  # terminal exception line
            for near in range(index, min(end, total)):
                seeds[near] = True
            index = end
        else:
            index += 1

    for position, line in enumerate(lines):
        if _is_error_line(line):
            seeds[position] = True

    for position, flag in enumerate(seeds):
        if not flag:
            continue
        for near in range(max(0, position - context), min(total - 1, position + context) + 1):
            marked[near] = True

    changed = True
    while changed:
        changed = False
        for position in range(total):
            if marked[position] or not _is_continuation_line(lines[position]):
                continue
            adjacent = (position > 0 and marked[position - 1]) or (
                position + 1 < total and marked[position + 1]
            )
            if adjacent:
                marked[position] = True
                changed = True

    return marked


def _count_runs(marked):
    runs = 0
    prev = False
    for flag in marked:
        if flag and not prev:
            runs += 1
        prev = flag
    return runs


def _process_region(run, opts, stats):
    cleaned = []
    for line in run:
        stats["lines_touched"] += 1
        no_ansi, removed = _strip_ansi(line)
        stats["ansi_stripped"] += removed
        kept = _normalize_line(_last_cr_segment(no_ansi), stats)
        if kept is not None:
            cleaned.append(kept)

    out = _collapse_tracebacks(cleaned, stats)
    if opts["collapse_duplicates"]:
        out = _dedup_consecutive(out, stats)
    return out


def _new_stats(text):
    return {
        "input_bytes": len(text),
        "output_bytes": 0,
        "lines_in": 0,
        "lines_out": 0,
        "ansi_stripped": 0,
        "long_lines_clipped": 0,
        "carets_dropped": 0,
        "blank_collapsed": 0,
        "traceback_frames_dropped": 0,
        "dup_lines_dropped": 0,
        "budget_cut": False,
        "budget_lines_dropped": 0,
        "error_regions": 0,
        "lines_touched": 0,
    }


def _trim_error_regions(text, opts):
    stats = _new_stats(text)
    lines = text.split("\n")
    stats["lines_in"] = len(lines)

    marked = _error_regions(lines, 2)
    stats["error_regions"] = _count_runs(marked)

    if not stats["error_regions"]:
        stats["lines_out"] = len(lines)
        stats["output_bytes"] = len(text)
        return {"success": True, "text": text, "stats": stats}

    out = []
    index = 0
    total = len(lines)
    while index < total:
        if not marked[index]:
            out.append(lines[index])
            index += 1
            continue
        start = index
        while index < total and marked[index]:
            index += 1
        out.extend(_process_region(lines[start:index], opts, stats))

    trimmed = "\n".join(out)
    stats["lines_out"] = len(out)
    stats["output_bytes"] = len(trimmed)
    return {"success": True, "text": trimmed, "stats": stats}


def _line_size(lines, keep):
    total = 0
    first = True
    for index, line in enumerate(lines):
        if not keep[index]:
            continue
        if not first:
            total += 1
        total += len(line)
        first = False
    return total


def _apply_budget(lines, opts, stats):
    total = len(lines)
    if total == 0:
        return lines
    if _line_size(lines, [True] * total) <= opts["max_chars"]:
        return lines

    head_n = min(opts["keep_head_lines"], total)
    tail_n = min(opts["keep_tail_lines"], total)
    keep = [False] * total
    essential = [False] * total

    for index in range(head_n):
        keep[index] = True
    for index in range(total - tail_n, total):
        keep[index] = True
    for index in range(total):
        if _is_error_line(lines[index]):
            essential[index] = True
            keep[index] = True
            for near in range(max(0, index - 2), min(total - 1, index + 2) + 1):
                keep[near] = True

    def fits():
        return _line_size(lines, keep) <= opts["max_chars"]

    if not fits():
        for index in range(total - tail_n, total):
            if fits():
                break
            if keep[index] and not essential[index]:
                keep[index] = False
        for index in reversed(range(head_n)):
            if fits():
                break
            if keep[index] and not essential[index]:
                keep[index] = False
        for index in reversed(range(total)):
            if fits():
                break
            if keep[index] and not essential[index]:
                keep[index] = False
        for index in reversed(range(total)):
            if fits():
                break
            if keep[index]:
                keep[index] = False

    out = []
    pending_drop = False
    dropped = 0
    for index in range(total):
        if keep[index]:
            if pending_drop and opts["mark_budget_cut"] and out:
                out.append("...")
            pending_drop = False
            out.append(lines[index])
        else:
            pending_drop = True
            dropped += 1

    stats["budget_cut"] = True
    stats["budget_lines_dropped"] = dropped

    if _line_size(out, [True] * len(out)) > opts["max_chars"]:
        joined = "\n".join(out)
        budget = max(0, opts["max_chars"] - 4)
        out = ["...", joined[-budget:] if budget else ""]
    return out


def _trim_full(text, opts):
    stats = _new_stats(text)
    stats["lines_in"] = len(text.split("\n"))

    cleaned, removed = _strip_ansi(text)
    stats["ansi_stripped"] = removed

    normalized = []
    for physical in cleaned.split("\n"):
        physical = _last_cr_segment(physical).rstrip()
        kept = _normalize_line(physical, stats)
        if kept is None:
            continue
        if len(kept) > opts["max_line_len"]:
            stats["long_lines_clipped"] += 1
            kept = kept[: opts["max_line_len"]] + "..."
        normalized.append(kept)

    out = _collapse_blanks(normalized, stats)
    out = _collapse_tracebacks(out, stats)
    out = _collapse_blanks(out, stats)
    if opts["collapse_duplicates"]:
        out = _dedup_global(out, stats)
    out = _apply_budget(out, opts, stats)

    trimmed = "\n".join(out)
    stats["lines_out"] = len(out)
    stats["output_bytes"] = len(trimmed)
    return {"success": True, "text": trimmed, "stats": stats}


def _default_options(
    error_only,
    max_chars,
    keep_head_lines,
    keep_tail_lines,
    collapse_duplicates,
    max_line_len,
    mark_budget_cut,
):
    return {
        "error_only": bool(error_only),
        "max_chars": max(200, int(max_chars)),
        "keep_head_lines": max(0, int(keep_head_lines)),
        "keep_tail_lines": max(0, int(keep_tail_lines)),
        "collapse_duplicates": bool(collapse_duplicates),
        "max_line_len": max(40, int(max_line_len)),
        "mark_budget_cut": bool(mark_budget_cut),
    }


def trim_shell_output(
    text,
    error_only=True,
    max_chars=8000,
    keep_head_lines=5,
    keep_tail_lines=60,
    collapse_duplicates=True,
    max_line_len=400,
    mark_budget_cut=True,
    use_core=True,
):
    """Trim noise from shell error regions. Returns ``{success, text, stats}``.

    ``use_core`` defaults to True so standalone callers get the fast native
    implementation. In-process callers that must not fork pass ``use_core=False``.
    """
    if text is None:
        text = ""
    elif not isinstance(text, str):
        text = str(text)

    if use_core:
        core_result = gen2_core.trim_shell_output_core(
            text,
            error_only=error_only,
            max_chars=max_chars,
            keep_head_lines=keep_head_lines,
            keep_tail_lines=keep_tail_lines,
            collapse_duplicates=collapse_duplicates,
            max_line_len=max_line_len,
            mark_budget_cut=mark_budget_cut,
        )
        if isinstance(core_result, dict) and isinstance(core_result.get("text"), str):
            return {
                "success": True,
                "text": core_result["text"],
                "stats": core_result.get("stats") or {},
            }

    opts = _default_options(
        error_only,
        max_chars,
        keep_head_lines,
        keep_tail_lines,
        collapse_duplicates,
        max_line_len,
        mark_budget_cut,
    )
    if opts["error_only"]:
        return _trim_error_regions(text, opts)
    return _trim_full(text, opts)


if __name__ == "__main__":
    error_sample = (
        "epoch 1 done\n"
        "error message: unexpected token\n"
        "                        ^^^^\n"
        "Traceback (most recent call last):\n"
        '  File "/p/app.py", line 3, in <module>\n'
        "    main()\n"
        '  File "/usr/lib/python3.11/site-packages/x/y.py", line 1, in main\n'
        "    raise ValueError('x')\n"
        "ValueError: x\n"
        "epoch 2 done\n"
    )
    result = trim_shell_output(error_sample, use_core=False)
    assert result["success"] is True
    assert "^" not in result["text"]
    assert "site-packages" not in result["text"]
    assert "ValueError: x" in result["text"]
    assert "epoch 1 done" in result["text"]
    assert "epoch 2 done" in result["text"]

    clean = "all fine\nstill fine\n"
    assert trim_shell_output(clean, use_core=False)["text"] == clean

    print(result["text"])
    print(result["stats"])
    print("TRIM_SHELL_OUTPUT SELF TEST PASSED")
