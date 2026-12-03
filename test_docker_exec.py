"""Tests for docker exec shell mode (no live Docker required)."""

import os
import sys
import unittest
from pathlib import Path
from unittest import mock


SOURCE_DIR = Path(__file__).resolve().parent
MODULES_DIR = SOURCE_DIR / "modules"
for path in (str(SOURCE_DIR), str(MODULES_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

os.chdir(SOURCE_DIR.parent)

from modules import docker_exec as de  # noqa: E402


class WrapDockerExecTests(unittest.TestCase):
    def test_wrap_quotes_inner(self):
        wrapped = de.wrap_docker_exec("echo hello world", "mybox")
        self.assertIn("docker exec -i", wrapped)
        self.assertIn("mybox", wrapped)
        self.assertIn("bash -lc", wrapped)
        self.assertIn("'echo hello world'", wrapped)

    def test_wrap_workdir(self):
        wrapped = de.wrap_docker_exec("pwd", "c1", workdir="/workspace")
        self.assertIn("-w /workspace", wrapped)

    def test_no_double_wrap(self):
        inner = "ls"
        once = de.wrap_docker_exec(inner, "c1")
        twice = de.wrap_docker_exec(once, "c1")
        self.assertEqual(once, twice)

    def test_is_docker_wrapped(self):
        self.assertTrue(de.is_docker_wrapped("docker exec -i foo bash -lc ls"))
        self.assertFalse(de.is_docker_wrapped("ls -la"))


class NormalizeShellExecutionTests(unittest.TestCase):
    def test_host_default(self):
        self.assertEqual(de.normalize_shell_execution(None, validate_running=False), {"mode": "host"})
        self.assertEqual(
            de.normalize_shell_execution({}, validate_running=False),
            {"mode": "host"},
        )

    def test_auto_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            de.normalize_shell_execution({"mode": "auto"}, validate_running=False)
        self.assertIn("not implemented", str(ctx.exception).lower())

    def test_docker_requires_container(self):
        with self.assertRaises(ValueError):
            de.normalize_shell_execution({"mode": "docker"}, validate_running=False)

    @mock.patch.object(de, "list_running_containers")
    @mock.patch.object(de, "load_docker_config")
    def test_docker_validates_enabled_running(self, load_cfg, list_running):
        load_cfg.return_value = {
            "enabled_containers": ["web"],
            "default_container": "",
            "workdir_by_container": {},
        }
        list_running.return_value = {
            "success": True,
            "containers": [
                {
                    "id": "abc123",
                    "name": "web",
                    "image": "nginx",
                    "status": "Up",
                    "labels": {},
                    "launch": {"WorkingDir": "/app"},
                }
            ],
        }
        out = de.normalize_shell_execution(
            {"mode": "docker", "container": "web"},
            validate_running=True,
        )
        self.assertEqual(out["mode"], "docker")
        self.assertEqual(out["container"], "web")
        self.assertEqual(out.get("workdir"), "/app")

    @mock.patch.object(de, "list_running_containers")
    @mock.patch.object(de, "load_docker_config")
    def test_docker_rejects_disabled(self, load_cfg, list_running):
        load_cfg.return_value = {
            "enabled_containers": [],
            "default_container": "",
            "workdir_by_container": {},
        }
        list_running.return_value = {
            "success": True,
            "containers": [{"id": "x", "name": "web", "image": "i", "status": "Up"}],
        }
        with self.assertRaises(ValueError):
            de.normalize_shell_execution(
                {"mode": "docker", "container": "web"},
                validate_running=True,
            )


class PreferenceFilterTests(unittest.TestCase):
    @mock.patch.object(de, "list_running_containers")
    @mock.patch.object(de, "load_docker_config")
    def test_picker_only_enabled(self, load_cfg, list_running):
        load_cfg.return_value = {
            "enabled_containers": ["alpha"],
            "default_container": "alpha",
            "workdir_by_container": {"alpha": "/work"},
        }
        list_running.return_value = {
            "success": True,
            "containers": [
                {"id": "1", "name": "alpha", "image": "a", "status": "Up", "launch": {}},
                {"id": "2", "name": "beta", "image": "b", "status": "Up", "launch": {}},
            ],
        }
        out = de.containers_for_job_picker()
        self.assertTrue(out["success"])
        names = [c["name"] for c in out["containers"]]
        self.assertEqual(names, ["alpha"])
        self.assertEqual(out["containers"][0].get("preferred_workdir"), "/work")


class RunShellDockerEnvTests(unittest.TestCase):
    def tearDown(self):
        for key in (de.ENV_SHELL_MODE, de.ENV_DOCKER_CONTAINER, de.ENV_DOCKER_WORKDIR):
            os.environ.pop(key, None)

    def test_maybe_wrap_from_env(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "dev"
        os.environ[de.ENV_DOCKER_WORKDIR] = "/src"
        wrapped = de.maybe_wrap_for_job("pytest -q")
        self.assertTrue(de.is_docker_wrapped(wrapped))
        self.assertIn("dev", wrapped)
        self.assertIn("-w /src", wrapped)

    def test_host_env_no_wrap(self):
        os.environ[de.ENV_SHELL_MODE] = "host"
        cmd = de.maybe_wrap_for_job("echo ok")
        self.assertEqual(cmd, "echo ok")

    @mock.patch("modules.run_shell.subprocess.run")
    def test_run_shell_invokes_wrapper(self, mock_run):
        mock_run.return_value = mock.Mock(returncode=0, stdout="ok", stderr="")
        for key in (de.ENV_SHELL_MODE, de.ENV_DOCKER_CONTAINER, de.ENV_DOCKER_WORKDIR):
            os.environ.pop(key, None)
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "ctr"
        from modules.run_shell import run_shell

        run_shell("echo hi", "run-1")
        called_cmd = mock_run.call_args[0][0]
        self.assertTrue(de.is_docker_wrapped(called_cmd))


if __name__ == "__main__":
    unittest.main()