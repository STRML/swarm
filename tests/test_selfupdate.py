"""Unit and local-git E2E tests for `swarm selfupdate`."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from swarm import cli, selfupdate


class _FakeDist:
    def __init__(self, installer="", direct_url=None):
        self._installer = installer
        self._direct_url = direct_url

    def read_text(self, name):
        if name == "INSTALLER":
            return self._installer
        if name == "direct_url.json":
            return json.dumps(self._direct_url) if self._direct_url is not None else None
        return None


class SelfUpdateUnitTest(unittest.TestCase):
    def test_detect_install_parses_local_editable_and_non_editable(self):
        dist = _FakeDist("uv\n", {"url": "file:///tmp/swarm-repo", "dir_info": {"editable": True}})
        with mock.patch.object(selfupdate, "_distribution", return_value=dist), \
                mock.patch.object(selfupdate, "_is_uv_tool_env", return_value=False):
            info = selfupdate.detect_install()
        self.assertEqual(info.mode, "local")
        self.assertEqual(info.repo, "/tmp/swarm-repo")
        self.assertTrue(info.editable)
        self.assertEqual(info.installer, "uv")
        self.assertFalse(info.uv_tool)

        dist2 = _FakeDist("pip\n", {"url": "file:///tmp/swarm-repo", "dir_info": {}})
        with mock.patch.object(selfupdate, "_distribution", return_value=dist2), \
                mock.patch.object(selfupdate, "_is_uv_tool_env", return_value=True):
            info2 = selfupdate.detect_install()
        self.assertEqual(info2.mode, "local")
        self.assertFalse(info2.editable)
        self.assertTrue(info2.uv_tool)

    def test_detect_install_parses_vcs_direct_url(self):
        dist = _FakeDist("uv", {
            "url": "https://github.com/STRML/swarm.git",
            "vcs_info": {"vcs": "git", "commit_id": "abc123", "requested_revision": "main"},
        })
        with mock.patch.object(selfupdate, "_distribution", return_value=dist), \
                mock.patch.object(selfupdate, "_is_uv_tool_env", return_value=True):
            info = selfupdate.detect_install()
        self.assertEqual(info.mode, "vcs")
        self.assertEqual(info.vcs_url, "https://github.com/STRML/swarm.git")
        self.assertEqual(info.requested_revision, "main")

    def test_rebuild_command_selects_uv_tool_uv_pip_or_python_pip(self):
        base = dict(mode="local", repo="/tmp/swarm", vcs_url="", requested_revision="", python_exe="/venv/bin/python")
        uv_tool = selfupdate.InstallInfo(**base, editable=False, installer="uv", uv_tool=True)
        self.assertEqual(
            selfupdate.rebuild_command(uv_tool, which=lambda n: "/usr/bin/uv" if n == "uv" else None),
            ["/usr/bin/uv", "tool", "install", "--force", "--reinstall-package", "agent-swarm", "/tmp/swarm"],
        )

        uv_venv = selfupdate.InstallInfo(**base, editable=True, installer="uv", uv_tool=False)
        self.assertEqual(
            selfupdate.rebuild_command(uv_venv, which=lambda n: "/usr/bin/uv" if n == "uv" else None),
            ["/usr/bin/uv", "pip", "install", "--python", "/venv/bin/python",
             "--reinstall-package", "agent-swarm", "-e", "/tmp/swarm"],
        )

        pip_venv = selfupdate.InstallInfo(**base, editable=True, installer="pip", uv_tool=False)
        self.assertEqual(
            selfupdate.rebuild_command(pip_venv, which=lambda _: None, has_pip=True),
            ["/venv/bin/python", "-m", "pip", "install", "-e", "/tmp/swarm"],
        )

        # Fallback to uv when pip is missing from a uv-created venv.
        self.assertEqual(
            selfupdate.rebuild_command(pip_venv, which=lambda n: "/usr/bin/uv" if n == "uv" else None, has_pip=False),
            ["/usr/bin/uv", "pip", "install", "--python", "/venv/bin/python",
             "--reinstall-package", "agent-swarm", "-e", "/tmp/swarm"],
        )

    def test_rebuild_command_rejects_unsafe_vcs_urls_and_revisions(self):
        for url, rev in (
            ("ext::sh -c id", ""),
            ("file:///tmp/evil", ""),
            ("-https://example.com/a.git", ""),
            ("https://example.com/a.git", "--evil"),
            ("https://example.com/a.git", "main branch"),
        ):
            info = selfupdate.InstallInfo(
                mode="vcs", repo="", vcs_url=url, requested_revision=rev,
                editable=False, installer="pip", uv_tool=False, python_exe="/bin/python",
            )
            with self.subTest(url=url, rev=rev), self.assertRaises(ValueError):
                selfupdate.rebuild_command(info, which=lambda _: None, has_pip=True)


class SelfUpdateGitE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        self.seed = os.path.join(self.tmp, "seed")
        self.clone = os.path.join(self.tmp, "clone")
        self._git(None, "init", "--bare", self.origin)
        self._git(None, "clone", self.origin, self.seed)
        self._config_git(self.seed)
        self._write(os.path.join(self.seed, "pyproject.toml"), '[project]\nname = "agent-swarm"\nversion = "0.1.0"\n')
        self._write(os.path.join(self.seed, "README.md"), "v1\n")
        self._git(self.seed, "add", ".")
        self._git(self.seed, "commit", "-m", "initial")
        self._git(self.seed, "push", "-u", "origin", "HEAD")

        self._git(None, "clone", self.origin, self.clone)
        self._config_git(self.clone)
        self.rebuild_calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, path, text):
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def _git(self, cwd, *args):
        res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, f"git {args} failed:\n{res.stdout}\n{res.stderr}")
        return res.stdout.strip()

    def _config_git(self, repo):
        self._git(repo, "config", "user.email", "test@example.com")
        self._git(repo, "config", "user.name", "Test User")

    def _push_upstream_commit(self, msg="second commit", content="v2\n"):
        self._write(os.path.join(self.seed, "README.md"), content)
        self._git(self.seed, "add", "README.md")
        self._git(self.seed, "commit", "-m", msg)
        self._git(self.seed, "push")
        return self._git(self.seed, "rev-parse", "HEAD")

    def _run_cli(self, argv, *, rebuild_rc=0, env_extra=None):
        fake_cmd = [sys.executable, "-c", f"import sys; sys.exit({rebuild_rc})"]
        real_run_cmd = selfupdate._run_cmd

        def intercept_run(cmd, *, cwd=None, timeout=selfupdate.GIT_TIMEOUT):
            if cmd == fake_cmd:
                self.rebuild_calls.append((cmd, cwd))
                return subprocess.CompletedProcess(cmd, rebuild_rc, stdout="built", stderr="build boom" if rebuild_rc else "")
            return real_run_cmd(cmd, cwd=cwd, timeout=timeout)

        out, err = io.StringIO(), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k != "SWARM_AGENT"}
        if env_extra:
            env.update(env_extra)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(selfupdate, "rebuild_command", return_value=fake_cmd), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=intercept_run), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_check_and_selfupdate_pulls_and_rebuilds_ignoring_untracked_files(self):
        before = self._git(self.clone, "rev-parse", "HEAD")
        after = self._push_upstream_commit("add feature")
        # Untracked local dirs (e.g. codemaps/) must not block selfupdate.
        os.makedirs(os.path.join(self.clone, "codemaps"), exist_ok=True)
        self._write(os.path.join(self.clone, "codemaps", "index.md"), "local\n")

        rc, out, _ = self._run_cli(["--json", "selfupdate", "--repo", self.clone, "--check"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["behind"], 1)
        self.assertEqual(data["before"], before)
        self.assertEqual(self.rebuild_calls, [])
        self.assertEqual(self._git(self.clone, "rev-parse", "HEAD"), before)

        rc, out, _ = self._run_cli(["--json", "self-update", "--repo", self.clone])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertTrue(data["updated"])
        self.assertEqual(data["before"], before)
        self.assertEqual(data["after"], after)
        self.assertEqual(len(data["commits"]), 1)
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertEqual(self._git(self.clone, "rev-parse", "HEAD"), after)

        # Running again when already up to date still succeeds and rebuilds cleanly.
        rc, out, _ = self._run_cli(["--json", "selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 0)
        data2 = json.loads(out)
        self.assertFalse(data2["updated"])
        self.assertEqual(len(self.rebuild_calls), 2)

    def test_refuses_dirty_tracked_tree_detached_head_diverged_branch_and_worker_env(self):
        # Worker shell refused with exit 2.
        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone], env_extra={"SWARM_AGENT": "w1"})
        self.assertEqual(rc, 2)
        self.assertIn("workers cannot self-update", err)

        # Dirty tracked file refused.
        self._write(os.path.join(self.clone, "README.md"), "dirty\n")
        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 1)
        self.assertIn("uncommitted changes", err)
        self.assertEqual(self.rebuild_calls, [])
        self._git(self.clone, "checkout", "--", "README.md")

        # Non-fast-forward diverged branch refused.
        self._push_upstream_commit("upstream diverge", "upstream\n")
        self._write(os.path.join(self.clone, "local.txt"), "local\n")
        self._git(self.clone, "add", "local.txt")
        self._git(self.clone, "commit", "-m", "local diverge")
        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 1)
        self.assertIn("git pull --ff-only failed", err)
        self.assertEqual(self.rebuild_calls, [])

        # Detached HEAD refused.
        head = self._git(self.clone, "rev-parse", "HEAD")
        self._git(self.clone, "checkout", "--detach", head)
        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 1)
        self.assertIn("detached HEAD", err)

    def test_refuses_non_swarm_repo_and_reports_rebuild_failure(self):
        other = os.path.join(self.tmp, "other-repo")
        self._git(None, "init", other)
        self._write(os.path.join(other, "pyproject.toml"), '[project]\nname = "other-pkg"\n')
        rc, _, err = self._run_cli(["selfupdate", "--repo", other])
        self.assertEqual(rc, 1)
        self.assertIn("not agent-swarm", err)

        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone], rebuild_rc=1)
        self.assertEqual(rc, 1)
        self.assertIn("rebuild failed", err)


if __name__ == "__main__":
    unittest.main()
