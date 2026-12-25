import sys
import unittest
from unittest.mock import patch

ROOT = __import__("pathlib").Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "modules"))

from verify_edit import verify_edit  # noqa: E402


class VerifyEditLlmTests(unittest.TestCase):
    def test_use_llm_does_not_raise_name_error(self):
        original = "def f():\n    return 1\n"
        edited = "def f():\n    return 2\n"
        with patch("verify_edit.call_llm_role_with_parse_retry", return_value={"approved": True, "reason": "ok"}):
            res = verify_edit(
                "code/x.py",
                original,
                edited,
                use_llm=True,
            )
        self.assertTrue(res.get("approved"))
        self.assertEqual(res.get("verify_mode"), "llm")


if __name__ == "__main__":
    unittest.main()