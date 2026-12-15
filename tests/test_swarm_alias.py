"""CLI coverage for installing the legacy `swarm` command alias."""
import json
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from thebees import cli, selfupdate, swarm_alias


class SwarmAliasInitE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "bin")
        self.state = os.path.join(self.tmp, "state")
        os.makedirs(self.home)
        os.makedirs(self.bin)
        self.env = {
            "HOME": self.home,
            "XDG_STATE_HOME": self.state,
            "PATH": self.bin,
            "PYTHONPATH": os.pathsep.join(("src", "tests", ".")),
            "THEBEES_REDIS_URL": "redis://127.0.0.1:1/15",
        }
        self.env.update({k: v for k, v in os.environ.items() if k in ("SYSTEMROOT",)})
        self.thebees_bin = Path(self.bin) / "thebees"
        self.thebees_bin.write_text("#!/bin/sh\nprintf 'fake-thebees:%s\\n' \"$*\"\n")
        self.thebees_bin.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @property
    def alias(self):
        return Path(self.bin) / "swarm"

    def init(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "thebees", "--url", self.env["THEBEES_REDIS_URL"], "init", *args],
            cwd=os.getcwd(), env=self.env, capture_output=True, text=True, timeout=20,
        )

    def test_no_legacy_footprint_does_not_install_or_report_alias(self):
        result = self.init("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.alias.exists())
        self.assertIsNone(json.loads(result.stdout).get("swarm_alias"))
        self.assertNotIn("swarm alias", result.stdout)

    def test_shim_runs_its_sibling_thebees_not_the_one_on_path(self):
        self.write(".config/swarm/config.yaml")
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        other = Path(self.tmp, "other")
        other.mkdir()
        decoy = other / "thebees"
        decoy.write_text("#!/bin/sh\necho decoy\n")
        decoy.chmod(0o755)
        env = dict(self.env, PATH=f"{other}{os.pathsep}/usr/bin{os.pathsep}/bin")
        run = subprocess.run([str(self.alias), "x"], env=env, capture_output=True, text=True)
        self.assertEqual(run.stdout, "fake-thebees:x\n", run.stderr)

    def test_no_thebees_on_path_installs_nothing(self):
        self.write(".config/swarm/config.yaml")
        self.thebees_bin.unlink()
        with mock.patch.dict(os.environ, {"HOME": self.home, "XDG_STATE_HOME": self.state, "PATH": self.bin}):
            report = swarm_alias.install_swarm_alias()
        self.assertEqual(report["status"], "note")
        self.assertIn("not on PATH", report["note"])
        self.assertFalse(self.alias.exists())

    def test_thebees_only_files_are_not_a_swarm_footprint(self):
        for name in ("config.yaml", "board.json", "ratings.json", "lenses/custom.md"):
            self.write(f".config/thebees/{name}")
        Path(self.state, "thebees").mkdir(parents=True)
        for _ in range(2):
            result = self.init("--force", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(json.loads(result.stdout).get("swarm_alias"))
        self.assertFalse(self.alias.exists())

    def test_each_legacy_footprint_installs_executable_working_shim(self):
        footprints = {
            "state": lambda: Path(self.state, "swarm").mkdir(parents=True),
            "config": lambda: self.write(".config/swarm/config.yaml"),
            "board": lambda: self.write(".config/swarm/board.json"),
            "ratings": lambda: self.write(".config/swarm/ratings.json"),
            "lenses": lambda: self.write(".config/swarm/lenses/custom.md"),
            "messagebus": lambda: self.write(".config/messagebus/swarm.yaml"),
        }
        for name, create in footprints.items():
            with self.subTest(name=name):
                if self.alias.exists():
                    self.alias.unlink()
                shutil.rmtree(Path(self.home, ".config"), ignore_errors=True)
                shutil.rmtree(Path(self.state, "swarm"), ignore_errors=True)
                create()
                result = self.init("--force", "--json")
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["swarm_alias"]["status"], "installed")
                self.assertTrue(os.access(self.alias, os.X_OK))
                run = subprocess.run([str(self.alias), "old arg"], env=self.env, capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout, "fake-thebees:old arg\n")
                self.assertIn("warning: 'swarm' is now 'thebees'; running: thebees old arg", run.stderr)

    def test_second_init_is_idempotent_and_quiet_about_alias(self):
        Path(self.state, "swarm").mkdir(parents=True)
        first = self.init("--force", "--json")
        second = self.init("--force", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["swarm_alias"]["status"], "already_installed")
        self.assertEqual(second.stdout.count("swarm alias"), 0)
        self.assertEqual(second.stderr, "")

    def test_foreign_swarm_on_path_is_left_alone_and_reported(self):
        Path(self.state, "swarm").mkdir(parents=True)
        foreign_dir = Path(self.tmp, "old-bin")
        foreign_dir.mkdir()
        foreign = foreign_dir / "swarm"
        foreign.write_text("#!/bin/sh\necho old\n")
        foreign.chmod(0o755)
        self.env["PATH"] = os.pathsep.join((str(foreign_dir), self.bin))
        result = self.init("--force", "--json")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.alias.exists())
        self.assertIn(str(foreign), report["swarm_alias"]["note"])
        self.assertEqual(foreign.read_text(), "#!/bin/sh\necho old\n")

    def test_existing_non_shim_target_is_left_alone_and_reported(self):
        Path(self.state, "swarm").mkdir(parents=True)
        target = Path(self.bin, "swarm")
        target.write_text("existing command\n")
        result = self.init("--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(), "existing command\n")
        note = json.loads(result.stdout)["swarm_alias"]["note"]
        self.assertIn(str(target), note)

    def test_init_with_existing_legacy_config_still_installs_alias(self):
        self.write(".config/swarm/config.yaml")
        result = self.init()
        self.assertEqual(result.returncode, 1)
        self.assertTrue(self.alias.is_file())
        self.assertIn("already exists", result.stderr)

    def write(self, relative):
        path = Path(self.home, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("legacy\n")


class SwarmAliasFailureE2E(unittest.TestCase):
    def test_unwritable_target_dir_reports_note_without_changing_init_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp, "home")
            state = Path(tmp, "state")
            bin_dir = Path(tmp, "bin")
            home.mkdir()
            state.mkdir()
            bin_dir.mkdir()
            (state / "swarm").mkdir()
            env = {
                "HOME": str(home), "XDG_STATE_HOME": str(state), "PATH": str(bin_dir),
                "PYTHONPATH": os.pathsep.join(("src", "tests", ".")),
                "THEBEES_REDIS_URL": "redis://127.0.0.1:1/15",
            }
            output = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(swarm_alias, "install_swarm_alias", wraps=swarm_alias.install_swarm_alias), \
                    mock.patch.object(swarm_alias.os, "access", return_value=False), \
                    mock.patch.object(swarm_alias.shutil, "which", side_effect=lambda name: str(bin_dir / name) if name == "thebees" else None), \
                    contextlib.redirect_stdout(output):
                rc = cli.main(["--url", env["THEBEES_REDIS_URL"], "init", "--force", "--json"])
            self.assertEqual(rc, 0)
            self.assertIn("not writable", json.loads(output.getvalue())["swarm_alias"]["note"])


class SwarmAliasSelfUpdateTest(unittest.TestCase):
    def test_successful_selfupdate_calls_alias_installer(self):
        info = selfupdate.InstallInfo(
            mode="vcs", repo="", vcs_url="https://github.com/STRML/thebees.git", requested_revision="main",
            commit_id="1111111111111111111111111111111111111111", editable=False, installer="pip",
            uv_tool=False, python_exe=sys.executable,
        )

        def fake_run(cmd, *, cwd=None, timeout=selfupdate.GIT_TIMEOUT, env=None):
            if cmd[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="1111111111111111111111111111111111111111\trefs/heads/main\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="built", stderr="")

        with mock.patch.object(selfupdate, "detect_install", return_value=info), \
                mock.patch.object(selfupdate, "_has_pip_module", return_value=True), \
                mock.patch.object(selfupdate, "_run_cmd", side_effect=fake_run), \
                mock.patch("thebees.swarm_alias.install_swarm_alias", return_value={"status": "installed"}) as install, \
                mock.patch.dict(os.environ, {}, clear=True):
            rc = cli.main(["selfupdate"])
        self.assertEqual(rc, 0)
        install.assert_called_once_with()
