"""A running worker restarts itself between turns when swarm's code or its config changes on disk."""
import os
import subprocess
import sys
import time
import unittest

from test_worker_e2e import SwarmE2E, redis_up


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class WorkerReloadE2E(SwarmE2E):
    def start_logged_worker(self, agent="w1"):
        self.join_coordinator()
        self.swarm("join", "--as", agent, "--replay", "--role", "worker", "--harness", "cmd")
        self.worker_log = os.path.join(self.tmp, f"{agent}.out")
        out = open(self.worker_log, "w")
        self.addCleanup(out.close)
        p = subprocess.Popen(
            [sys.executable, "-m", "swarm", "--url", self.env["SWARM_REDIS_URL"], "--room", self.room, "worker", agent, "cmd"],
            env=dict(self.env, SWARM_RELOAD_CHECK_SECS="0.2"), stdout=out, stderr=subprocess.STDOUT,
        )
        self.procs.append(p)
        return p

    def output(self):
        with open(self.worker_log) as f:
            return f.read()

    def write_config(self, text):
        with open(self.env["SWARM_CONFIG"], "w") as f:
            f.write(text)

    def test_a_changed_config_restarts_the_worker_in_place_and_it_keeps_working(self):
        p = self.start_logged_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.write_config("coalesce_seconds: 0\n")
        self.wait_for(lambda: "reloading" in self.output())
        self.assertIsNone(p.poll())
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.swarm("send", "--from", "coordinator", "--to", "w1", "after reload")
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
        self.swarm("send", "--from", "coordinator", "--to", "w1", "still here")
        self.wait_for(lambda: any("still here" in c["prompt"] for c in self.seat_calls()))
        self.assertIsNone(p.poll())


if __name__ == "__main__":
    unittest.main()
