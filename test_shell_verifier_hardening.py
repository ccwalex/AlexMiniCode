import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "modules"))

from shell_verifier import shell_verifier  # noqa: E402


class ShellVerifierHardeningTests(unittest.TestCase):
    def _deny(self, cmd):
        res = shell_verifier(cmd, instruction_prompt="Allow running Python scripts.", use_llm=False)
        self.assertFalse(res["approved"], msg=cmd)

    def _allow(self, cmd):
        res = shell_verifier(cmd, instruction_prompt="Allow running Python scripts.", use_llm=False)
        self.assertTrue(res["approved"], msg=f"{cmd} -> {res}")

    def test_rm_flag_order_variants(self):
        self._deny("rm -fr /")
        self._deny("rm -rf /")

    def test_find_delete_blocked(self):
        self._deny("find . -name '*.py' -delete")

    def test_command_substitution_blocked(self):
        self._deny("ls $(rm -rf ~)")

    def test_python_inline_destructive_still_allowed_without_extra_policy(self):
        # Deterministic layer flags high-risk python -c as unknown/medium, not hard deny.
        res = shell_verifier(
            "python -c 'import shutil; shutil.rmtree(\"/\")'",
            instruction_prompt="Allow running Python scripts.",
            use_llm=False,
        )
        self.assertTrue(res["approved"])

    def test_safe_inspection(self):
        self._allow("ls code/modules")


if __name__ == "__main__":
    unittest.main()