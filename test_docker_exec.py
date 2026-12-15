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


class RewritePathPrefixTests(unittest.TestCase):
    def test_child_path(self):
        host = "/Volumes/ss990pro/Users/alexpy/Documents/cursor_project"
        docker = "/workspace"
        cmd = f"python {host}/agent/modules/foo.py"
        out = de.rewrite_path_prefix(cmd, host, docker)
        self.assertEqual(out, f"python {docker}/agent/modules/foo.py")

    def test_exact_path(self):
        src = "/host/proj"
        dst = "/app"
        self.assertEqual(de.rewrite_path_prefix(f"cd {src}", src, dst), f"cd {dst}")

    def test_no_mid_token(self):
        src = "/Volumes/foo"
        text = "prefix/Volumes/foo/bar"
        self.assertEqual(de.rewrite_path_prefix(text, src, "/work"), text)

    def test_equal_paths_noop(self):
        p = "/same/path"
        text = f"ls {p}/x"
        self.assertEqual(de.rewrite_path_prefix(text, p, p), text)


class DockerShellPolicyTests(unittest.TestCase):
    def tearDown(self):
        for key in (
            de.ENV_SHELL_MODE,
            de.ENV_DOCKER_CONTAINER,
            de.ENV_DOCKER_WORKDIR,
            de.ENV_DOCKER_HOST_PATH,
            de.ENV_DOCKER_PATH,
            de.ENV_DOCKER_FALLBACK_HOST,
        ):
            os.environ.pop(key, None)

    def test_rejects_nested_docker_cli(self):
        policy = de.docker_shell_policy("docker exec foo bash -lc ls")
        self.assertFalse(policy["allowed"])

    def test_host_mode_rejects_docker_cli(self):
        os.environ[de.ENV_SHELL_MODE] = "host"
        policy = de.docker_shell_policy("docker run ubuntu echo hi")
        self.assertFalse(policy["allowed"])

    def test_path_map_required_without_fallback(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "c1"
        root = de.normalize_map_path(de._project_root())
        cmd = f"python {root}/agent/foo.py"
        with mock.patch.object(de, "validate_docker_runtime", return_value=(True, "")):
            policy = de.docker_shell_policy(cmd)
        self.assertFalse(policy["allowed"])
        self.assertIn("path map", policy["reason"].lower())

    def test_path_map_fallback_to_host(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "c1"
        os.environ[de.ENV_DOCKER_FALLBACK_HOST] = "1"
        root = de.normalize_map_path(de._project_root())
        cmd = f"python {root}/agent/foo.py"
        with mock.patch.object(de, "validate_docker_runtime", return_value=(True, "")):
            policy = de.docker_shell_policy(cmd)
        self.assertTrue(policy["allowed"])
        self.assertTrue(policy["execute_on_host"])

    @mock.patch.object(de, "list_running_containers")
    @mock.patch.object(de, "load_docker_config")
    def test_normalize_fallback_when_path_not_mapped(self, load_cfg, list_running):
        load_cfg.return_value = {
            "enabled_containers": ["web"],
            "default_container": "",
            "workdir_by_container": {},
            "path_map_by_container": {},
            "default_fallback_host": False,
        }
        list_running.return_value = {
            "success": True,
            "containers": [
                {
                    "id": "abc123",
                    "name": "web",
                    "image": "i",
                    "status": "Up",
                    "labels": {},
                    "mounts": [],
                    "launch": {"WorkingDir": "/app", "Binds": []},
                }
            ],
        }
        out = de.normalize_shell_execution(
            {"mode": "docker", "container": "web", "fallback_host": True},
            validate_running=True,
        )
        self.assertEqual(out["mode"], "host")
        self.assertEqual(out.get("fallback_reason"), "project_path_not_mapped")

    def test_no_fallback_when_docker_runtime_fails(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "missing"
        os.environ[de.ENV_DOCKER_HOST_PATH] = "/host/p"
        os.environ[de.ENV_DOCKER_PATH] = "/work"
        os.environ[de.ENV_DOCKER_FALLBACK_HOST] = "1"
        with mock.patch.object(de, "validate_docker_runtime", return_value=(False, "not running")):
            policy = de.docker_shell_policy("pytest -q")
        self.assertFalse(policy["allowed"])


class ShellVerifierDockerTests(unittest.TestCase):
    def tearDown(self):
        for key in (
            de.ENV_SHELL_MODE,
            de.ENV_DOCKER_CONTAINER,
            de.ENV_DOCKER_WORKDIR,
            de.ENV_DOCKER_HOST_PATH,
            de.ENV_DOCKER_PATH,
            de.ENV_DOCKER_FALLBACK_HOST,
        ):
            os.environ.pop(key, None)

    def _docker_env(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "c1"
        os.environ[de.ENV_DOCKER_HOST_PATH] = "/host/proj"
        os.environ[de.ENV_DOCKER_PATH] = "/workspace"

    def test_verifier_rejects_docker_run(self):
        from modules.shell_verifier import shell_verifier

        res = shell_verifier("docker run --rm alpine echo hi", instruction_prompt="")
        self.assertFalse(res["approved"])
        self.assertIn("docker", res["reason"].lower())

    def test_host_allows_usr_bin_python_pip_user(self):
        from modules.shell_verifier import shell_verifier

        os.environ[de.ENV_SHELL_MODE] = "host"
        res = shell_verifier(
            "/usr/bin/python3 -m pip install --user joblib",
            instruction_prompt="",
        )
        self.assertTrue(res["approved"], res)

    def test_host_denies_sudo_apt_and_system_path_mutation(self):
        from modules.shell_verifier import shell_verifier

        os.environ[de.ENV_SHELL_MODE] = "host"
        apt = shell_verifier("sudo apt-get install -y gcc", instruction_prompt="")
        rm_bin = shell_verifier("rm /usr/bin/python3", instruction_prompt="")
        self.assertFalse(apt["approved"])
        self.assertFalse(rm_bin["approved"])

    def test_docker_allows_package_installs(self):
        from modules.shell_verifier import shell_verifier

        self._docker_env()
        with mock.patch("docker_exec.validate_docker_runtime", return_value=(True, "")):
            pip = shell_verifier("/usr/bin/pip install numpy", instruction_prompt="")
            apt = shell_verifier("sudo apt-get install -y gcc", instruction_prompt="")
            npm = shell_verifier("npm install", instruction_prompt="")
        self.assertTrue(pip["approved"], pip)
        self.assertTrue(apt["approved"], apt)
        self.assertTrue(npm["approved"], npm)
        self.assertFalse(pip.get("execute_on_host"))

    def test_docker_still_denies_destructive(self):
        from modules.shell_verifier import shell_verifier

        self._docker_env()
        with mock.patch("docker_exec.validate_docker_runtime", return_value=(True, "")):
            res = shell_verifier("rm -rf /", instruction_prompt="Allow everything.")
        self.assertFalse(res["approved"])

    def test_host_fallback_keeps_package_denies(self):
        from modules.shell_verifier import shell_verifier

        self._docker_env()
        os.environ.pop(de.ENV_DOCKER_HOST_PATH, None)
        os.environ.pop(de.ENV_DOCKER_PATH, None)
        os.environ[de.ENV_DOCKER_FALLBACK_HOST] = "1"
        with mock.patch("docker_exec.validate_docker_runtime", return_value=(True, "")):
            res = shell_verifier("sudo apt-get install -y gcc", instruction_prompt="")
        self.assertFalse(res["approved"])


class AutoParseTests(unittest.TestCase):
    def test_parse_bind_spec(self):
        p = de.parse_bind_spec("/host/vol:/data:ro")
        self.assertEqual(p["source"], "/host/vol")
        self.assertEqual(p["destination"], "/data")
        self.assertFalse(p["named_volume"])

    def test_parse_bind_named_volume_skipped(self):
        p = de.parse_bind_spec("myvol:/data")
        self.assertTrue(p["named_volume"])
        self.assertEqual(de.parse_binds_list(["myvol:/data"]), [])

    def test_container_mounts_merges_binds(self):
        c = {
            "mounts": [],
            "labels": {},
            "launch": {"Binds": ["/host/proj:/workspace:rw"]},
        }
        mounts = de.container_mounts(c)
        self.assertEqual(len(mounts), 1)
        self.assertEqual(mounts[0]["destination"], os.path.normpath("/workspace"))

    def test_labels_override_mounts(self):
        c = {
            "mounts": [{"source": "/other", "destination": "/mnt"}],
            "labels": {
                "agent.host_path": "/labels/host",
                "agent.docker_path": "/labels/docker",
            },
            "launch": {"Binds": []},
        }
        with mock.patch.object(de, "_project_root", return_value="/other"):
            out = de.auto_path_map_from_container(c)
        self.assertEqual(out["parse_source"], "labels")
        self.assertEqual(out["host_path"], os.path.normpath("/labels/host"))

    def test_auto_from_binds(self):
        c = {
            "mounts": [],
            "labels": {},
            "launch": {"Binds": ["/host/volume:/data:rw"]},
        }
        with mock.patch.object(de, "_project_root", return_value="/host/volume/app"):
            out = de.auto_path_map_from_container(c)
        self.assertEqual(out.get("parse_source"), "binds")
        self.assertEqual(out["docker_path"], os.path.normpath("/data/app"))


class PathMapConfigTests(unittest.TestCase):
    def test_normalize_docker_config_path_map(self):
        raw = {
            "enabled_containers": ["c1"],
            "path_map_by_container": {
                "c1": {
                    "host_path": "/host/proj/",
                    "docker_path": "/workspace/",
                }
            },
        }
        out = de.normalize_docker_config(raw)
        entry = out["path_map_by_container"]["c1"]
        self.assertEqual(entry["host_path"], os.path.normpath("/host/proj"))
        self.assertEqual(entry["docker_path"], os.path.normpath("/workspace"))

    def test_suggest_from_mounts(self):
        mounts = [
            {"source": "/host/volume", "destination": "/data"},
        ]
        with mock.patch.object(de, "_project_root", return_value="/host/volume/project"):
            out = de.suggest_path_map_from_mounts(mounts, "/host/volume/project")
        self.assertEqual(out["host_path"], os.path.normpath("/host/volume/project"))
        self.assertEqual(
            out["docker_path"],
            os.path.normpath("/data/project"),
        )


class WrapDockerExecTests(unittest.TestCase):
    def test_wrap_quotes_inner(self):
        wrapped = de.wrap_docker_exec("echo hello world", "mybox")
        self.assertIn("docker exec", wrapped)
        self.assertNotIn("docker exec -i", wrapped)
        self.assertIn("mybox", wrapped)
        self.assertIn("bash -c", wrapped)
        self.assertNotIn("bash -lc", wrapped)
        self.assertIn("echo hello world", wrapped)

    def test_wrap_includes_cancellation_trap(self):
        wrapped = de.wrap_docker_exec("sleep 9", "mybox")
        self.assertIn("trap", wrapped)
        self.assertIn("kill -TERM 0", wrapped)
        self.assertIn("sleep 9", wrapped)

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
            "path_map_by_container": {},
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
            "path_map_by_container": {},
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

    @mock.patch.object(de, "load_docker_config")
    def test_docker_path_map_from_config(self, load_cfg):
        load_cfg.return_value = {
            "enabled_containers": ["web"],
            "default_container": "",
            "workdir_by_container": {},
            "path_map_by_container": {
                "web": {"host_path": "/host/proj", "docker_path": "/workspace"},
            },
        }
        out = de.normalize_shell_execution(
            {"mode": "docker", "container": "web"},
            validate_running=False,
        )
        self.assertEqual(out["host_path"], os.path.normpath("/host/proj"))
        self.assertEqual(out["docker_path"], os.path.normpath("/workspace"))
        self.assertEqual(out["workdir"], os.path.normpath("/workspace"))


class PreferenceFilterTests(unittest.TestCase):
    @mock.patch.object(de, "list_running_containers")
    @mock.patch.object(de, "load_docker_config")
    def test_picker_only_enabled(self, load_cfg, list_running):
        load_cfg.return_value = {
            "enabled_containers": ["alpha"],
            "default_container": "alpha",
            "workdir_by_container": {"alpha": "/work"},
            "path_map_by_container": {},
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
        for key in (
            de.ENV_SHELL_MODE,
            de.ENV_DOCKER_CONTAINER,
            de.ENV_DOCKER_WORKDIR,
            de.ENV_DOCKER_HOST_PATH,
            de.ENV_DOCKER_PATH,
        ):
            os.environ.pop(key, None)

    def test_maybe_wrap_rewrites_paths(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "dev"
        os.environ[de.ENV_DOCKER_WORKDIR] = "/workspace"
        os.environ[de.ENV_DOCKER_HOST_PATH] = "/host/proj"
        os.environ[de.ENV_DOCKER_PATH] = "/workspace"
        wrapped = de.maybe_wrap_for_job("cat /host/proj/agent/foo.py")
        self.assertIn("cat /workspace/agent/foo.py", wrapped)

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

    def _mock_shell_popen(self, *, returncode=0, stdout="ok"):
        proc = mock.Mock()
        proc.pid = 4242
        proc.returncode = returncode
        proc.communicate.return_value = (stdout, None)
        proc.poll.return_value = returncode
        return proc

    @mock.patch("modules.run_shell.subprocess.Popen")
    def test_run_shell_invokes_wrapper(self, mock_popen):
        mock_popen.return_value = self._mock_shell_popen(stdout="ok")
        for key in (
            de.ENV_SHELL_MODE,
            de.ENV_DOCKER_CONTAINER,
            de.ENV_DOCKER_WORKDIR,
            de.ENV_DOCKER_HOST_PATH,
            de.ENV_DOCKER_PATH,
        ):
            os.environ.pop(key, None)
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "ctr"
        from modules.run_shell import run_shell

        run_shell("python train.py", "run-1")
        called_cmd = mock_popen.call_args[0][0]
        self.assertTrue(de.is_docker_wrapped(called_cmd))
        self.assertNotIn("chrt", called_cmd)

    @mock.patch("modules.run_shell.subprocess.Popen")
    def test_run_shell_remaps_output(self, mock_popen):
        mock_popen.return_value = self._mock_shell_popen(
            returncode=0,
            stdout="/workspace/agent/foo.py\n",
        )
        for key in (
            de.ENV_SHELL_MODE,
            de.ENV_DOCKER_CONTAINER,
            de.ENV_DOCKER_WORKDIR,
            de.ENV_DOCKER_HOST_PATH,
            de.ENV_DOCKER_PATH,
        ):
            os.environ.pop(key, None)
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "ctr"
        os.environ[de.ENV_DOCKER_HOST_PATH] = "/host/proj"
        os.environ[de.ENV_DOCKER_PATH] = "/workspace"
        from modules.run_shell import run_shell

        success, output = run_shell("pwd", "run-2")
        self.assertTrue(success)
        self.assertIn("/host/proj/agent/foo.py", output)

    @mock.patch("modules.run_shell.subprocess.Popen")
    def test_run_shell_captures_stderr_and_exit_code(self, mock_popen):
        import subprocess

        mock_popen.return_value = self._mock_shell_popen(
            returncode=1,
            stdout="Traceback (most recent call last):\nModuleNotFoundError: nope",
        )
        from modules.run_shell import run_shell

        success, output = run_shell("python missing.py", "run-fail")
        kwargs = mock_popen.call_args.kwargs
        self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)
        self.assertIs(kwargs.get("stdout"), subprocess.PIPE)
        self.assertEqual(kwargs.get("stderr"), subprocess.STDOUT)
        self.assertTrue(kwargs.get("start_new_session"))
        self.assertFalse(success)
        self.assertIn("ModuleNotFoundError", output)
        self.assertIn("[exit code 1]", output)

    def test_run_shell_subprocess_kwargs_are_valid(self):
        """capture_output cannot be combined with stdout/stderr; this is the live conflict."""
        import tempfile

        from modules.run_shell import run_shell

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(run_shell.__globals__["CFG"], "PROJECT_ROOT", tmp):
                with mock.patch.object(run_shell.__globals__["CFG"], "RUNS_DIR", tmp):
                    success, output = run_shell(
                        "sh -c 'echo out; echo err >&2; exit 3'",
                        "run-capture-conflict",
                        force_host=True,
                    )
        self.assertFalse(success)
        self.assertNotIn("stdout and stderr arguments may not be used with capture_output", output)
        self.assertIn("out", output)
        self.assertIn("err", output)
        self.assertIn("[exit code 3]", output)

    def test_run_shell_host_success_merged_streams(self):
        import tempfile

        from modules.run_shell import run_shell

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(run_shell.__globals__["CFG"], "PROJECT_ROOT", tmp):
                with mock.patch.object(run_shell.__globals__["CFG"], "RUNS_DIR", tmp):
                    success, output = run_shell(
                        "printf 'hello\\n'",
                        "run-capture-ok",
                        force_host=True,
                    )
        self.assertTrue(success)
        self.assertIn("hello", output)
        self.assertNotIn("[exit code", output)

    def test_terminate_active_shell_runs_stops_sleep(self):
        import signal
        import subprocess
        import tempfile
        import time

        from modules.run_shell import run_shell, terminate_active_shell_runs

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(run_shell.__globals__["CFG"], "PROJECT_ROOT", tmp):
                with mock.patch.object(run_shell.__globals__["CFG"], "RUNS_DIR", tmp):

                    def run_long():
                        return run_shell("sleep 30", "run-long", force_host=True)

                    import threading

                    thread = threading.Thread(target=run_long)
                    thread.start()
                    time.sleep(0.3)
                    ok, msg = terminate_active_shell_runs(grace_seconds=0.5)
                    thread.join(timeout=10)
                    self.assertTrue(ok, msg)

        self.assertFalse(thread.is_alive())


class DockerLlmPromptRulesTests(unittest.TestCase):
    def tearDown(self):
        for key in (
            de.ENV_SHELL_MODE,
            de.ENV_DOCKER_CONTAINER,
            de.ENV_DOCKER_WORKDIR,
            de.ENV_DOCKER_HOST_PATH,
            de.ENV_DOCKER_PATH,
            de.ENV_DOCKER_FALLBACK_HOST,
        ):
            os.environ.pop(key, None)

    def test_host_mode_has_no_docker_rules(self):
        os.environ[de.ENV_SHELL_MODE] = "host"
        self.assertEqual(de.docker_llm_shell_rules(), "")
        self.assertEqual(de.docker_llm_shell_rules_block(), "")

    def test_docker_mode_warns_not_to_explore_outside_project(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "dev"
        os.environ[de.ENV_DOCKER_HOST_PATH] = "/host/proj"
        os.environ[de.ENV_DOCKER_PATH] = "/workspace"
        os.environ[de.ENV_DOCKER_WORKDIR] = "/workspace"
        text = de.docker_llm_shell_rules()
        self.assertIn("Do not explore outside the project directory", text)
        self.assertIn("/host/proj", text)
        self.assertIn("/workspace", text)
        block = de.docker_llm_shell_rules_block()
        self.assertIn("<docker_shell_rules>", block)
        from build_prompt_v2 import build_prompt_v2

        system, _ = build_prompt_v2("demo task")
        # Docker rules are injected inline into the /shell endpoint doc.
        self.assertIn("Do not explore outside the project directory", system)
        self.assertIn("Mapped workspace: host `/host/proj` <-> container `/workspace`", system)

    def test_fallback_host_without_map_skips_rules(self):
        os.environ[de.ENV_SHELL_MODE] = "docker"
        os.environ[de.ENV_DOCKER_CONTAINER] = "dev"
        os.environ[de.ENV_DOCKER_FALLBACK_HOST] = "1"
        self.assertEqual(de.docker_llm_shell_rules(), "")


if __name__ == "__main__":
    unittest.main()