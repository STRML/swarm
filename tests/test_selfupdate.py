"""Unit and local-git E2E tests for `thebees selfupdate`."""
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

from thebees import cli, selfupdate


class _FakeDist:
    def __init__(self, installer="", direct_url=None, name="thebees"):
        self._installer = installer
        self._direct_url = direct_url
        self.metadata = {"Name": name}

    def read_text(self, name):
        if name == "INSTALLER":
            return self._installer
        if name == "direct_url.json":
            return json.dumps(self._direct_url) if self._direct_url is not None else None
        return None


class SelfUpdateUnitTest(unittest.TestCase):
    def setUp(self):
        installer = mock.patch.object(selfupdate.swarm_alias, "install_swarm_alias", return_value=None)
        installer.start()
        self.addCleanup(installer.stop)

    def test_detect_install_parses_local_editable_non_editable_spaces_and_ignores_archive_urls(self):
        dist = _FakeDist("uv\n", {"url": "file://localhost/tmp/my%20thebees%20repo", "dir_info": {"editable": True}})
        with mock.patch.object(selfupdate, "_distribution", return_value=dist), \
                mock.patch.object(selfupdate, "_is_uv_tool_env", return_value=False):
            info = selfupdate.detect_install()
        self.assertEqual(info.mode, "local")
        self.assertEqual(info.repo, "/tmp/my thebees repo")
        self.assertTrue(info.editable)
        self.assertEqual(info.installer, "uv")
        self.assertFalse(info.uv_tool)

        dist2 = _FakeDist("pip\n", {"url": "file:///tmp/thebees-repo", "dir_info": {}})
        with mock.patch.object(selfupdate, "_distribution", return_value=dist2), \
                mock.patch.object(selfupdate, "_is_uv_tool_env", return_value=True):
            info2 = selfupdate.detect_install()
        self.assertEqual(info2.mode, "local")
        self.assertFalse(info2.editable)
        self.assertTrue(info2.uv_tool)

        # A local wheel (`archive_info` instead of `dir_info`) is NOT treated as a git checkout.
        wheel_dist = _FakeDist("pip\n", {"url": "file:///tmp/thebees-0.1.0.whl", "archive_info": {}})
        with mock.patch.object(selfupdate, "_distribution", return_value=wheel_dist), \
                mock.patch.object(selfupdate, "_checkout_from_source_tree", return_value=""):
            info3 = selfupdate.detect_install()
        self.assertEqual(info3.mode, "")
        self.assertEqual(info3.repo, "")

    def test_distribution_prefers_dist_info_over_shadowed_egg_info(self):
        egg = _FakeDist(installer="", direct_url=None)
        dist = _FakeDist(installer="uv\n", direct_url={"url": "file:///tmp/repo", "dir_info": {"editable": True}})
        with mock.patch.object(selfupdate.importlib.metadata, "distributions", return_value=[egg, dist]):
            picked = selfupdate._distribution()
        self.assertIs(picked, dist)

    def test_detect_install_falls_back_to_source_tree_and_handles_vcs_direct_url(self):
        with mock.patch.object(selfupdate, "_distribution", return_value=None), \
                mock.patch.object(selfupdate, "_checkout_from_source_tree", return_value="/tmp/src-tree"):
            info = selfupdate.detect_install()
        self.assertEqual(info.mode, "local")
        self.assertEqual(info.repo, "/tmp/src-tree")
        self.assertTrue(info.editable)

        dist = _FakeDist("pip", {
            "url": "https://github.com/STRML/thebees.git",
            "vcs_info": {"vcs": "git", "commit_id": "abc123", "requested_revision": "main"},
        })
        with mock.patch.object(selfupdate, "_distribution", return_value=dist), \
                mock.patch.object(selfupdate, "_is_uv_tool_env", return_value=False):
            info_vcs = selfupdate.detect_install()
        self.assertEqual(info_vcs.mode, "vcs")
        self.assertEqual(info_vcs.vcs_url, "https://github.com/STRML/thebees.git")
        self.assertEqual(info_vcs.requested_revision, "main")

    def test_rebuild_command_selects_uv_tool_uv_pip_and_pip_with_vcs_force_reinstall(self):
        base = dict(
            mode="local", repo="/tmp/thebees", vcs_url="", requested_revision="", commit_id="",
            python_exe="/venv/bin/python",
        )
        uv_tool = selfupdate.InstallInfo(**base, editable=False, installer="uv", uv_tool=True)
        self.assertEqual(
            selfupdate.rebuild_command(uv_tool, which=lambda n: "/usr/bin/uv" if n == "uv" else None),
            ["/usr/bin/uv", "tool", "install", "--force", "--reinstall-package", "thebees", "/tmp/thebees"],
        )

        uv_venv = selfupdate.InstallInfo(**base, editable=True, installer="uv", uv_tool=False)
        self.assertEqual(
            selfupdate.rebuild_command(uv_venv, which=lambda n: "/usr/bin/uv" if n == "uv" else None),
            ["/usr/bin/uv", "pip", "install", "--python", "/venv/bin/python",
             "--reinstall-package", "thebees", "-e", "/tmp/thebees"],
        )

        pip_venv = selfupdate.InstallInfo(**base, editable=True, installer="pip", uv_tool=False)
        self.assertEqual(
            selfupdate.rebuild_command(pip_venv, which=lambda _: None, has_pip=True),
            ["/venv/bin/python", "-m", "pip", "install", "-e", "/tmp/thebees"],
        )

        # Remote VCS install with pip MUST pass --force-reinstall because version stays 0.1.0.
        pip_vcs = selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://github.com/STRML/thebees.git", requested_revision="main",
            commit_id="1111111", editable=False, installer="pip", uv_tool=False, python_exe="/venv/bin/python",
        )
        self.assertEqual(
            selfupdate.rebuild_command(pip_vcs, which=lambda _: None, has_pip=True),
            ["/venv/bin/python", "-m", "pip", "install", "--upgrade", "--force-reinstall",
             "git+https://github.com/STRML/thebees.git@main"],
        )

        # Fallback to uv when pip is missing from a uv-created venv.
        self.assertEqual(
            selfupdate.rebuild_command(pip_venv, which=lambda n: "/usr/bin/uv" if n == "uv" else None, has_pip=False),
            ["/usr/bin/uv", "pip", "install", "--python", "/venv/bin/python",
             "--reinstall-package", "thebees", "-e", "/tmp/thebees"],
        )

    def test_rebuild_command_rejects_unsafe_vcs_urls_and_revisions(self):
        for url, rev in (
            ("ext::sh -c id", ""),
            ("git::ext::sh -c id", ""),
            ("https:foo", ""),
            ("file:///tmp/evil", ""),
            ("-https://example.com/a.git", ""),
            ("https://example.com/a b.git", ""),
            ("https://example.com/a.git", "--evil"),
            ("https://example.com/a.git", "main branch"),
        ):
            info = selfupdate.InstallInfo(
                mode="vcs", repo="", vcs_url=url, requested_revision=rev, commit_id="",
                editable=False, installer="pip", uv_tool=False, python_exe="/bin/python",
            )
            with self.subTest(url=url, rev=rev), self.assertRaises(ValueError):
                selfupdate.rebuild_command(info, which=lambda _: None, has_pip=True)

    def test_vcs_mode_run_check_ls_remote_pinned_warning_and_rebuild(self):
        info = selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://github.com/STRML/thebees.git", requested_revision="main",
            commit_id="1111111111111111111111111111111111111111",
            editable=False, installer="pip", uv_tool=False, python_exe=sys.executable,
        )
        calls = []

        def fake_run(cmd, *, cwd=None, timeout=selfupdate.GIT_TIMEOUT, env=None):
            calls.append(cmd)
            if cmd[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="2222222222222222222222222222222222222222\trefs/heads/main\n", stderr="",
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        out = io.StringIO()
        with mock.patch.object(selfupdate, "detect_install", return_value=info), \
                mock.patch.object(selfupdate, "_has_pip_module", return_value=True), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=fake_run), \
                mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}, clear=True), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["--json", "selfupdate", "--check"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["git", "ls-remote"])
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["mode"], "vcs")
        self.assertTrue(payload["update_available"])
        self.assertEqual(payload["remote"], "2222222222222222222222222222222222222222")

        # Pinned SHA warns user in output.
        pinned = selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://github.com/STRML/thebees.git",
            requested_revision="1111111111111111111111111111111111111111",
            commit_id="1111111111111111111111111111111111111111",
            editable=False, installer="pip", uv_tool=False, python_exe=sys.executable,
        )
        out = io.StringIO()
        with mock.patch.object(selfupdate, "detect_install", return_value=pinned), \
                mock.patch.object(selfupdate, "_has_pip_module", return_value=True), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=fake_run), \
                mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}, clear=True), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["selfupdate"])
        self.assertEqual(rc, 0)
        self.assertIn("pinned to revision", out.getvalue())

        calls.clear()
        out = io.StringIO()
        with mock.patch.object(selfupdate, "detect_install", return_value=info), \
                mock.patch.object(selfupdate, "_has_pip_module", return_value=True), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=fake_run), \
                mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}, clear=True), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["selfupdate"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("--force-reinstall", calls[0])
        self.assertIn("source:  git+https://github.com/STRML/thebees.git@main", out.getvalue())

    def test_project_name_ignores_comments_and_other_sections_with_and_without_tomllib(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        comment_only = os.path.join(tmp, "comment.toml")
        with open(comment_only, "w", encoding="utf-8") as f:
            f.write('# name = "thebees"\n[tool.other]\nname = "thebees"\n[project]\nname = "other"\n')
        valid = os.path.join(tmp, "valid.toml")
        with open(valid, "w", encoding="utf-8") as f:
            f.write('[project]\nname="thebees"\n')
        for mod in (selfupdate.tomllib, None):
            with mock.patch.object(selfupdate, "tomllib", mod):
                self.assertEqual(selfupdate._project_name(comment_only), "other")
                self.assertEqual(selfupdate._project_name(valid), "thebees")


class SelfUpdateGitE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin.git")
        self.seed = os.path.join(self.tmp, "seed")
        self.clone = os.path.join(self.tmp, "clone")
        self._git(None, "init", "--bare", self.origin)
        self._git(None, "clone", self.origin, self.seed)
        self._config_git(self.seed)
        self._write(os.path.join(self.seed, "pyproject.toml"), '[project]\nname = "thebees"\nversion = "0.1.0"\n')
        self._write(os.path.join(self.seed, "README.md"), "v1\n")
        self._git(self.seed, "add", ".")
        self._git(self.seed, "commit", "-m", "initial")
        self._git(self.seed, "push", "-u", "origin", "HEAD")

        self._git(None, "clone", self.origin, self.clone)
        self._config_git(self.clone)
        self.rebuild_calls = []
        installer = mock.patch.object(selfupdate.swarm_alias, "install_swarm_alias", return_value=None)
        installer.start()
        self.addCleanup(installer.stop)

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

        def intercept_run(cmd, *, cwd=None, timeout=selfupdate.GIT_TIMEOUT, env=None):
            if cmd == fake_cmd:
                self.rebuild_calls.append((cmd, cwd))
                return subprocess.CompletedProcess(cmd, rebuild_rc, stdout="built", stderr="build boom" if rebuild_rc else "")
            return real_run_cmd(cmd, cwd=cwd, timeout=timeout, env=env)

        out, err = io.StringIO(), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}
        env.update(HOME=os.path.join(self.tmp, "home"), XDG_STATE_HOME=os.path.join(self.tmp, "state"))
        os.makedirs(env["HOME"], exist_ok=True)
        os.makedirs(env["XDG_STATE_HOME"], exist_ok=True)
        if env_extra:
            env.update(env_extra)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(selfupdate, "rebuild_command", return_value=fake_cmd), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=intercept_run), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_check_and_selfupdate_pulls_and_rebuilds_ignoring_untracked_and_ambient_git_dir(self):
        before = self._git(self.clone, "rev-parse", "HEAD")
        after = self._push_upstream_commit("add feature")
        os.makedirs(os.path.join(self.clone, "codemaps"), exist_ok=True)
        self._write(os.path.join(self.clone, "codemaps", "index.md"), "local\n")

        # Ambient GIT_DIR must not hijack `git -C <repo>`.
        rc, out, _ = self._run_cli(
            ["--json", "selfupdate", "--repo", self.clone, "--check"],
            env_extra={"GIT_DIR": "/nonexistent/gitdir"},
        )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["behind"], 1)
        self.assertEqual(data["before"], before)
        self.assertEqual(self.rebuild_calls, [])
        self.assertEqual(self._git(self.clone, "rev-parse", "HEAD"), before)

        rc, out, _ = self._run_cli(["self-update", "--repo", self.clone])
        self.assertEqual(rc, 0)
        self.assertIn(f"{before[:7]} -> {after[:7]} (1 commit(s))", out)
        self.assertIn("running workers reload automatically", out)
        self.assertEqual(len(self.rebuild_calls), 1)
        self.assertEqual(self._git(self.clone, "rev-parse", "HEAD"), after)

        # Running again when already up to date still succeeds and rebuilds cleanly.
        rc, out, _ = self._run_cli(["--json", "selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 0)
        data2 = json.loads(out)
        self.assertFalse(data2["updated"])
        self.assertEqual(data2["commit_count"], 0)
        self.assertEqual(len(self.rebuild_calls), 2)

    def test_pull_reports_true_commit_count_when_more_than_20_commits_pulled(self):
        for i in range(23):
            self._write(os.path.join(self.seed, "README.md"), f"rev {i}\n")
            self._git(self.seed, "add", "README.md")
            self._git(self.seed, "commit", "-m", f"commit {i}")
        self._git(self.seed, "push")

        rc, out, _ = self._run_cli(["selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 0)
        self.assertIn("(23 commit(s))", out)
        self.assertIn("... and 3 more", out)

    def test_refuses_dirty_staged_detached_no_upstream_diverged_empty_repo_and_worker_env(self):
        # Worker shell refused with exit 2.
        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone], env_extra={"THEBEES_AGENT": "w1"})
        self.assertEqual(rc, 2)
        self.assertIn("workers cannot self-update", err)

        # Empty --repo refused with exit 2.
        rc, _, err = self._run_cli(["selfupdate", "--repo", ""])
        self.assertEqual(rc, 2)
        self.assertIn("--repo cannot be empty", err)

        # Staged-only new file refused.
        self._write(os.path.join(self.clone, "staged.txt"), "staged\n")
        self._git(self.clone, "add", "staged.txt")
        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 1)
        self.assertIn("uncommitted changes", err)
        self._git(self.clone, "rm", "-f", "staged.txt")

        # Branch with no upstream refused.
        self._git(self.clone, "checkout", "-b", "no-upstream")
        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 1)
        self.assertIn("no upstream configured", err)
        self._git(self.clone, "checkout", "-")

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

    def test_refuses_non_thebees_repo_and_reports_rebuild_failure(self):
        other = os.path.join(self.tmp, "other-repo")
        self._git(None, "init", other)
        self._write(os.path.join(other, "pyproject.toml"), '# name = "thebees"\n[project]\nname = "other-pkg"\n')
        rc, _, err = self._run_cli(["selfupdate", "--repo", other])
        self.assertEqual(rc, 1)
        self.assertIn("not thebees", err)

        rc, _, err = self._run_cli(["selfupdate", "--repo", self.clone], rebuild_rc=1)
        self.assertEqual(rc, 1)
        self.assertIn("rebuild failed", err)

    def test_check_fails_instead_of_reporting_up_to_date_when_rev_list_fails(self):
        real_git = selfupdate._git

        def failing_rev_list(repo, *args):
            if args[:2] == ("rev-list", "--count"):
                return subprocess.CompletedProcess(["git", *args], 128, stdout="", stderr="bad revision")
            return real_git(repo, *args)

        out, err = io.StringIO(), io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(selfupdate, "_git", side_effect=failing_rev_list), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["selfupdate", "--repo", self.clone, "--check"])
        self.assertEqual(rc, 1)
        self.assertNotIn("up to date", out.getvalue())
        self.assertIn("bad revision", err.getvalue())

    def test_issue_62_annotated_tag_check_missing_tooling_divergence_and_rebuild_env(self):
        # 1. Annotated tag on real bare origin resolves peeled commit SHA (not tag-object SHA).
        commit_sha = self._git(self.seed, "rev-parse", "HEAD")
        self._git(self.seed, "tag", "-a", "v1.0.0", "-m", "release v1.0.0")
        self._git(self.seed, "push", "origin", "v1.0.0")
        self.assertEqual(selfupdate._ls_remote_sha(self.origin, "v1.0.0"), commit_sha)

        # 2. `--check` succeeds even when neither `uv` nor `pip` is available (it never rebuilds).
        out = io.StringIO()
        real_which = shutil.which
        env = {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(selfupdate, "_has_pip_module", return_value=False), \
                mock.patch.object(selfupdate.shutil, "which", side_effect=lambda n: real_which(n) if n == "git" else None), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["selfupdate", "--repo", self.clone, "--check"])
        self.assertEqual(rc, 0)
        self.assertIn("up to date", out.getvalue())

        # 3. VCS `--check` text matches JSON for short-SHA pin and missing commit_id.
        short_pin = selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://github.com/STRML/thebees.git",
            requested_revision="1111111", commit_id="1111111111111111111111111111111111111111",
            editable=False, installer="pip", uv_tool=False, python_exe=sys.executable,
        )
        out = io.StringIO()
        with mock.patch.object(selfupdate, "detect_install", return_value=short_pin), \
                mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["selfupdate", "--check"])
        self.assertEqual(rc, 0)
        self.assertIn("up to date at 1111111", out.getvalue())
        self.assertNotIn("update available", out.getvalue())

        no_cid = selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://github.com/STRML/thebees.git",
            requested_revision="main", commit_id="",
            editable=False, installer="pip", uv_tool=False, python_exe=sys.executable,
        )
        out = io.StringIO()
        with mock.patch.object(selfupdate, "detect_install", return_value=no_cid), \
                mock.patch.object(selfupdate, "_ls_remote_sha", return_value="2222222222222222222222222222222222222222"), \
                mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["selfupdate", "--check"])
        self.assertEqual(rc, 0)
        self.assertIn("installed commit unknown", out.getvalue())
        self.assertNotIn("update available", out.getvalue())

        # 4. Local `--check` warns when branch is both behind AND ahead (diverged).
        self._push_upstream_commit("upstream div", "up\n")
        self._write(os.path.join(self.clone, "ahead.txt"), "local\n")
        self._git(self.clone, "add", "ahead.txt")
        self._git(self.clone, "commit", "-m", "local ahead")
        rc, out_txt, _ = self._run_cli(["selfupdate", "--repo", self.clone, "--check"])
        self.assertEqual(rc, 0)
        self.assertIn("1 ahead (diverged", out_txt)

        # 5. Rebuild subprocess receives scrubbed env without ambient GIT_DIR.
        self._git(self.clone, "reset", "--hard", "HEAD~1")
        captured_env = []
        fake_cmd = [sys.executable, "-c", "pass"]
        real_run_cmd = selfupdate._run_cmd

        def capture(cmd, *, cwd=None, timeout=selfupdate.GIT_TIMEOUT, env=None):
            if cmd == fake_cmd:
                captured_env.append(env)
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
            return real_run_cmd(cmd, cwd=cwd, timeout=timeout, env=env)

        out = io.StringIO()
        with mock.patch.dict(os.environ, {**env, "GIT_DIR": "/bad/gitdir"}, clear=True), \
                mock.patch.object(selfupdate, "rebuild_command", return_value=fake_cmd), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=capture), \
                contextlib.redirect_stdout(out):
            rc = cli.main(["selfupdate", "--repo", self.clone])
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured_env), 1)
        self.assertIsNotNone(captured_env[0])
        self.assertNotIn("GIT_DIR", captured_env[0])


if __name__ == "__main__":
    unittest.main()
