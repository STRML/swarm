"""Unit and Redis E2E tests for `thebees restart <seat>` (#58)."""
import json
import os
import signal
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from thebees import spawn, store

try:
    from tests.test_worker_e2e import URL, ThebeesE2E, pid_alive, redis_up
except ModuleNotFoundError:
    from test_worker_e2e import URL, ThebeesE2E, pid_alive, redis_up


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
