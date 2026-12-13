"""Unit and Redis E2E tests for `thebees restart <seat>` (#58)."""
import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import fakeredis

from thebees import cli, spawn, store, worker

try:
    from tests.test_worker_e2e import URL, ThebeesE2E, pid_alive, redis_up
except ModuleNotFoundError:
    from test_worker_e2e import URL, ThebeesE2E, pid_alive, redis_up

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESTART_SCRIPT = os.path.join(
    ROOT, ".agents", "skills", "thebees-worker-restart-in-place", "scripts", "restart-worker.sh",
)


class RestartUnitTests(unittest.TestCase):
    def test_parse_worker_cmd_recognizes_module_and_script_invocations(self):
        cmd = (
            "/usr/bin/python3 -m thebees --url redis://127.0.0.1:6379/0 --room demo "
            "worker auth-db codex --model gpt-5 --effort high --workspace '/tmp/my repo'"
        )
        info = spawn._parse_worker_cmd(cmd)
        self.assertEqual(
            info,
            {
                "agent": "auth-db",
                "harness": "codex",
                "room": "demo",
                "model": "gpt-5",
                "effort": "high",
                "workspace": "/tmp/my repo",
            },
        )
        script_info = spawn._parse_worker_cmd("/opt/bin/thebees --room=r2 worker v1 claude --effort=low")
        self.assertEqual(script_info["room"], "r2")
        self.assertEqual(script_info["agent"], "v1")
        self.assertEqual(script_info["harness"], "claude")
        self.assertEqual(script_info["effort"], "low")
        self.assertIsNone(spawn._parse_worker_cmd("sleep 60"))
        self.assertIsNone(spawn._parse_worker_cmd("/usr/bin/python3 -m http.server 8000"))

    def test_restart_refuses_inside_sandbox_before_connecting(self):
        args = SimpleNamespace(
            url="redis://127.0.0.1:6379/0", room="demo", agent="w1",
            force=False, timeout=1.0, confirm_timeout=5.0, json=False,
        )
        clean_env = {k: v for k, v in os.environ.items() if k not in ("THEBEES_AGENT", "SWARM_AGENT")}
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(spawn, "sandboxed", return_value=True),
            mock.patch.object(store, "connect") as connect,
        ):
            with self.assertRaises(SystemExit) as ctx:
                spawn.run_restart(args)
        self.assertEqual(ctx.exception.code, 4)
        connect.assert_not_called()


class RestartNamespaceTests(unittest.TestCase):
    """Per-prefix state roots, legacy stop sentinels, the worker lock, and restart-worker.sh."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.stubs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for proc in self.stubs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

    def _stub(self, script_name=None, *argv, env=None):
        if script_name:
            path = os.path.join(self.tmp, "bin", script_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write("import time\ntime.sleep(60)\n")
            cmd = [sys.executable, path, *argv]
        else:
            cmd = [sys.executable, "-c", "import time; time.sleep(60)", *argv]
        proc = subprocess.Popen(
            cmd, env=env or dict(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.stubs.append(proc)
        return proc

    def _pid_file(self, root, room, agent, pid):
        directory = os.path.join(root, room)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{agent}.pid"), "w") as handle:
            handle.write(str(pid))

    def _fake_bin(self, name, body):
        directory = os.path.join(self.tmp, "fakebin")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, name)
        with open(path, "w") as handle:
            handle.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
        return directory

    def _script_env(self, **extra):
        env = {k: v for k, v in os.environ.items() if k not in ("THEBEES_STATE_DIR", "THEBEES_KEY_PREFIX")}
        env.update(XDG_STATE_HOME=self.tmp, **extra)
        return env

    def _stop(self, r, prefix):
        args = SimpleNamespace(room="r", agent="w", frm="coordinator", reason="", json=False)
        env = self._script_env(THEBEES_KEY_PREFIX=prefix)
        with mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_stop(r, args), 0)

    def test_stop_never_touches_a_legacy_sentinel_for_another_prefix_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        stub = self._stub(
            None, "-m", "swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="swarm", THEBEES_KEY_PREFIX="team"),
        )
        self._pid_file(legacy, "r", "w", stub.pid)
        self._stop(fakeredis.FakeRedis(decode_responses=True), "team")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "thebees", "prefixes", "team", "r", "stop-w")))
        self.assertFalse(os.path.exists(os.path.join(legacy, "r", "stop-w")))

    def test_stop_writes_a_legacy_sentinel_for_a_matching_legacy_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        for target in ("thebees", "team"):
            with self.subTest(target=target):
                stub = self._stub(
                    None, "-m", "swarm", "--room", "r", "worker", "w", "cmd",
                    env=dict(os.environ, SWARM_KEY_PREFIX=target),
                )
                self._pid_file(legacy, "r", "w", stub.pid)
                self._stop(fakeredis.FakeRedis(decode_responses=True), target)
                self.assertTrue(os.path.exists(os.path.join(legacy, "r", "stop-w")))
                stop = os.path.join(
                    self.tmp, "thebees" if target == "thebees" else "thebees/prefixes/team", "r", "stop-w",
                )
                self.assertTrue(os.path.exists(stop))
                os.remove(os.path.join(legacy, "r", "stop-w"))
                stub.kill()
                stub.wait(timeout=5)
                self.stubs.remove(stub)

    def test_worker_lock_refuses_a_live_legacy_worker(self):
        legacy = os.path.join(self.tmp, "swarm")
        stub = self._stub(
            None, "-m", "swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="thebees"),
        )
        self._pid_file(legacy, "r", "w", stub.pid)
        locked = object.__new__(worker.Worker)
        locked.agent, locked.room = "w", "r"
        locked.state_dir = os.path.join(self.tmp, "thebees", "r")
        os.makedirs(locked.state_dir, exist_ok=True)
        locked.r = None
        with mock.patch.dict(os.environ, self._script_env(), clear=True), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                locked.lock()
        self.assertEqual(ctx.exception.code, 3)
        self.assertFalse(os.path.exists(os.path.join(locked.state_dir, "w.pid")))

    def test_restart_worker_script_syntax(self):
        res = subprocess.run(["bash", "-n", RESTART_SCRIPT], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_restart_worker_script_accepts_an_interpreter_prefixed_legacy_worker(self):
        fakebin = self._fake_bin(
            "redis-cli",
            'for arg in "$@"; do case $arg in state) echo waiting; exit 0 ;; esac; done\nexit 0\n',
        )
        stub = self._stub(
            "swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="thebees"),
        )
        self._pid_file(os.path.join(self.tmp, "thebees"), "r", "w", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX="thebees", PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
        res = subprocess.run(
            ["bash", RESTART_SCRIPT, "r", "w", "--", "--harness", "cmd", "--role", "worker",
             "--model", "fake-1", "--workspace", self.tmp],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("respawn:", res.stdout)

    def test_restart_worker_script_refuses_a_legacy_worker_on_another_prefix(self):
        stub = self._stub(
            None, "-m", "swarm", "--room", "r", "worker", "w", "cmd",
            env=dict(os.environ, SWARM_KEY_PREFIX="swarm", THEBEES_KEY_PREFIX="bus"),
        )
        self._pid_file(os.path.join(self.tmp, "thebees", "prefixes", "bus"), "r", "w", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX="bus")
        res = subprocess.run(
            ["bash", RESTART_SCRIPT, "r", "w", "--", "--harness", "cmd", "--role", "worker",
             "--model", "fake-1", "--workspace", self.tmp],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("belongs to key prefix 'swarm', not 'bus'", res.stderr)

    @unittest.skipIf(os.path.exists("/proc/self/environ"), "needs an OS without readable /proc/<pid>/environ")
    def test_restart_worker_script_refuses_unreadable_env_without_a_recorded_pid(self):
        fakebin = self._fake_bin("ps", 'echo "/opt/bin/thebees --room r worker w cmd"\n')
        self._fake_bin("redis-cli", "exit 0\n")
        stub = self._stub(None)
        self._pid_file(os.path.join(self.tmp, "thebees", "prefixes", "bus"), "r", "w", stub.pid)
        env = self._script_env(THEBEES_KEY_PREFIX="bus", PATH=fakebin + os.pathsep + os.environ.get("PATH", ""))
        res = subprocess.run(
            ["bash", RESTART_SCRIPT, "r", "w", "--", "--harness", "cmd", "--role", "worker",
             "--model", "fake-1", "--workspace", self.tmp],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("cannot confirm worker pid", res.stderr)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class ThebeesRestartE2E(ThebeesE2E):
    def setUp(self):
        super().setUp()
        self.pids = []
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        super().tearDown()

    def _run_cli(self, *args, timeout=30):
        return subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=timeout,
        )

    def spawn_seat(self, *args):
        res = self._run_cli("spawn", *args)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        return out

    def test_restart_waiting_seat_preserves_flags_and_returns_to_waiting(self):
        ws = os.path.join(self.tmp, "work dir")
        os.makedirs(ws, exist_ok=True)
        first = self.spawn_seat(
            "--as", "w1", "--harness", "cmd", "--role", "worker",
            "--model", "fake-1", "--effort", "high",
            "--workspace", ws, "--group", "api", "--group", "db",
            "--track", "Auth", "--base", "origin/main", "--from", "lead",
        )
        self.wait_for(lambda: self.member("w1").get("state") == "waiting" and self._pid_on_disk("w1") == first["pid"])
        before = self.member("w1")
        self.assertEqual(before.get("effort"), "high")
        self.assertEqual(before.get("spawn_base"), "origin/main")
        self.assertEqual(before.get("spawn_coordinator"), "lead")

        res = self._run_cli("--json", "restart", "w1", "--confirm-timeout", "15")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])

        self.assertEqual(out["old_pid"], first["pid"])
        self.assertNotEqual(out["pid"], first["pid"])
        self.assertFalse(pid_alive(first["pid"]))
        self.assertTrue(pid_alive(out["pid"]))
        self.assertEqual(self._pid_on_disk("w1"), out["pid"])
        self.assertEqual(out["state"], "waiting")
        self.assertEqual(out["harness"], "cmd")
        self.assertEqual(out["model"], "fake-1")
        self.assertEqual(out["effort"], "high")
        self.assertEqual(out["role"], "worker")
        self.assertEqual(out["workspace"], ws)
        self.assertEqual(out["groups"], ["api", "db"])

        after = self.member("w1")
        self.assertEqual(after.get("state"), "waiting")
        self.assertEqual(after.get("effort"), "high")
        self.assertEqual(after.get("track"), "Auth")
        self.assertEqual(after.get("spawn_base"), "origin/main")
        self.assertEqual(after.get("spawn_coordinator"), "lead")
        self.assertEqual(self.r.smembers(store.k_groups(self.room, "w1")), {"api", "db"})

        # Verify the respawned worker is genuinely alive and processes a new post.
        self.r.xadd(store.k_stream(self.room), store.make_fields("lead", "@w1", "ping after restart"))
        self.wait_for(lambda: self.member("w1").get("turns") == "1")
        self.assertIn("ping after restart", self.seat_calls()[-1]["prompt"])

    def test_restart_refuses_working_seat_without_force_and_allows_force(self):
        first = self.spawn_seat("--as", "w1", "--harness", "cmd", "--model", "fake-1")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting" and self._pid_on_disk("w1") == first["pid"])
        # Freeze the worker so its loop cannot overwrite the state while restart checks it.
        os.kill(first["pid"], signal.SIGSTOP)
        self.addCleanup(lambda: os.kill(first["pid"], signal.SIGCONT) if pid_alive(first["pid"]) else None)
        self.r.hset(store.k_member(self.room, "w1"), "state", "working")

        refused = self._run_cli("restart", "w1")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("working", refused.stderr)
        self.assertIn("--force", refused.stderr)
        self.assertTrue(pid_alive(first["pid"]))
        self.assertEqual(self._pid_on_disk("w1"), first["pid"])

        os.kill(first["pid"], signal.SIGCONT)
        forced = self._run_cli("--json", "restart", "w1", "--force", "--confirm-timeout", "15")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        out = json.loads(forced.stdout)
        self.pids.append(out["pid"])
        self.assertNotEqual(out["pid"], first["pid"])
        self.assertFalse(pid_alive(first["pid"]))
        self.assertTrue(pid_alive(out["pid"]))
        self.assertEqual(out["state"], "waiting")

    def test_restart_reports_timeout_when_worker_ignores_sigterm_and_spawns_no_duplicate(self):
        # Launch a stub process whose command line identifies it as this room's worker and ignores SIGTERM.
        stub = subprocess.Popen(
            [
                sys.executable, "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)",
                "-m", "thebees", "--room", self.room, "worker", "w-ign", "cmd",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=self.env,
        )
        self.procs.append(stub)
        store.join_member(self.r, self.room, "w-ign", role="worker", harness="cmd", model="fake-1")
        self.r.hset(store.k_member(self.room, "w-ign"), "state", "waiting")
        pid_path = self._pid_path("w-ign")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(stub.pid))

        res = self._run_cli("restart", "w-ign", "--timeout", "0.4")
        self.assertEqual(res.returncode, 1)
        self.assertIn("did not exit", res.stderr)
        self.assertIn("not respawning", res.stderr)
        self.assertTrue(pid_alive(stub.pid))
        self.assertEqual(self._pid_on_disk("w-ign"), stub.pid)

    def test_restart_refuses_non_worker_recycled_pid(self):
        decoy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.procs.append(decoy)
        store.join_member(self.r, self.room, "w-decoy", role="worker", harness="cmd", model="fake-1")
        self.r.hset(store.k_member(self.room, "w-decoy"), "state", "waiting")
        pid_path = self._pid_path("w-decoy")
        os.makedirs(os.path.dirname(pid_path), exist_ok=True)
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(decoy.pid))

        res = self._run_cli("restart", "w-decoy")
        self.assertEqual(res.returncode, 1)
        self.assertIn("not a thebees worker", res.stderr)
        self.assertTrue(pid_alive(decoy.pid))

    def test_restart_recovers_effort_from_cmdline_when_missing_in_redis(self):
        first = self.spawn_seat("--as", "w1", "--harness", "cmd", "--model", "fake-1", "--effort", "medium")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting" and self._pid_on_disk("w1") == first["pid"])
        # Simulate a pre-upgrade worker whose Redis member hash did not store `effort`.
        self.r.hdel(store.k_member(self.room, "w1"), "effort")

        res = self._run_cli("--json", "restart", "w1", "--confirm-timeout", "15")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        self.assertEqual(out["effort"], "medium")
        self.assertEqual(self.member("w1").get("effort"), "medium")

    def _pid_path(self, agent):
        return os.path.join(self.env["THEBEES_STATE_DIR"], self.room, f"{agent}.pid")

    def _pid_on_disk(self, agent):
        path = self._pid_path(agent)
        try:
            with open(path, encoding="utf-8") as handle:
                return int(handle.read().strip())
        except (OSError, ValueError):
            return None


if __name__ == "__main__":
    unittest.main()
