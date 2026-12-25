import os
import re
import signal
import subprocess
import threading
import time

from cfg import CFG
from docker_exec import get_shell_execution_from_env, maybe_remap_shell_output, maybe_wrap_for_job
from trim_shell_output import trim_shell_output


MODULE_METADATA = {
    "name": "run_shell",
    "type": "function",
    "description": "Execute an approved shell command from the project root and capture its combined output.",
    "functions": [
        {
            "name": "run_shell",
            "inputs": {
                "cmd": "str shell command approved by verifier",
                "run_id": "str or int identifier kept for call-site compatibility; not written to disk",
            },
            "outputs": "tuple (bool, str) where bool indicates command success and str contains combined stdout/stderr or exception text",
        },
        {
            "name": "terminate_active_shell_runs",
            "inputs": {"grace_seconds": "optional float"},
            "outputs": "tuple (bool, str)",
        },
    ],
}

_active_lock = threading.Lock()
_active_shell: dict | None = None


def shell_trim_enabled() -> bool:
    raw = str(os.environ.get("GEN2_SHELL_TRIM", "on") or "on").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _trim_via_core_enabled() -> bool:
    """Opt-in: run the trimmer through the gen2-core binary instead of in-process.

    Off by default. `run_shell` is a hot path that already forks the command, so
    spawning a second process per capture is not worth it.
    """
    raw = str(os.environ.get("GEN2_SHELL_TRIM_CORE", "") or "").strip().lower()
    return raw in ("1", "true", "on", "yes")


def _trim_shell_text(text: str, success: bool | None = None) -> str:
    """Clean noise out of an error region.

    Only applied to failing commands: successful output is returned untouched.
    """
    if not text or not shell_trim_enabled():
        return text
    if success is not None and success:
        return text
    try:
        result = trim_shell_output(text, use_core=_trim_via_core_enabled())
    except Exception:
        return text
    trimmed = result.get("text") if isinstance(result, dict) else None
    return trimmed if isinstance(trimmed, str) else text


def _format_shell_capture(stdout: str, returncode: int) -> str:
    text = str(stdout or "").strip()
    if not text:
        text = "(no output)"
    if returncode != 0:
        text = f"{text}\n[exit code {returncode}]"
    return text


def _register_active_shell(proc, *, container: str | None) -> None:
    global _active_shell
    with _active_lock:
        _active_shell = {
            "proc": proc,
            "container": (str(container).strip() if container else "") or None,
        }


def _clear_active_shell(proc) -> None:
    global _active_shell
    with _active_lock:
        if _active_shell and _active_shell.get("proc") is proc:
            _active_shell = None


def terminate_active_shell_runs(grace_seconds: float = 2.0) -> tuple[bool, str]:
    """
    Stop the in-flight /shell subprocess (and its process group).

    Job cancellation calls this before exiting so docker exec sessions do not
    keep running inside the container after the worker receives SIGTERM.
    """
    with _active_lock:
        entry = dict(_active_shell) if _active_shell else None

    if not entry:
        return True, "no active shell"

    proc = entry.get("proc")
    container = entry.get("container")
    if proc is None:
        return True, "no active shell"

    try:
        pid = int(proc.pid)
    except Exception:
        return False, "invalid shell pid"

    if pid <= 0:
        return False, "invalid shell pid"

    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True, "shell already exited"
    except Exception as e:
        return False, f"SIGTERM failed: {e}"

    deadline = time.time() + max(0.0, float(grace_seconds))
    while time.time() < deadline:
        if proc.poll() is not None:
            return True, "shell terminated"
        time.sleep(0.1)

    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True, "shell terminated after SIGTERM"
    except Exception as e:
        msg = f"SIGKILL failed: {e}"
    else:
        msg = "shell killed"

    if container and proc.poll() is None:
        try:
            subprocess.run(
                [
                    "docker",
                    "exec",
                    container,
                    "bash",
                    "-c",
                    "trap 'kill -TERM 0' TERM; kill -TERM 0",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8.0,
            )
        except Exception:
            pass

    return True, msg


def run_shell(cmd, run_id, force_host=False):
    """
    Execute an approved shell command from CFG.PROJECT_ROOT.

    Behavior:
    - normalizes python3 command prefix to python
    - captures stdout/stderr (merged)
    - returns (success, output)

    No hard timeout is applied because project commands may include
    long-running DL training, evaluation, preprocessing, or benchmark runs.

    `run_id` is accepted for call-site compatibility and is not persisted;
    the caller (RunState) keeps the captured output in memory.
    """

    cmd = re.sub(
        r'(^|(?<=\n)|(?<=;)|(?<=&&))\s*python3\b',
        r'\1 python',
        cmd,
    )

    force_host = bool(force_host)
    cmd = maybe_wrap_for_job(cmd, force_host=force_host)

    target = "host" if force_host else "docker-or-host"
    print(f"\n[EXEC CMD] ({target}) {cmd}")

    container = None
    if not force_host:
        spec = get_shell_execution_from_env()
        if spec.get("mode") == "docker":
            container = str(spec.get("container") or "").strip() or None

    # Keep __pycache__ out of the project when the agent runs commands that
    # import project modules. Entry points already export this; setting it here
    # also covers in-process callers such as a library-style run_task_v2.
    child_env = os.environ.copy()
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=CFG.PROJECT_ROOT,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        _register_active_shell(proc, container=container)
        try:
            stdout, _ = proc.communicate()
            returncode = int(proc.returncode or 0)
        finally:
            _clear_active_shell(proc)

        combined = maybe_remap_shell_output(
            (stdout or "").strip(),
            force_host=force_host,
        )
        # Trim before formatting so the appended [exit code N] is never cut.
        # Only failing commands are trimmed; successful output is left alone.
        combined = _trim_shell_text(combined, success=(returncode == 0))
        output = _format_shell_capture(combined, returncode)

        if combined and combined != "(no output)":
            print("\n--- OUTPUT ---")
            print(combined[-1000:])
        else:
            print("\n--- NO OUTPUT ---")
            if returncode != 0:
                print(f"[exit code {returncode}]")

        success = returncode == 0
        return success, output

    except Exception as e:
        output = str(e)
        print("\n❌ EXCEPTION:", output)

        return False, output