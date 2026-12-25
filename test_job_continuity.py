import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODULES = ROOT / "modules"
for path in (str(ROOT), str(MODULES)):
    if path not in sys.path:
        sys.path.insert(0, path)

import modules.job_continuity as job_continuity
from modules.build_prompt_v2 import build_prompt_v2
import modules.job_restart as job_restart


class JobContinuityTests(unittest.TestCase):
    def _fixture_job(self, tmp: Path, *, scratchpad="", done_summary="", task="orig"):
        job_dir = tmp / "job_src"
        job_dir.mkdir(parents=True)
        (job_dir / "config.json").write_text(
            json.dumps({"task": f"<user_request>\n{task}\n</user_request>"}),
            encoding="utf-8",
        )
        (job_dir / "status.json").write_text(
            json.dumps({"status": "completed"}),
            encoding="utf-8",
        )
        calls = []
        if done_summary:
            calls.append(
                {
                    "call": {"url": "/done", "payload": {"summary": done_summary}},
                    "output": {"success": True, "output": done_summary},
                }
            )
        result = {
            "run_state": {
                "scratchpad_snapshot": scratchpad,
                "calls": calls,
            }
        }
        (job_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
        return job_dir

    def test_load_artifacts_and_block_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = self._fixture_job(
                Path(tmp),
                scratchpad="pad text",
                done_summary="done msg",
                task="hello",
            )
            job_restart.persist_rewritten_task(job_dir, "rewritten hello")
            artifacts = job_continuity.load_source_job_artifacts(job_dir)
            self.assertEqual(artifacts["task"], "rewritten hello")
            self.assertEqual(artifacts["scratchpad"], "pad text")
            self.assertEqual(artifacts["done_summary"], "done msg")

            block_all = job_continuity.build_prior_job_continuity_block(
                artifacts,
                {"task": True, "scratchpad": True, "done_summary": True},
                "job_src",
            )
            self.assertIn("<prior_scratchpad>", block_all)
            self.assertIn("<prior_done_summary>", block_all)
            self.assertIn("authoritative", block_all)
            self.assertIn("/subagent payload.task", block_all)
            self.assertIn('loop="main"', block_all)

            block_task_only = job_continuity.build_prior_job_continuity_block(
                artifacts,
                {"task": True, "scratchpad": False, "done_summary": False},
                "job_src",
            )
            self.assertIn("<prior_task>", block_task_only)
            self.assertNotIn("<prior_scratchpad>\n", block_task_only)
            self.assertNotIn("</prior_scratchpad>", block_task_only)

    def test_truncation_tail(self):
        long_pad = "x" * (job_continuity.SCRATCHPAD_MAX_CHARS + 50)
        block = job_continuity.build_prior_job_continuity_block(
            {"task": "", "scratchpad": long_pad, "done_summary": ""},
            {"task": False, "scratchpad": True, "done_summary": False},
            "job_x",
        )
        self.assertIn("[TRUNCATED", block)
        self.assertTrue(block.endswith("x" * 50 + "\n</prior_scratchpad>") or "x" * 50 in block)

    def test_validate_submit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs_parent = root / "jobs"
            jobs_parent.mkdir()
            job_dir = self._fixture_job(
                jobs_parent,
                scratchpad="s",
                done_summary="d",
                task="t",
            )
            jid = job_dir.name

            def resolver(j):
                p = jobs_parent / j
                if not p.is_dir():
                    raise ValueError("missing")
                return p

            ok, err = job_continuity.validate_job_continuity_for_submit(
                {
                    "source_job_id": jid,
                    "include": {"task": True, "scratchpad": True, "done_summary": True},
                },
                job_dir_resolver=resolver,
            )
            self.assertIsNone(err)
            self.assertEqual(ok["source_job_id"], jid)

            empty_pad_dir = jobs_parent / "job_empty_pad"
            empty_pad_dir.mkdir()
            (empty_pad_dir / "config.json").write_text("{}", encoding="utf-8")
            (empty_pad_dir / "status.json").write_text(
                json.dumps({"status": "completed"}),
                encoding="utf-8",
            )
            (empty_pad_dir / "result.json").write_text(
                json.dumps({"run_state": {"scratchpad_snapshot": "", "calls": []}}),
                encoding="utf-8",
            )
            bad, err2 = job_continuity.validate_job_continuity_for_submit(
                {
                    "source_job_id": "job_empty_pad",
                    "include": {"task": False, "scratchpad": True, "done_summary": False},
                },
                job_dir_resolver=resolver,
            )
            self.assertIn("no scratchpad", err2.lower())
            self.assertEqual(bad, {})

    def test_build_prompt_injects_only_iter_one(self):
        block = job_continuity.build_prior_job_continuity_block(
            {"task": "p", "scratchpad": "", "done_summary": ""},
            {"task": True, "scratchpad": False, "done_summary": False},
            "job_prev",
        )
        _, up1 = build_prompt_v2("new", "", "", iteration=1, prior_job_continuity=block)
        _, up2 = build_prompt_v2("new", "", "", iteration=2, prior_job_continuity=block)
        self.assertIn("<prior_job_continuity", up1)
        self.assertNotIn("<prior_job_continuity", up2)

    def test_continuity_guidance_forbids_pasting_prior_blocks_into_subagent_task(self):
        block = job_continuity.build_prior_job_continuity_block(
            {"task": "prior task", "scratchpad": "pad", "done_summary": "done"},
            {"task": True, "scratchpad": True, "done_summary": True},
            "job_prev",
        )
        self.assertIn("<continuity_guidance>", block)
        self.assertIn("/subagent payload.task must be a fresh brief", block)
        self.assertIn("<prior_scratchpad>", block)
        self.assertIn('<scratchpad loop="main">', block)


if __name__ == "__main__":
    unittest.main()