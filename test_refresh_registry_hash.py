"""Tests for refresh_registry content-hash skip vs regenerate behavior."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
MODULES_DIR = os.path.join(CODE_DIR, "modules")

if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)
if MODULES_DIR not in sys.path:
    sys.path.insert(0, MODULES_DIR)

import cfg  # noqa: E402
import meta_writer  # noqa: E402
import update_registry  # noqa: E402


TRACKED = [
    {
        "folder_path": "code",
        "code_type": "py",
        "metadata_path": "agent_memory/meta/code",
    }
]


def _layout_project(root: str, source_body: str, *, hash_value: str | None) -> str:
    rel_source = "code/sample.py"
    abs_source = os.path.join(root, rel_source)
    os.makedirs(os.path.dirname(abs_source), exist_ok=True)
    with open(abs_source, "w", encoding="utf-8") as handle:
        handle.write(source_body)

    meta_dir = os.path.join(root, "agent_memory", "meta", "code")
    os.makedirs(meta_dir, exist_ok=True)
    sidecar = os.path.join(meta_dir, "sample.py.txt")
    with open(sidecar, "w", encoding="utf-8") as handle:
        json.dump(
            {
                "name": "sample",
                "type": "function",
                "description": "test",
                "functions": [{"name": "sample", "inputs": {}, "outputs": "None"}],
                "path": rel_source,
            },
            handle,
        )

    if hash_value is not None:
        hash_path = meta_writer.hash_path_for_source(rel_source)
        os.makedirs(os.path.dirname(hash_path), exist_ok=True)
        with open(hash_path, "w", encoding="utf-8") as handle:
            handle.write(hash_value + "\n")

    core_dir = os.path.join(root, "agent_memory", "core")
    os.makedirs(core_dir, exist_ok=True)
    return rel_source


class RefreshRegistryHashTests(unittest.TestCase):
    def setUp(self):
        self._old_root = cfg.CFG.PROJECT_ROOT
        self._old_cwd = os.getcwd()
        self.tmp = os.path.realpath(
            tempfile.mkdtemp(prefix="refresh_registry_hash_")
        )
        cfg.CFG.PROJECT_ROOT = self.tmp
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self._old_cwd)
        cfg.CFG.PROJECT_ROOT = self._old_root
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_matching_hash_skips_meta_caller(self):
        body = "print('unchanged')\n"
        _layout_project(
            self.tmp,
            body,
            hash_value=meta_writer.hash_module_content(body),
        )
        meta_calls: list[tuple] = []

        def fake_meta_caller(path, content):
            meta_calls.append((path, content))
            return {"name": "sample", "type": "function"}

        with mock.patch("refresh_registry.TrackFolders") as tf_cls:
            tf_cls.return_value.get_all.return_value = TRACKED
            with mock.patch.object(meta_writer, "TrackFolders") as mw_tf:
                mw_tf.return_value.get_all.return_value = TRACKED
                with mock.patch(
                    "refresh_registry.meta_caller", side_effect=fake_meta_caller
                ):
                    ok, summary = update_registry.update_registry()

        self.assertTrue(ok)
        self.assertEqual(meta_calls, [])
        self.assertIn("existing=1", summary)
        self.assertIn("regenerated=0", summary)

    def test_missing_hash_stamps_without_meta_caller(self):
        body = "print('legacy_sidecar')\n"
        _layout_project(self.tmp, body, hash_value=None)
        meta_calls: list[tuple] = []

        def fake_meta_caller(path, content):
            meta_calls.append((path, content))
            return {"name": "sample", "type": "function"}

        with mock.patch("refresh_registry.TrackFolders") as tf_cls:
            tf_cls.return_value.get_all.return_value = TRACKED
            with mock.patch(
                "refresh_registry.meta_caller", side_effect=fake_meta_caller
            ):
                ok, summary = update_registry.update_registry()

        sidecar = os.path.join(self.tmp, "agent_memory", "meta", "code", "sample.py.txt")
        self.assertTrue(ok)
        self.assertEqual(meta_calls, [])
        self.assertIn("hash_stamped=1", summary)
        self.assertEqual(
            meta_writer.read_module_hash("code/sample.py"),
            meta_writer.hash_module_content(body),
        )

    def test_stale_hash_regenerates_metadata(self):
        body = "print('changed')\n"
        _layout_project(self.tmp, body, hash_value="deadbeef" * 8)
        meta_calls: list[tuple] = []

        def fake_meta_caller(path, content):
            meta_calls.append((path, content))
            return {
                "name": "sample",
                "type": "function",
                "description": "regen",
                "functions": [{"name": "sample", "inputs": {}, "outputs": "None"}],
            }

        with mock.patch("refresh_registry.TrackFolders") as tf_cls:
            tf_cls.return_value.get_all.return_value = TRACKED
            with mock.patch.object(meta_writer, "TrackFolders") as mw_tf:
                mw_tf.return_value.get_all.return_value = TRACKED
                with mock.patch(
                    "refresh_registry.meta_caller", side_effect=fake_meta_caller
                ):
                    ok, summary = update_registry.update_registry()

        self.assertTrue(ok)
        self.assertEqual(len(meta_calls), 1)
        self.assertIn("regenerated=1", summary)
        sidecar = os.path.join(self.tmp, "agent_memory", "meta", "code", "sample.py.txt")
        self.assertEqual(
            meta_writer.read_module_hash("code/sample.py"),
            meta_writer.hash_module_content(body),
        )


if __name__ == "__main__":
    unittest.main()