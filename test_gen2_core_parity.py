import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "modules"))

from build_block_table import build_block_table  # noqa: E402
from deterministic_code_checker import deterministic_code_check  # noqa: E402
import gen2_core  # noqa: E402

TRIM_SAMPLES = [
    # No error: must pass through byte-for-byte in error-only mode.
    "\x1b[32mok\x1b[0m\nfoo\nfoo\nfoo\n    ^^^^",
    "error message: unexpected token\n                        ^^^^\nnext line\n",
    (
        "Traceback (most recent call last):\n"
        '  File "/p/app.py", line 3, in <module>\n'
        "    main()\n"
        '  File "/usr/lib/python3.11/site-packages/pkg/x.py", line 9, in main\n'
        "    raise ValueError('x')\n"
        "ValueError: x\n"
    ),
    (
        "error[E0308]: mismatched types\n"
        " --> src/main.rs:3:5\n"
        "  |\n"
        "3 |     x\n"
        "  |     ^ expected `u32`\n"
        "  |\n"
    ),
    "error: boom\nerror: boom\nerror: boom\nend\n",
    # Whole-capture mode fixtures.
    "\x1b[31m10%\r20%\r100% done\x1b[0m\nplain\n",
    "a\nb\nb\nb\nc\nd\nd\nd\ne\n",
]


@unittest.skipUnless(gen2_core.binary_path(), "gen2-core binary not built")
class Gen2CoreParityTests(unittest.TestCase):
    def _invoke(self, subcommand: str, payload: dict) -> dict:
        binary = gen2_core.binary_path()
        proc = subprocess.run(
            [str(binary), subcommand],
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            check=False,
            env={
                **os.environ,
                "GEN2_MODULES": str(ROOT / "modules"),
            },
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=proc.stderr.decode("utf-8", errors="replace"),
        )
        return json.loads(proc.stdout.decode("utf-8"))

    def test_json_check_matches_python(self):
        bad = '{"a": 1,,}'
        py = deterministic_code_check("cfg.json", bad)
        rust = gen2_core.deterministic_check_core("cfg.json", bad)
        self.assertIsInstance(rust, dict)
        self.assertEqual(py.get("approved"), rust.get("approved"))
        self.assertEqual(py.get("status"), "error")
        self.assertFalse(rust.get("approved"))

        good = json.dumps({"a": 1})
        py_ok = deterministic_code_check("cfg.json", good)
        rust_ok = gen2_core.deterministic_check_core("cfg.json", good)
        self.assertTrue(py_ok.get("approved"))
        self.assertTrue(rust_ok.get("approved"))

    def test_yaml_check_matches_python(self):
        sample = "a: 1\n"
        py = deterministic_code_check("x.yaml", sample)
        if py.get("status") == "skipped":
            self.skipTest("PyYAML not installed; Python YAML check skipped")
        rust = self._invoke("check", {"path": "x.yaml", "content": sample})
        self.assertEqual(py.get("approved"), rust.get("approved"))

        bad = "a: [1,\n"
        py_bad = deterministic_code_check("x.yaml", bad)
        rust_bad = self._invoke("check", {"path": "x.yaml", "content": bad})
        self.assertEqual(py_bad.get("approved"), rust_bad.get("approved"))
        self.assertFalse(rust_bad.get("approved"))

    def test_block_table_matches_python(self):
        source = "def foo():\n    return 1\n"
        py_blocks = build_block_table(source, "t.py", "py", 10, 1)
        rust = self._invoke(
            "block-table",
            {
                "source": source,
                "path": "t.py",
                "code_type": "py",
                "max_depth": 10,
                "min_chunk_lines": 1,
            },
        )
        self.assertTrue(rust.get("success"), rust)
        self.assertEqual(py_blocks, rust.get("blocks"))

    def test_trim_shell_matches_python(self):
        from trim_shell_output import trim_shell_output

        for error_only in (True, False):
            for sample in TRIM_SAMPLES:
                rust = self._invoke(
                    "trim-shell",
                    {"text": sample, "max_chars": 4000, "error_only": error_only},
                )
                self.assertTrue(rust.get("success"), rust)
                py = trim_shell_output(
                    sample, max_chars=4000, error_only=error_only, use_core=False
                )
                self.assertEqual(
                    py["text"], rust["text"], msg=f"error_only={error_only} {sample[:60]!r}"
                )

    def test_trim_shell_core_shim_uses_binary(self):
        from trim_shell_output import trim_shell_output

        sample = TRIM_SAMPLES[1]
        core = gen2_core.trim_shell_output_core(sample)
        self.assertIsInstance(core, dict)
        self.assertEqual(core.get("text"), trim_shell_output(sample, use_core=False)["text"])


if __name__ == "__main__":
    unittest.main()