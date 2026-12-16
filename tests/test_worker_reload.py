"""A running worker restarts itself between turns when thebees's code or its config changes on disk."""
import os
import subprocess
import sys
import time
import unittest

from test_worker_e2e import ThebeesE2E, redis_up


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class WorkerReloadE2E(ThebeesE2E):
    def start_logged_worker(self, agent="w1", harness="cmd"):
        self.join_coordinator()
        self.thebees("join", "--as", agent, "--replay", "--role", "worker", "--harness", harness)
        self.worker_log = os.path.join(self.tmp, f"{agent}.out")
        out = open(self.worker_log, "w")
        self.addCleanup(out.close)
        p = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", self.env["THEBEES_REDIS_URL"], "--room", self.room, "worker", agent, harness],
            env=dict(self.env, THEBEES_RELOAD_CHECK_SECS="0.2"), stdout=out, stderr=subprocess.STDOUT,
        )
        self.procs.append(p)
        return p

    def output(self):
        with open(self.worker_log) as f:
            return f.read()

    def write_config(self, text):
        with open(self.env["THEBEES_CONFIG"], "w") as f:
            f.write(text)

    def test_a_changed_config_restarts_the_worker_in_place_and_it_keeps_working(self):
        p = self.start_logged_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.write_config("coalesce_seconds: 0\n")
        self.wait_for(lambda: "reloading" in self.output())
        self.assertIsNone(p.poll())
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.thebees("send", "--from", "coordinator", "--to", "w1", "after reload")
        self.wait_for(lambda: any("after reload" in c["prompt"] for c in self.seat_calls()))
        self.assertIsNone(p.poll())
        self.assertEqual(self.output().count("reloading"), 1)

    def test_a_config_that_does_not_load_is_reported_once_and_the_old_worker_keeps_working(self):
        p = self.start_logged_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.write_config("roles: [unclosed\n")
        self.wait_for(lambda: any("does not load" in f.get("body", "") for f in self.posts()))
        time.sleep(1)
        self.assertEqual(sum("does not load" in f.get("body", "") for f in self.posts()), 1)
        self.assertNotIn("reloading", self.output())
        self.thebees("send", "--from", "coordinator", "--to", "w1", "still here")
        self.wait_for(lambda: any("still here" in c["prompt"] for c in self.seat_calls()))
        self.assertIsNone(p.poll())


    def test_a_config_that_drops_the_workers_own_seat_is_refused_and_the_worker_keeps_working(self):
        self.write_config("seats:\n  mine: {kind: cmd}\n")
        p = self.start_logged_worker(harness="mine")
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.write_config("seats:\n  other: {kind: cmd}\n")
        self.wait_for(lambda: any("does not load" in f.get("body", "") for f in self.posts()))
        self.assertIn("mine", next(f["body"] for f in self.posts() if "does not load" in f.get("body", "")))
        self.assertNotIn("reloading", self.output())
        self.thebees("send", "--from", "coordinator", "--to", "w1", "still mine")
        self.wait_for(lambda: any("still mine" in c["prompt"] for c in self.seat_calls()))
        self.assertIsNone(p.poll())


class ReloadProbeTests(unittest.TestCase):
    def test_reload_probe_rejects_broken_lazy_redis_or_codex_rule(self):
        import shutil
        import tempfile
        from unittest import mock

        from thebees import worker

        src_root = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir, "src"))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.yaml")
            with open(cfg, "w", encoding="utf-8") as handle:
                handle.write("seats:\n  cmd: {kind: cmd}\n")

            # Broken redis on PYTHONPATH must fail the probe even though store/worker lazy-import redis.
            bad_redis = os.path.join(tmp, "bad-redis")
            os.makedirs(bad_redis)
            with open(os.path.join(bad_redis, "redis.py"), "w", encoding="utf-8") as handle:
                handle.write("raise ImportError('broken redis install')\n")
            with mock.patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join((bad_redis, src_root)), "THEBEES_CONFIG": cfg}):
                ok, err = worker.loads_cleanly("cmd")
            self.assertFalse(ok)
            self.assertIn("broken redis install", err)

            # Broken lazily-imported codex_rule.py must also fail the probe.
            bad_pkg = os.path.join(tmp, "bad-pkg")
            shutil.copytree(os.path.join(src_root, "thebees"), os.path.join(bad_pkg, "thebees"))
            with open(os.path.join(bad_pkg, "thebees", "codex_rule.py"), "w", encoding="utf-8") as handle:
                handle.write("def broken(:\n")
            with mock.patch.dict(os.environ, {"PYTHONPATH": bad_pkg, "THEBEES_CONFIG": cfg}):
                ok, err = worker.loads_cleanly("cmd")
            self.assertFalse(ok)
            self.assertIn("SyntaxError", err)


if __name__ == "__main__":
    unittest.main()
