import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "modules"))

from modules import job_store  # noqa: E402


class JobSchedulerTests(unittest.TestCase):
    def test_tick_starts_next_without_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp)
            with patch.object(job_store, "memory_dir", return_value=memory), patch.object(
                job_store, "project_root", return_value=ROOT
            ), patch.object(job_store, "worker_script", return_value=Path(__file__)):

                class _Proc:
                    def __init__(self):
                        self.pid = 4242

                job_store.ensure_storage()
                jid = job_store.create_job({"task": "t", "original_prompt": "t"})
                with patch.object(job_store.subprocess, "Popen", return_value=_Proc()):
                    snap = job_store.tick()
                started = snap.get("started") or {}
                self.assertTrue(started.get("started"), started)
                self.assertEqual(job_store.load_current().get("job_id"), jid)


if __name__ == "__main__":
    unittest.main()