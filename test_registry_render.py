"""Regression tests for module registry prompt rendering and token bounding."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "modules"))

import gen2_web_gui_tracked as gui


def _module(path, name, description="does a thing", functions=None):
    return {
        "name": name,
        "type": "function",
        "description": description,
        "functions": functions
        if functions is not None
        else [{"name": name, "inputs": {"a": "str"}, "outputs": "dict"}],
        "path": path,
    }


class RegistryRenderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.meta = os.path.join(self.root, "agent_memory", "meta", "code")
        os.makedirs(self.meta)
        self._patches = [
            patch.object(gui, "resolve_project_path", lambda p: Path(self.root) / p),
            patch.object(gui, "relpath", lambda p: os.path.relpath(p, self.root)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    def _write(self, filename, payload):
        path = os.path.join(self.meta, filename)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(payload if isinstance(payload, str) else json.dumps(payload))
        return os.path.relpath(path, self.root)

    def _block(self, mode="compact"):
        files = [
            os.path.relpath(os.path.join(self.meta, name), self.root)
            for name in sorted(os.listdir(self.meta))
        ]
        contexts = [{
            "folder_path": "code",
            "code_type": "py",
            "metadata_path": os.path.relpath(self.meta, self.root),
            "metadata_files": files,
        }]
        with patch.object(gui, "registry_contexts", lambda: contexts):
            return gui.folder_registry_dict("code", mode=mode)

    @staticmethod
    def _entry(block, path):
        """Resolve one module by full path from the directory-keyed `files`."""
        dir_part, _, name = path.rpartition("/")
        return block["files"][dir_part][name]

    @staticmethod
    def _paths(block):
        return {
            f"{dir_part}/{name}" if dir_part != "." else name
            for dir_part, entries in block["files"].items()
            for name in entries
        }

    def test_oversized_entry_survives_instead_of_vanishing(self):
        """A module over the per-entry cap must degrade, not disappear."""
        self._write("ok.py.txt", _module("code/ok.py", "ok"))
        self._write(
            "huge.py.txt",
            _module(
                "code/huge.py",
                "huge",
                description="d" * 65000,
                functions=[{"name": f"f{i}", "inputs": {}, "outputs": ""} for i in range(60)],
            ),
        )

        block = self._block()

        self.assertIn("code", block["files"])
        self.assertEqual(set(block["files"]["code"]), {"huge.py", "ok.py"})
        entry = self._entry(block, "code/huge.py")
        self.assertIsInstance(entry, dict)
        self.assertTrue(entry["functions"])
        self.assertLess(len(entry["description"]), 200)

    def test_non_source_metadata_is_filtered(self):
        self._write("ok.py.txt", _module("code/ok.py", "ok"))
        self._write("init.py.txt", _module("code/__init__.py", "init"))
        self._write("readme.md.txt", _module("code/readme.md", "readme"))
        self._write("asset.css.txt", _module("code/style.css", "style"))
        self._write("side.py.hash", "deadbeef")
        self._write("prose.txt.txt", "not json at all")

        self.assertEqual(self._paths(self._block()), {"code/ok.py", "code/style.css"})

    def test_compact_keeps_function_names_and_full_keeps_prose(self):
        self._write(
            "multi.py.txt",
            _module(
                "code/multi.py",
                "multi",
                functions=[
                    {"name": "alpha", "inputs": {"x": "int", "y": "int"}, "outputs": "int"},
                    {"name": "beta", "inputs": {}, "outputs": "str"},
                ],
            ),
        )

        compact = self._entry(self._block("compact"), "code/multi.py")
        full = self._entry(self._block("full"), "code/multi.py")

        # Compact: every function name present, input names kept, prose dropped.
        self.assertEqual(compact["functions"], [{"alpha": ["x", "y"]}, "beta"])
        self.assertNotIn("type", compact)

        # Full: inputs/outputs prose preserved.
        self.assertEqual(full["functions"][0]["outputs"], "int")
        self.assertEqual(full["functions"][0]["inputs"], {"x": "int", "y": "int"})

    def test_path_not_duplicated_in_entry_body(self):
        self._write("ok.py.txt", _module("code/ok.py", "ok"))

        block = self._block()

        self.assertEqual(set(block["files"]["code"]), {"ok.py"})
        self.assertNotIn("path", self._entry(block, "code/ok.py"))

    def test_shared_directory_listed_once(self):
        """Entries under one directory carry only the file name, not the dir."""
        for name in ("alpha", "beta"):
            self._write(f"{name}.py.txt", _module(f"code/{name}.py", name))
        self._write("nested.py.txt", _module("code/sub/nested.py", "nested"))

        block = self._block()

        self.assertEqual(set(block["files"]), {"code", "code/sub"})
        self.assertEqual(set(block["files"]["code"]), {"alpha.py", "beta.py"})
        self.assertEqual(set(block["files"]["code/sub"]), {"nested.py"})
        # Directory appears once in the serialized payload, not per file.
        rendered = json.dumps(block, separators=(",", ":"))
        self.assertEqual(rendered.count("code/alpha.py"), 0)

    def test_registry_mode_normalization(self):
        self.assertEqual(gui.normalize_registry_mode("full"), "full")
        self.assertEqual(gui.normalize_registry_mode("COMPACT"), "compact")
        self.assertEqual(gui.normalize_registry_mode("bogus"), "compact")
        self.assertEqual(gui.normalize_registry_mode(None), "compact")

    def test_compact_is_smaller_than_full(self):
        for i in range(20):
            self._write(
                f"m{i}.py.txt",
                _module(f"code/m{i}.py", f"m{i}", description="x" * 200),
            )

        files = [
            os.path.relpath(os.path.join(self.meta, name), self.root)
            for name in sorted(os.listdir(self.meta))
        ]
        contexts = [{
            "folder_path": "code",
            "code_type": "py",
            "metadata_path": os.path.relpath(self.meta, self.root),
            "metadata_files": files,
        }]
        with patch.object(gui, "registry_contexts", lambda: contexts):
            compact = gui.render_module_registry(["code"], mode="compact")
            full = gui.render_module_registry(["code"], mode="full")

        self.assertLess(len(compact), len(full))


if __name__ == "__main__":
    unittest.main(verbosity=2)
