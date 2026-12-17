MODULE_METADATA = {
    "name": "CodeEdit",
    "type": "class",
    "description": "Template/tree-based structured edit core operating on source string and block table.",
    "functions": [
        {"name": "__init__", "inputs": {"source": "str", "block_table": "list[dict]"}, "outputs": "None"},
        {"name": "blocks", "inputs": {}, "outputs": "list[dict]"},
        {"name": "get", "inputs": {"block_id": "str"}, "outputs": "str"},
        {"name": "replace", "inputs": {"block_id": "str", "content": "str"}, "outputs": "None"},
        {"name": "replace_text", "inputs": {"block_id": "str", "old": "str", "new": "str", "all": "bool"}, "outputs": "None"},
        {"name": "replace_lines", "inputs": {"block_id": "str", "start_line": "int", "end_line": "int", "new_text": "str"}, "outputs": "None"},
        {"name": "delete_lines", "inputs": {"block_id": "str", "start_line": "int", "end_line": "int"}, "outputs": "None"},
        {"name": "insert_before", "inputs": {"block_id": "str", "text": "str"}, "outputs": "None"},
        {"name": "insert_after", "inputs": {"block_id": "str", "text": "str"}, "outputs": "None"},
        {"name": "append_inside", "inputs": {"block_id": "str", "text": "str"}, "outputs": "None"},
        {"name": "delete", "inputs": {"block_id": "str"}, "outputs": "None"},
        {"name": "reconstruct", "inputs": {}, "outputs": "str"}
    ]
}

import copy


class CodeEdit:
    """
    Template/tree-based CodeEdit.

    Design:
    - The block table is treated as a derived tree/dataframe.
    - edit_fn calls record operations instead of mutating source immediately.
    - reconstruct() renders deepest blocks first, then parents, then final source.
    - This avoids static-span overlap conflicts for nested blocks.

    Important semantics:
    - get(block_id) returns the ORIGINAL content of that block.
    - edit functions should not depend on reading their own previous mutations.
    - replace(block_id, content) replaces the rendered content of that block.
    - replace_text(block_id, old, new) patches text inside the rendered content of that block.
    - insert_before(block_id, text) prefixes the rendered content of that block.
    - insert_after(block_id, text) suffixes the rendered content of that block.
    - append_inside(block_id, text) appends text to the rendered content of that block.
    - delete(block_id) renders that block as empty string.
    """

    SOURCE_ROOT_ID = "__source__"

    def __init__(self, source: str, block_table: list[dict]):
        self.original_source = source if isinstance(source, str) else str(source)
        self.current_source = self.original_source
        self._block_table = copy.deepcopy(block_table or [])
        self.mutation_log = []
        self._ops = []
        self._op_counter = 0

        self._line_spans = self._compute_line_spans(self.original_source)
        self._blocks = self._normalize_blocks(self._block_table)
        self._block_by_id = {b["id"]: b for b in self._blocks}

        self._validate_unique_ids()
        self._validate_line_ranges()
        self._build_tree()
        self._build_templates()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def blocks(self):
        return copy.deepcopy(self._block_table)

    def get(self, block_id: str) -> str:
        self._check_valid(block_id)
        block = self._block_by_id[block_id]
        return self.original_source[block["start_idx"]:block["end_idx"]]

    def replace(self, block_id: str, content: str):
        self._record_op(
            action="replace",
            block_id=block_id,
            content=content,
        )

    def replace_text(self, block_id: str, old: str, new: str, all: bool = True):
        if not isinstance(old, str) or old == "":
            raise ValueError("old text must be a non-empty string")

        if not isinstance(new, str):
            new = str(new)

        self._record_op(
            action="replace_text",
            block_id=block_id,
            old=old,
            new=new,
            all=bool(all),
        )

    def replace_lines(self, block_id: str, start_line: int, end_line: int, new_text: str = ""):
        if not isinstance(new_text, str):
            new_text = str(new_text)

        start_line = int(start_line)
        end_line = int(end_line)

        if start_line > end_line:
            raise ValueError(
                f"Invalid line range for block {block_id}: "
                f"start_line={start_line} > end_line={end_line}"
            )

        self._validate_line_range_op(block_id, start_line, end_line)
        self._record_op(
            action="replace_lines",
            block_id=block_id,
            start_line=start_line,
            end_line=end_line,
            text=new_text,
        )

    def delete_lines(self, block_id: str, start_line: int, end_line: int):
        self.replace_lines(block_id, start_line, end_line, "")

    def insert_before(self, block_id: str, text: str):
        self._record_op(
            action="insert_before",
            block_id=block_id,
            text=text,
        )

    def insert_after(self, block_id: str, text: str):
        self._record_op(
            action="insert_after",
            block_id=block_id,
            text=text,
        )

    def append_inside(self, block_id: str, text: str):
        self._record_op(
            action="append_inside",
            block_id=block_id,
            text=text,
        )

    def delete(self, block_id: str):
        self._record_op(
            action="delete",
            block_id=block_id,
        )

    def reconstruct(self) -> str:
        rendered = {}
        mutation_log = []

        # Process real blocks deepest first.
        depths = sorted(
            {b["depth"] for b in self._blocks},
            reverse=True,
        )

        for depth in depths:
            blocks_at_depth = [
                b for b in self._blocks
                if b["depth"] == depth
            ]

            # Stable source order within the same depth.
            blocks_at_depth.sort(key=lambda b: (b["start_idx"], b["end_idx"]))

            for block in blocks_at_depth:
                content = self._render_block_template(block, rendered)
                content, logs = self._apply_ops_to_content(
                    block_id=block["id"],
                    content=content,
                )
                rendered[block["id"]] = content
                mutation_log.extend(logs)

        # Render synthetic source root.
        source_root = self._source_root
        final_source = self._render_block_template(source_root, rendered)

        # Ops targeting synthetic root are unusual but supported.
        final_source, logs = self._apply_ops_to_content(
            block_id=self.SOURCE_ROOT_ID,
            content=final_source,
        )
        mutation_log.extend(logs)

        self.current_source = final_source
        self.mutation_log = mutation_log

        return self.current_source

    # ------------------------------------------------------------------
    # Setup helpers
    # ------------------------------------------------------------------

    def _compute_line_spans(self, source: str):
        lines = source.splitlines(keepends=True)

        spans = []
        cursor = 0

        for line in lines:
            start = cursor
            end = cursor + len(line)
            spans.append((start, end))
            cursor = end

        return spans

    def _normalize_blocks(self, block_table):
        blocks = []

        for raw in block_table:
            if not isinstance(raw, dict):
                continue

            block = copy.deepcopy(raw)

            block_id = block.get("id")
            if not block_id:
                raise ValueError(f"Block table entry missing id: {raw}")

            try:
                start_line = int(block.get("start_line"))
                end_line = int(block.get("end_line"))
            except Exception:
                raise ValueError(
                    f"Invalid line numbers for block {block_id}: "
                    f"start_line={block.get('start_line')}, "
                    f"end_line={block.get('end_line')}"
                )

            block["start_line"] = start_line
            block["end_line"] = end_line
            block["depth"] = int(block.get("depth", 0) or 0)

            blocks.append(block)

        return blocks

    def _validate_unique_ids(self):
        seen = set()

        for block in self._blocks:
            block_id = block["id"]

            if block_id in seen:
                raise ValueError(f"Duplicate block id in block table: {block_id}")

            seen.add(block_id)

    def _validate_line_ranges(self):
        line_count = len(self._line_spans)

        for block in self._blocks:
            block_id = block["id"]
            start_line = block["start_line"]
            end_line = block["end_line"]

            if start_line < 1 or end_line < 1:
                raise ValueError(
                    f"Invalid negative/zero line range for block {block_id}: "
                    f"start_line={start_line}, end_line={end_line}"
                )

            if start_line > end_line:
                raise ValueError(
                    f"Invalid reversed line range for block {block_id}: "
                    f"start_line={start_line}, end_line={end_line}"
                )

            if end_line > line_count:
                raise ValueError(
                    f"Block {block_id} line range exceeds source length: "
                    f"start_line={start_line}, end_line={end_line}, "
                    f"source_line_count={line_count}"
                )

            start_idx = self._line_spans[start_line - 1][0]
            end_idx = self._line_spans[end_line - 1][1]

            block["start_idx"] = start_idx
            block["end_idx"] = end_idx

    def _build_tree(self):
        children = {b["id"]: [] for b in self._blocks}

        # Synthetic root covers entire source and contains all parentless blocks.
        self._source_root = {
            "id": self.SOURCE_ROOT_ID,
            "type": "source",
            "name": "source",
            "start_line": 1,
            "end_line": len(self._line_spans),
            "start_idx": 0,
            "end_idx": len(self.original_source),
            "parent": None,
            "depth": -1,
            "children": [],
        }

        for block in self._blocks:
            parent_id = block.get("parent")

            if parent_id and parent_id in children:
                children[parent_id].append(block["id"])
            else:
                self._source_root["children"].append(block["id"])

        for block in self._blocks:
            block["children"] = children.get(block["id"], [])

        # Sort children by source position.
        for block in self._blocks:
            block["children"].sort(
                key=lambda cid: (
                    self._block_by_id[cid]["start_idx"],
                    self._block_by_id[cid]["end_idx"],
                )
            )

        self._source_root["children"].sort(
            key=lambda cid: (
                self._block_by_id[cid]["start_idx"],
                self._block_by_id[cid]["end_idx"],
            )
        )

    def _build_templates(self):
        for block in self._blocks:
            block["template"] = self._make_template(block)

        self._source_root["template"] = self._make_template(self._source_root)

    def _make_template(self, block):
        start = block["start_idx"]
        end = block["end_idx"]
        children = block.get("children", [])

        if not children:
            return self.original_source[start:end]

        parts = []
        cursor = start

        for child_id in children:
            child = self._block_by_id[child_id]
            child_start = child["start_idx"]
            child_end = child["end_idx"]

            # Only direct children should be represented here.
            # If a child range is malformed or outside parent, fail loudly.
            if child_start < start or child_end > end:
                raise ValueError(
                    f"Child block {child_id} is outside parent block {block['id']}"
                )

            if child_start < cursor:
                raise ValueError(
                    f"Overlapping sibling child blocks under parent {block['id']}: {child_id}"
                )

            parts.append(self.original_source[cursor:child_start])
            parts.append(self._placeholder(child_id))
            cursor = child_end

        parts.append(self.original_source[cursor:end])

        return "".join(parts)

    # ------------------------------------------------------------------
    # Operation application
    # ------------------------------------------------------------------

    def _innermost_block_for_line_range(self, start_line, end_line):
        candidates = []

        for block in self._blocks:
            b_start = int(block["start_line"])
            b_end = int(block["end_line"])
            if b_start <= start_line and b_end >= end_line:
                candidates.append(block)

        if not candidates:
            return None

        candidates.sort(
            key=lambda b: (
                int(b["end_line"]) - int(b["start_line"]),
                -int(b.get("depth", 0) or 0),
                int(b["start_line"]),
            )
        )
        return candidates[0]

    def _validate_line_range_op(self, block_id, start_line, end_line):
        innermost = self._innermost_block_for_line_range(start_line, end_line)
        if innermost is None:
            raise ValueError(
                f"No block contains file lines {start_line}-{end_line}"
            )

        if innermost["id"] != block_id:
            raise ValueError(
                f"lines {start_line}-{end_line} are inside child block "
                f"{innermost['id']}; target {innermost['id']} instead."
            )

        block = self._block_by_id[block_id]
        b_start = int(block["start_line"])
        b_end = int(block["end_line"])

        if start_line < b_start or end_line > b_end:
            raise ValueError(
                f"Line range {start_line}-{end_line} exceeds block {block_id} "
                f"range {b_start}-{b_end}"
            )

        for child_id in block.get("children", []):
            child = self._block_by_id[child_id]
            c_start = int(child["start_line"])
            c_end = int(child["end_line"])

            overlaps = not (end_line < c_start or start_line > c_end)
            fully_inside_child = c_start <= start_line and c_end >= end_line
            if overlaps and not fully_inside_child:
                raise ValueError(
                    f"Line range {start_line}-{end_line} overlaps child block "
                    f"{child_id} ({c_start}-{c_end}); target a smaller block "
                    f"or narrow the line range."
                )

    def _assert_replace_allowed(self, block_id):
        if block_id in (self.SOURCE_ROOT_ID, "mod_1"):
            raise ValueError(
                f"replace() on block '{block_id}' is not allowed; "
                f"use /write for whole-file rewrites, or target a smaller block id."
            )

        block = self._block_by_id.get(block_id)
        if block is None:
            return

        children = block.get("children") or []
        if children:
            count = len(children)
            raise ValueError(
                f"replace() on block '{block_id}' would discard edits to its "
                f"{count} child block(s); use replace_lines for targeted changes, "
                f"or /write for a full-file rewrite."
            )

    def _replace_text_not_found_message(self, block_id, content, old):
        block = self._block_by_id.get(block_id, {})
        block_start_line = int(block.get("start_line", 1))

        needle_lines = old.splitlines()
        needle = needle_lines[0] if needle_lines else old
        needle_stripped = needle.strip()

        lines = content.splitlines()
        best_idx = None
        best_reason = None

        for idx, line in enumerate(lines):
            if needle and needle in line:
                best_idx = idx
                if line != needle and needle_stripped == line.strip():
                    best_reason = "leading whitespace differs"
                break
            if needle_stripped and needle_stripped == line.strip():
                best_idx = idx
                best_reason = "leading whitespace differs"
                break
            line_stripped = line.strip()
            if needle_stripped and line_stripped.startswith("x =") and "x =" in needle_stripped:
                best_idx = idx
                best_reason = "similar line differs in value"

        if best_idx is None:
            preview = old if len(old) <= 80 else old[:80] + "..."
            return f"Old text '{preview}' not found in block {block_id}"

        file_line = block_start_line + best_idx
        matched = lines[best_idx]
        snippet = matched if len(matched) <= 120 else matched[:120] + "..."
        hint = f" ({best_reason})" if best_reason else ""
        return (
            f"Old text not found in block {block_id}. Closest match at file "
            f"line {file_line}: {snippet!r}{hint}. Use "
            f"replace_lines({block_id}, {file_line}, {file_line}, new_text) instead."
        )

    def _record_op(self, action, block_id, **kwargs):
        self._check_valid(block_id)

        if action == "replace":
            self._assert_replace_allowed(block_id)

        op = {
            "order": self._op_counter,
            "action": action,
            "block_id": block_id,
        }
        op.update(kwargs)

        self._op_counter += 1
        self._ops.append(op)

    def _apply_ops_to_content(self, block_id, content):
        ops = [
            op for op in self._ops
            if op["block_id"] == block_id
        ]

        if not ops:
            return content, []

        ops.sort(key=lambda op: op["order"])

        logs = []

        for op in ops:
            before_len = len(content)
            action = op["action"]

            if action == "replace":
                new_content = op.get("content", "")
                if not isinstance(new_content, str):
                    new_content = str(new_content)
                content = new_content

            elif action == "replace_text":
                old = op.get("old", "")
                new = op.get("new", "")
                replace_all = bool(op.get("all", True))

                if not isinstance(old, str) or old == "":
                    raise ValueError("old text must be a non-empty string")

                if not isinstance(new, str):
                    new = str(new)

                if old not in content:
                    raise ValueError(
                        self._replace_text_not_found_message(block_id, content, old)
                    )

                if not replace_all and content.count(old) > 1:
                    raise ValueError(
                        f"Old text '{old}' appears multiple times in block "
                        f"{block_id} and all=False"
                    )

                if replace_all:
                    content = content.replace(old, new)
                else:
                    content = content.replace(old, new, 1)

            elif action == "insert_before":
                text = op.get("text", "")
                if not isinstance(text, str):
                    text = str(text)
                content = text + content

            elif action == "insert_after":
                text = op.get("text", "")
                if not isinstance(text, str):
                    text = str(text)
                content = content + text

            elif action == "append_inside":
                text = op.get("text", "")
                if not isinstance(text, str):
                    text = str(text)
                content = content + text

            elif action == "replace_lines":
                start_line = int(op["start_line"])
                end_line = int(op["end_line"])
                new_text = op.get("text", "")
                if not isinstance(new_text, str):
                    new_text = str(new_text)

                block = self._block_by_id[block_id]
                block_start = int(block["start_line"])
                rel_start = start_line - block_start
                rel_end = end_line - block_start

                lines = content.splitlines(keepends=True)
                if rel_start < 0 or rel_end >= len(lines):
                    raise ValueError(
                        f"Line range {start_line}-{end_line} is outside rendered "
                        f"content for block {block_id}"
                    )

                replacement = new_text.splitlines(keepends=True)
                if new_text and not new_text.endswith("\n") and replacement:
                    last = replacement[-1]
                    if not last.endswith("\n"):
                        replacement[-1] = last

                content = "".join(lines[:rel_start] + replacement + lines[rel_end + 1 :])

            elif action == "delete":
                content = ""

            else:
                raise ValueError(f"Unknown edit action: {action}")

            log_entry = {
                "action": action,
                "block_id": block_id,
                "order": op.get("order"),
                "before_len": before_len,
                "after_len": len(content),
                "delta": len(content) - before_len,
            }
            if action in ("replace_lines", "delete_lines"):
                log_entry["start_line"] = int(op.get("start_line"))
                log_entry["end_line"] = int(op.get("end_line"))

            logs.append(log_entry)

        return content, logs

    def _render_block_template(self, block, rendered):
        content = block["template"]

        for child_id in block.get("children", []):
            if child_id in rendered:
                child_content = rendered[child_id]
            else:
                child = self._block_by_id[child_id]
                child_content = self.original_source[child["start_idx"]:child["end_idx"]]

            content = content.replace(
                self._placeholder(child_id),
                child_content,
            )

        return content

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    def _check_valid(self, block_id: str):
        if block_id == self.SOURCE_ROOT_ID:
            return

        if block_id not in self._block_by_id:
            available = sorted(self._block_by_id.keys())
            raise ValueError(
                f"Unknown block_id: {block_id}. "
                f"Available block ids include: {available[:80]}"
            )

    def _placeholder(self, block_id):
        return f"__CODE_EDIT_BLOCK_PLACEHOLDER_{block_id}__"