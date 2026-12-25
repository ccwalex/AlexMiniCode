import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "modules"))

import run_shell as run_shell_module  # noqa: E402
from trim_shell_output import trim_shell_output  # noqa: E402

CARET_SAMPLE = (
    "epoch 1 done\n"
    "error message: unexpected token\n"
    "                        ^^^^\n"
    "epoch 2 done\n"
)

TRACEBACK_SAMPLE = (
    "Traceback (most recent call last):\n"
    '  File "/p/app.py", line 3, in <module>\n'
    "    main()\n"
    '  File "/usr/lib/python3.11/site-packages/pkg/x.py", line 9, in main\n'
    "    boom()\n"
    '  File "/usr/lib/python3.11/site-packages/pkg/y.py", line 1, in boom\n'
    "    raise ValueError('x')\n"
    "ValueError: x\n"
)

RUSTC_SAMPLE = (
    "error[E0308]: mismatched types\n"
    " --> src/main.rs:3:5\n"
    "  |\n"
    "3 |     x\n"
    "  |     ^ expected `u32`\n"
    "  |\n"
)


def trim(text, **kwargs):
    kwargs.setdefault("use_core", False)
    result = trim_shell_output(text, **kwargs)
    assert result["success"] is True, result
    return result


class ErrorOnlyTests(unittest.TestCase):
    def test_text_without_errors_is_byte_identical(self):
        raw = "\x1b[32mok\x1b[0m\nfoo\nfoo\nfoo\n    ^^^^"
        self.assertEqual(trim(raw)["text"], raw)

    def test_non_error_lines_are_untouched(self):
        raw = (
            "keep \x1b[31mthis\x1b[0m line\n"
            "keep dup\n"
            "keep dup\n"
            "pad\n"
            "pad\n"
            "error: bad\n"
            "    ^^^^\n"
            "tail\n"
        )
        out = trim(raw)["text"]
        self.assertIn("keep \x1b[31mthis\x1b[0m line", out)
        self.assertIn("keep dup\nkeep dup", out)
        self.assertIn("error: bad", out)
        self.assertNotIn("^", out)
        self.assertTrue(out.rstrip().endswith("tail"))

    def test_long_output_is_not_budgeted(self):
        raw = "error: boom\n" + "".join(f"ordinary line {i}\n" for i in range(2000))
        result = trim(raw, max_chars=200)
        self.assertFalse(result["stats"]["budget_cut"])
        self.assertIn("ordinary line 1999", result["text"])

    def test_drops_caret_underline_lines(self):
        out = trim(CARET_SAMPLE)["text"]
        self.assertNotIn("^", out)
        self.assertIn("error message: unexpected token", out)
        self.assertIn("epoch 1 done", out)
        self.assertIn("epoch 2 done", out)

    def test_keeps_caret_label_text(self):
        out = trim("error[E0308]: mismatched types\n  |     ^^^^ expected `u32`, found `&str`")["text"]
        self.assertNotIn("^", out)
        self.assertIn("expected `u32`, found `&str`", out)

    def test_drops_rustc_gutter_rows_but_keeps_source(self):
        out = trim(RUSTC_SAMPLE)["text"]
        self.assertIn("error[E0308]", out)
        self.assertIn("--> src/main.rs:3:5", out)
        self.assertIn("3 |     x", out)
        self.assertNotIn("|     ^", out)

    def test_drops_noise_traceback_frames(self):
        out = trim(TRACEBACK_SAMPLE)["text"]
        self.assertIn("app.py", out)
        self.assertIn("ValueError: x", out)
        self.assertNotIn("site-packages", out)

    def test_collapses_consecutive_duplicate_error_lines(self):
        self.assertEqual(
            trim("error: boom\nerror: boom\nerror: boom\nend")["text"],
            "error: boom\nend",
        )

    def test_strips_ansi_inside_error_region(self):
        self.assertEqual(trim("\x1b[31merror: boom\x1b[0m\ntail")["text"], "error: boom\ntail")

    def test_is_idempotent(self):
        raw = "ok\n\x1b[32mok2\x1b[0m\nerror message: x\n        ^^^^\n\n\nfoo\nfoo\nfoo\nbar"
        once = trim(raw)["text"]
        self.assertEqual(once, trim(once)["text"])

    def test_empty_input(self):
        self.assertEqual(trim("")["text"], "")

    def test_none_input(self):
        self.assertEqual(trim(None)["text"], "")


class FullModeTests(unittest.TestCase):
    def test_strips_ansi_and_collapses_cr_progress(self):
        out = trim("\x1b[31m10%\r20%\r100% done\x1b[0m\nplain", error_only=False)["text"]
        self.assertEqual(out, "100% done\nplain")

    def test_collapses_duplicate_lines(self):
        self.assertEqual(trim("a\nb\nb\nb\nc\nd\nd\nd\ne", error_only=False)["text"], "a\nb\nc\nd\ne")

    def test_drops_very_long_caret_rows(self):
        out = trim("error message: x\n" + " " * 20 + "^" * 900 + "\nnext", error_only=False)["text"]
        self.assertEqual(out, "error message: x\nnext")

    def test_budget_keeps_head_error_and_tail(self):
        raw = ["head line"]
        raw += [f"noise line {i} with some padding text here" for i in range(4000)]
        raw.append("error: the real problem")
        raw += [f"tail line {i}" for i in range(200)]
        result = trim("\n".join(raw), error_only=False, max_chars=1200)
        out = result["text"]
        self.assertTrue(result["stats"]["budget_cut"])
        self.assertIn("head line", out)
        self.assertIn("error: the real problem", out)
        self.assertIn("tail line 199", out)
        self.assertLessEqual(len(out), 1200)

    def test_empty_input(self):
        self.assertEqual(trim("   \n\n  \n", error_only=False)["text"], "")


class RunShellWiringTests(unittest.TestCase):
    def _fake_popen(self, stdout, returncode):
        class FakeProc:
            def __init__(self):
                self.pid = os.getpid()
                self.returncode = returncode

            def communicate(self):
                return stdout, None

            def poll(self):
                return self.returncode

        return lambda *args, **kwargs: FakeProc()

    def _run(self, stdout, returncode):
        original = run_shell_module.subprocess.Popen
        original_remap = run_shell_module.maybe_remap_shell_output
        run_shell_module.subprocess.Popen = self._fake_popen(stdout, returncode)
        run_shell_module.maybe_remap_shell_output = lambda text, force_host=False: text
        try:
            return run_shell_module.run_shell("echo test", "run_1", force_host=True)
        finally:
            run_shell_module.subprocess.Popen = original
            run_shell_module.maybe_remap_shell_output = original_remap

    def test_failing_command_is_trimmed_and_keeps_exit_code(self):
        success, output = self._run(CARET_SAMPLE, 1)
        self.assertFalse(success)
        self.assertNotIn("^", output)
        self.assertIn("error message: unexpected token", output)
        self.assertTrue(output.endswith("[exit code 1]"), output)

    def test_successful_output_is_untouched(self):
        noisy_but_ok = "error: not really an error\nerror: not really an error\n    ^^^^\n"
        success, output = self._run(noisy_but_ok, 0)
        self.assertTrue(success)
        self.assertEqual(output, noisy_but_ok.strip())

    def test_trim_can_be_disabled(self):
        os.environ["GEN2_SHELL_TRIM"] = "off"
        try:
            success, output = self._run(CARET_SAMPLE, 1)
        finally:
            os.environ.pop("GEN2_SHELL_TRIM", None)
        self.assertFalse(success)
        self.assertIn("^^^^", output)


class FeedbackContextWiringTests(unittest.TestCase):
    def test_failed_shell_feedback_trims_and_dedupes(self):
        from build_feedback_context import build_shell_feedback_context
        from run_state import RunState

        run_state = RunState(task="trim demo")
        run_state.add_shell("python t.py", False, CARET_SAMPLE)
        run_state.add_shell("python t.py", False, CARET_SAMPLE)

        result = build_shell_feedback_context(run_state, max_chars=8000)
        feedback = result["feedback"]
        self.assertTrue(result["success"])
        self.assertNotIn("^", feedback)
        self.assertEqual(feedback.count("<shell "), 1, feedback)
        self.assertIn("error message: unexpected token", feedback)

    def test_successful_shell_feedback_is_not_trimmed(self):
        from build_feedback_context import build_shell_feedback_context
        from run_state import RunState

        noisy_but_ok = "error: fine\nerror: fine\n"
        run_state = RunState(task="trim demo")
        run_state.add_shell("pytest", True, noisy_but_ok)

        feedback = build_shell_feedback_context(run_state)["feedback"]
        self.assertIn("error: fine\nerror: fine", feedback)

    def test_execution_result_shell_feedback_dedupes_failures(self):
        from build_feedback_context import shell_feedback_from_execution_result

        execution_result = {
            "results": [
                {
                    "url": "/shell",
                    "success": False,
                    "payload": {"cmd": "python t.py"},
                    "output": CARET_SAMPLE,
                },
                {
                    "url": "/shell",
                    "success": False,
                    "payload": {"cmd": "python t.py"},
                    "output": CARET_SAMPLE,
                },
            ]
        }
        feedback = shell_feedback_from_execution_result(execution_result)
        self.assertEqual(feedback.count("<shell "), 1, feedback)
        self.assertNotIn("^", feedback)


if __name__ == "__main__":
    unittest.main()
