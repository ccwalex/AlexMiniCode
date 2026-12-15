"""
In-task RAM scratchpad for preserving planner context within a single run.

Separate scratchpad instances should be used for the main planner loop and the
debug planner loop.
"""

from __future__ import annotations

import time

MODULE_METADATA = {
    "name": "scratchpad",
    "type": "class",
    "description": "In-memory scratchpad store for intra-task context preservation via /scratchpad API calls.",
    "functions": [
        {
            "name": "Scratchpad",
            "inputs": {"name": "str scratchpad label, e.g. main or debug"},
            "outputs": "Scratchpad object stored in RAM for the current task run",
        },
        {
            "name": "execute_scratchpad",
            "inputs": {
                "scratchpad": "Scratchpad object or None",
                "payload": "dict with action and optional content",
            },
            "outputs": "dict with success, action, content, length, and error",
        },
        {
            "name": "get_scratchpad_endpoint_doc",
            "inputs": {"loop": "str main or debug"},
            "outputs": "str endpoint documentation block for planner prompts",
        },
    ],
}


class Scratchpad:
    def __init__(self, name: str = "main"):
        self.name = str(name or "main")
        self._content = ""
        self._updated_at = None
        self._ops = []

    def read(self) -> str:
        return self._content

    def set(self, content: str) -> str:
        self._content = str(content)
        self._touch("set")
        return self._content

    def append(self, content: str) -> str:
        self._content += str(content)
        self._touch("append")
        return self._content

    def clear(self) -> str:
        self._content = ""
        self._touch("clear")
        return self._content

    def _touch(self, action: str):
        self._updated_at = time.time()
        self._ops.append(
            {
                "timestamp": self._updated_at,
                "action": action,
                "length": len(self._content),
            }
        )

    def ops(self):
        return list(self._ops)

    def to_dict(self):
        return {
            "name": self.name,
            "content": self._content,
            "length": len(self._content),
            "updated_at": self._updated_at,
            "ops": self.ops(),
        }


def execute_scratchpad(scratchpad, payload):
    if scratchpad is None:
        return {
            "success": False,
            "action": None,
            "content": "",
            "length": 0,
            "error": "scratchpad unavailable",
        }

    if not isinstance(payload, dict):
        return {
            "success": False,
            "action": None,
            "content": scratchpad.read(),
            "length": len(scratchpad.read()),
            "error": "scratchpad payload must be a dict",
        }

    action = str(payload.get("action") or "read").strip().lower()

    if action == "read":
        content = scratchpad.read()
        return {
            "success": True,
            "action": action,
            "content": content,
            "length": len(content),
            "error": None,
        }

    if action == "set":
        if "content" not in payload:
            return {
                "success": False,
                "action": action,
                "content": scratchpad.read(),
                "length": len(scratchpad.read()),
                "error": "scratchpad set requires content",
            }
        content = scratchpad.set(payload.get("content", ""))
        return {
            "success": True,
            "action": action,
            "content": content,
            "length": len(content),
            "error": None,
        }

    if action == "append":
        if "content" not in payload:
            return {
                "success": False,
                "action": action,
                "content": scratchpad.read(),
                "length": len(scratchpad.read()),
                "error": "scratchpad append requires content",
            }
        content = scratchpad.append(payload.get("content", ""))
        return {
            "success": True,
            "action": action,
            "content": content,
            "length": len(content),
            "error": None,
        }

    if action == "clear":
        content = scratchpad.clear()
        return {
            "success": True,
            "action": action,
            "content": content,
            "length": len(content),
            "error": None,
        }

    return {
        "success": False,
        "action": action,
        "content": scratchpad.read(),
        "length": len(scratchpad.read()),
        "error": f"unknown scratchpad action: {action}",
    }


_MAIN_SCRATCHPAD_DEBUG_MAX_CHARS = 12000


def render_main_scratchpad_for_debug(content: str, max_chars=_MAIN_SCRATCHPAD_DEBUG_MAX_CHARS) -> str:
    """
    Read-only main-loop scratchpad injected into the debug planner instead of full task text.
    """
    text = str(content or "").strip()
    if not text:
        return """<scratchpad loop="main" readonly="true">
(empty — infer repair scope from <failed_call>, <error_trace>, <file_context>, and <module_registry>. The main planner should keep task goals and constraints in the main scratchpad for debug handoff.)
</scratchpad>"""
    if max_chars and len(text) > max_chars:
        text = "[TRUNCATED]\n" + text[-max_chars:]
    return f'<scratchpad loop="main" readonly="true">\n{text}\n</scratchpad>'


def render_scratchpad_block(content: str, loop: str = "main", iteration=None) -> str:
    """
    Inject scratchpad into planner user prompt.

    Skip injection when:
    - content is empty, or
    - this is the first loop iteration (iteration <= 1).
    """
    if iteration is not None:
        try:
            if int(iteration) <= 1:
                return ""
        except Exception:
            pass

    text = str(content or "")
    if not text.strip():
        return ""

    label = str(loop or "main")
    return (
        f'<scratchpad loop="{label}">\n'
        f"{text}\n"
        f"</scratchpad>"
    )


def get_scratchpad_endpoint_doc(loop: str = "main") -> str:
    loop = str(loop or "main").strip().lower()
    is_debug = loop == "debug"

    if is_debug:
        description = (
            "Debug scratchpad: task-local RAM for this repair's working plan — scope/constraints "
            "(from main scratchpad), hypotheses, attempted fixes, validation outcomes; append every turn. "
            "<feedback_context> and <debug_turn_note> are dropped after one round; persist anything "
            "you still need here or in file_context via /read before /drop_cache."
        )
    else:
        description = (
            "The task-local RAM scratchpad is your live working plan across turns: task goals, "
            "constraints, conclusions, next steps, paths, open questions. Write every turn "
            "(main scratchpad is read-only handoff into debug repair). Self-contained; do not paste "
            "the full <current_task>."
        )
    index = 8 if is_debug else 9
    return f"""
{index}. /scratchpad
{description}
Payload: {{"action":"read|set|append|clear","content":"text for set/append"}}. Prefer append; set rewrites; clear empties; re-injected in later turns.
""".strip()


if __name__ == "__main__":
    pad = Scratchpad("main")
    assert execute_scratchpad(pad, {"action": "set", "content": "note 1"})["success"]
    assert pad.read() == "note 1"
    assert execute_scratchpad(pad, {"action": "append", "content": "\nnote 2"})["success"]
    assert "note 2" in pad.read()
    assert execute_scratchpad(pad, {"action": "clear"})["success"]
    assert pad.read() == ""
    assert render_scratchpad_block("", loop="main") == ""
    assert render_scratchpad_block("note", loop="main", iteration=1) == ""
    assert '<scratchpad loop="main">' in render_scratchpad_block("note", loop="main", iteration=2)
    assert 'readonly="true"' in render_main_scratchpad_for_debug("goal: fix tests")
    assert "empty" in render_main_scratchpad_for_debug("").lower()
    assert "task-local RAM" in get_scratchpad_endpoint_doc("main")
    assert "live working plan" in get_scratchpad_endpoint_doc("main")
    assert "Prefer append" in get_scratchpad_endpoint_doc("main")
    assert "9. /scratchpad" in get_scratchpad_endpoint_doc("main")
    assert "debug scratchpad" in get_scratchpad_endpoint_doc("debug").lower()
    assert "8. /scratchpad" in get_scratchpad_endpoint_doc("debug")
    print("SCRATCHPAD SELF TEST PASSED")
