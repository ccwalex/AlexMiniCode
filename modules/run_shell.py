import os
import re
import subprocess

from cfg import CFG
from docker_exec import maybe_remap_shell_output, maybe_wrap_for_job


MODULE_METADATA = {
    "name": "run_shell",
    "type": "function",
    "description": "Execute an approved shell command from the project root, capture output, and write a run log.",
    "functions": [
        {
            "name": "run_shell",
            "inputs": {
                "cmd": "str shell command approved by verifier",
                "run_id": "str or int identifier used to name the run log file"
            },
            "outputs": "tuple (bool, str) where bool indicates command success and str contains combined stdout/stderr or exception text"
        }
    ]
}


def _format_shell_capture(stdout: str, returncode: int) -> str:
    text = str(stdout or "").strip()
    if not text:
        text = "(no output)"
    if returncode != 0:
        text = f"{text}\n[exit code {returncode}]"
    return text


def run_shell(cmd, run_id, force_host=False):
    """
    Execute an approved shell command from CFG.PROJECT_ROOT.

    Behavior:
    - normalizes python3 command prefix to python
    - captures stdout/stderr (merged)
    - writes combined output to runs/{run_id}.log
    - returns (success, output)

    No hard timeout is applied because project commands may include
    long-running DL training, evaluation, preprocessing, or benchmark runs.
    """

    # -------- FIX PYTHON3 -> PYTHON --------
    # Replace python3 only when used as the command:
    # start of command, after newline, after semicolon, or after &&
    cmd = re.sub(
        r'(^|(?<=\n)|(?<=;)|(?<=&&))\s*python3\b',
        r'\1 python',
        cmd,
    )

    force_host = bool(force_host)
    cmd = maybe_wrap_for_job(cmd, force_host=force_host)

    target = "host" if force_host else "docker-or-host"
    print(f"\n[EXEC CMD] ({target}) {cmd}")

    log_path = os.path.join(CFG.RUNS_DIR, f"{run_id}.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)

    try:
        result = subprocess.run(
            cmd,
            shell=True,
            cwd=CFG.PROJECT_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        combined = maybe_remap_shell_output(
            (result.stdout or "").strip(),
            force_host=force_host,
        )
        output = _format_shell_capture(combined, result.returncode)

        if combined and combined != "(no output)":
            print("\n--- OUTPUT ---")
            print(combined[-1000:])
        else:
            print("\n--- NO OUTPUT ---")
            if result.returncode != 0:
                print(f"[exit code {result.returncode}]")

        with open(log_path, "w") as f:
            f.write(output)

        success = result.returncode == 0
        return success, output

    except Exception as e:
        output = str(e)
        print("\n❌ EXCEPTION:", output)

        with open(log_path, "w") as f:
            f.write(output)

        return False, output