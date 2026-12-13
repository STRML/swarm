"""End-to-end: `thebees spawn` and `thebees headroom` use the built-in scores, against Redis (db 15) and fake seats."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest

from thebees import store

try:
    from tests.probe_server import ProbeServer
    from tests.test_worker_e2e import URL, ThebeesE2E, redis_up
except ModuleNotFoundError:
    from probe_server import ProbeServer
    from test_worker_e2e import URL, ThebeesE2E, redis_up

SECTION = "headroom: {daily_pct: 14, floor_pct: 5}\n"


def read_file(path):
    try:
        with open(path) as f:
            return f.read()
    except FileNotFoundError:
        return ""


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class HeadroomSpawnE2E(ThebeesE2E):
    def setUp(self):
        super().setUp()
        self.pids = []

    def tearDown(self):
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        super().tearDown()

    def meter(self, name, value):
        path = os.path.join(self.tmp, f"{name}.py")
        with open(path, "w") as f:
            f.write(f"import json\nprint(json.dumps({value!r}))\n")
        return f"meter: {{command: ['{sys.executable}', '{path}']}}"

    def use(self, text):
        path = os.path.join(self.tmp, "thebees.yaml")
        with open(path, "w") as f:
            f.write(text)
        self.env["THEBEES_CONFIG"] = path

    def config(self, fast=10, slow=4, extra=""):
        return (
            f"seats:\n  fast: {{kind: cmd, {self.meter('fast', fast)}}}\n  slow: {{kind: cmd, {self.meter('slow', slow)}}}\n"
            "models:\n  - {model: m, index: 55, seats: [fast, slow]}\nroles:\n  worker: {min: 50, max: 60}\n"
            "spread_penalty: 10\n" + extra
        )

    def spawn(self, *args):
        res = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "spawn", *args],
            capture_output=True, text=True, env=self.env, timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        return out

    def test_spawn_picks_by_the_built_in_scores_when_there_is_a_headroom_section_and_no_picker(self):
        self.use(self.config(fast=10, slow=4, extra=SECTION))
        self.assertEqual(self.spawn("--as", "w1")["harness"], "fast")
        self.use(self.config(fast=4, slow=30, extra=SECTION))
        self.assertEqual(self.spawn("--as", "w2")["harness"], "slow")

    def test_a_bare_headroom_key_turns_the_built_in_scores_on(self):
        self.use(self.config(fast=1, slow=30, extra="headroom:\n"))
        self.assertEqual(self.spawn("--as", "w1")["harness"], "slow")

    def test_words_that_look_like_the_tee_command_are_just_arguments_to_other_commands(self):
        res = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "send", "--from", "headroom", "--to", "tee", "--", "hello"],
            capture_output=True, text=True, env=self.env, timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([p["body"] for p in self.posts()], ["hello"])

    def test_the_spread_penalty_still_applies_to_built_in_scores(self):
        self.use(self.config(fast=20, slow=15, extra=SECTION))
        self.assertEqual(self.spawn("--as", "w1")["harness"], "fast")
        self.assertEqual(self.spawn("--as", "w2")["harness"], "slow")

    def test_a_configured_picker_still_wins(self):
        picker = os.path.join(self.tmp, "picker.py")
        with open(picker, "w") as f:
            f.write('import json\nprint(json.dumps({"fast": 1, "slow": 50}))\n')
        self.use(self.config(fast=90, slow=1, extra=SECTION + f"picker: ['{sys.executable}', '{picker}']\n"))
        self.assertEqual(self.spawn("--as", "w1")["harness"], "slow")

    def test_without_a_headroom_section_the_seats_have_no_scores_as_before(self):
        self.use(self.config(fast=1, slow=99))
        self.assertEqual(self.spawn("--as", "w1")["harness"], "fast")

    def test_a_meter_that_fails_leaves_that_seat_at_the_unknown_score(self):
        self.use(
            "seats:\n  broken: {kind: cmd, meter: {command: ['/no/such/meter']}}\n"
            f"  fine: {{kind: cmd, {self.meter('fine', 3)}}}\n"
            "models:\n  - {model: m, index: 55, seats: [broken, fine]}\nroles:\n  worker: {min: 50, max: 60}\n" + SECTION
        )
        self.assertEqual(self.spawn("--as", "w1")["harness"], "fine")

    def counting_meter(self, name, value, counter):
        path = os.path.join(self.tmp, f"{name}.py")
        with open(path, "w") as f:
            f.write(f"open({counter!r}, 'a').write('x')\nprint({value})\n")
        return f"meter: {{command: ['{sys.executable}', '{path}']}}"

    def test_scores_are_read_before_the_spawn_lock_is_taken(self):
        ran = os.path.join(self.tmp, "meter-ran")
        self.use(
            f"seats:\n  a: {{kind: cmd, {self.counting_meter('a', 3, ran)}}}\n"
            "models:\n  - {model: m, index: 55, seats: [a]}\nroles:\n  worker: {min: 50, max: 60}\n" + SECTION
        )
        lock = self.r.lock(store.k_spawn_lock(self.room), timeout=60)
        lock.acquire()
        proc = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "spawn", "--as", "w1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
        )
        self.addCleanup(proc.kill)
        try:
            self.wait_for(lambda: os.path.exists(ran))
            self.assertIsNone(proc.poll())
        finally:
            lock.release()
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err)
        self.pids.append(json.loads(out)["pid"])

    def test_only_meters_of_seats_that_serve_a_model_in_the_roles_band_are_run(self):
        in_band, out_of_band = (os.path.join(self.tmp, name) for name in ("in-band", "out-of-band"))
        self.use(
            f"seats:\n  a: {{kind: cmd, {self.counting_meter('a', 3, in_band)}}}\n"
            f"  b: {{kind: cmd, {self.counting_meter('b', 9, out_of_band)}}}\n"
            "models:\n  - {model: m1, index: 55, seats: [a]}\n  - {model: m2, index: 30, seats: [b]}\n"
            "roles:\n  worker: {min: 50, max: 60}\n" + SECTION
        )
        self.assertEqual(self.spawn("--as", "w1")["harness"], "a")
        self.assertTrue(os.path.exists(in_band))
        self.assertFalse(os.path.exists(out_of_band))

    def lock_watching_meter(self, out):
        path = os.path.join(self.tmp, "lock-meter.py")
        with open(path, "w") as f:
            f.write(
                "import os, redis\n"
                "r = redis.Redis.from_url(os.environ['THEBEES_REDIS_URL'])\n"
                "room = os.environ['THEBEES_ROOM']\n"
                "prefix = os.environ.get('THEBEES_KEY_PREFIX') or 'thebees'\n"
                "held = r.exists(f'{prefix}:lock:spawn:{room}') or r.exists(f'{prefix}:lock:pool:gpu-{room}')\n"
                f"open({out!r}, 'a').write('locked' if held else 'free')\n"
                "print(3)\n"
            )
        return f"meter: {{command: ['{sys.executable}', '{path}']}}"

    def lock_config(self, out, probe):
        return (
            f"seats:\n  cloud: {{kind: cmd, {self.lock_watching_meter(out)}}}\n"
            f"  gpu: {{kind: cmd, local: true, pool: gpu-{self.room}, probe: '{probe}'}}\n"
            "models:\n  - {model: m, index: 55, seats: [cloud]}\n  - {model: local-m, index: 50, seats: [gpu]}\n"
            "roles:\n  worker: {min: 50, max: 60}\n" + SECTION
        )

    def test_no_meter_runs_while_a_lock_is_held_in_any_room_mode(self):
        server = ProbeServer()
        self.addCleanup(server.stop)
        out = os.path.join(self.tmp, "lock-states")
        self.use(self.lock_config(out, server.url))
        for mode, agent in ((None, "w1"), ("prefer", "w2")):
            with self.subTest(mode=mode):
                if mode:
                    self.thebees("local", mode)
                self.spawn("--as", agent)
        server.status = 500
        self.spawn("--as", "w3")
        states = read_file(out)
        self.assertTrue(states)
        self.assertEqual(states, "free" * (len(states) // 4))

    def test_a_mode_that_changes_while_a_spawn_waits_never_runs_a_meter_under_the_lock(self):
        server = ProbeServer()
        self.addCleanup(server.stop)
        out = os.path.join(self.tmp, "lock-states")
        self.use(self.lock_config(out, server.url))
        self.thebees("local", "only")
        lock = self.r.lock(store.k_spawn_lock(self.room), timeout=60)
        lock.acquire()
        proc = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "spawn", "--as", "w1", "--role", "worker"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
        )
        self.addCleanup(proc.kill)
        time.sleep(1.0)
        self.thebees("local", "off")
        lock.release()
        stdout, stderr = proc.communicate(timeout=90)
        self.assertEqual(proc.returncode, 0, stderr)
        self.pids.append(json.loads(stdout)["pid"])
        self.assertEqual(read_file(out), "free")

    def test_a_failed_meter_is_eligible_but_last(self):
        self.use(
            f"seats:\n  broken: {{kind: cmd, meter: {{command: ['/no/such/meter']}}}}\n  tired: {{kind: cmd, {self.meter('tired', -9)}}}\n"
            "models:\n  - {model: m, index: 55, seats: [broken, tired]}\nroles:\n  worker: {min: 50, max: 60}\n" + SECTION
        )
        self.assertEqual(self.spawn("--as", "w1")["harness"], "tired")
        self.use(
            "seats:\n  broken: {kind: cmd, meter: {command: ['/no/such/meter']}}\n"
            "models:\n  - {model: m, index: 55, seats: [broken]}\nroles:\n  worker: {min: 50, max: 60}\n" + SECTION
        )
        self.assertEqual(self.spawn("--as", "w2")["harness"], "broken")

    def picker_config(self, text):
        picker = os.path.join(self.tmp, "picker.py")
        with open(picker, "w") as f:
            f.write(text)
        self.use(self.config(fast=1, slow=1, extra=f"picker: ['{sys.executable}', '{picker}']\n"))

    def test_a_picker_that_prints_no_object_fails_the_spawn_once_and_quickly(self):
        runs = os.path.join(self.tmp, "picker-runs")
        for body in ("null", "[1]", "5", "'nonsense'"):
            with self.subTest(body=body):
                self.picker_config(f"open({runs!r}, 'a').write('x')\nprint({body})\n")
                started = time.monotonic()
                res = subprocess.run(
                    [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "spawn", "--as", "w9"],
                    capture_output=True, text=True, env=self.env, timeout=60,
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("picker", res.stderr)
                self.assertNotIn("kept changing", res.stderr)
                self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(len(read_file(runs)), 4)

    def test_a_picker_score_that_is_not_a_score_counts_as_failed_and_is_named_on_stderr(self):
        self.picker_config("print('{\"fast\": NaN, \"slow\": 3}')\n")
        res = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "spawn", "--as", "w1"],
            capture_output=True, text=True, env=self.env, timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        self.assertEqual(out["harness"], "slow")
        self.assertEqual(res.stderr.count("fast"), 1)

    def test_a_throttled_seat_is_skipped(self):
        self.use(self.config(fast="throttled", slow=-5, extra=SECTION))
        self.assertEqual(self.spawn("--as", "w1")["harness"], "slow")

    def test_local_seats_show_their_free_slot_score_in_the_headroom_json(self):
        server = ProbeServer()
        self.addCleanup(server.stop)
        self.use(
            f"seats:\n  gpu: {{kind: cmd, local: true, pool: gpu-{self.room}, capacity: 4, probe: '{server.url}'}}\n"
            f"  cloud: {{kind: cmd, {self.meter('cloud', 6)}}}\n" + SECTION
        )
        res = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "--json", "headroom"],
            capture_output=True, text=True, env=self.env, timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        seats = json.loads(res.stdout)["seats"]
        self.assertEqual((seats["gpu"]["score"], seats["gpu"]["meter"]), (100.0, "local"))
        self.assertEqual(seats["cloud"]["score"], 6.0)
        server.status = 500
        down = json.loads(subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "--json", "headroom"],
            capture_output=True, text=True, env=self.env, timeout=60,
        ).stdout)["seats"]["gpu"]
        self.assertIsNone(down["score"])
        self.assertIn("HTTP 500", down["note"])


if __name__ == "__main__":
    unittest.main()
