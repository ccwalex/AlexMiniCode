import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "modules"))

import cfg  # noqa: E402
from write_file import write_file  # noqa: E402


class WriteReadbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg.CFG.PROJECT_ROOT = self.tmp.name
        self.rel = "nested/out.txt"

    def tearDown(self):
        self.tmp.cleanup()

    def test_hash_mismatch_fails(self):
        content = "hello\n"
        bad_hash = hashlib.sha256(b"other").hexdigest()
        ok, msg = write_file(
            self.rel,
            content,
            verification={"content_hash": bad_hash},
        )
        self.assertFalse(ok)
        self.assertIn("hash mismatch", msg.lower())

    def test_successful_write_matches_hash(self):
        content = "hello\n"
        good_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        ok, msg = write_file(
            self.rel,
            content,
            verification={"content_hash": good_hash},
        )
        self.assertTrue(ok, msg)
        full = os.path.join(self.tmp.name, self.rel)
        self.assertTrue(os.path.exists(full))
        with open(full, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), content)


if __name__ == "__main__":
    unittest.main()