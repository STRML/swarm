"""End-to-end: local seats and the room's local mode, against a real Redis (db 15), fake seats and a local probe server."""
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

from thebees import local, spawn, store

try:
    from tests.probe_server import ProbeServer, closed_port_url
    from tests.test_worker_e2e import URL, ThebeesE2E, redis_up
except ModuleNotFoundError:
    from probe_server import ProbeServer, closed_port_url
    from test_worker_e2e import URL, ThebeesE2E, redis_up

MODEL = "gpu-box/deepseek-v4"


def window(start_hours, end_hours):
    now = datetime.now()
    return f"{(now + timedelta(hours=start_hours)):%H:%M}-{(now + timedelta(hours=end_hours)):%H:%M}"


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class LocalE2E(ThebeesE2E):
    def setUp(self):
        super().setUp()
        self.room_b = self.room + "-b"
        self.pool = f"gpu-{self.room}"
        self.pids = []
        self.server = ProbeServer()
        self.marker = os.path.join(self.tmp, "picker-ran")

    def tearDown(self):
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.server.stop()
        super().tearDown()

    def config(self, probe=None, capacity=1, section="", picker=None, local_seat=True):
        probe = probe or self.server.url
        seats = "  cloud: {kind: cmd}\n"
        models = "  - {model: cloud-1, index: 55, seats: [cloud]}\n"
        if local_seat:
            seats += f"  gpu: {{kind: cmd, local: true, pool: {self.pool}, capacity: {capacity}, probe: '{probe}'}}\n"
            models += f"  - {{model: {MODEL}, index: 48, seats: [gpu]}}\n"
        text = (
            f"seats:\n{seats}models:\n{models}"
            "roles:\n  worker: {min: 54, max: 58}\n  simple: {min: 40, max: 60}\n"
        )
        if picker is not None:
            script = os.path.join(self.tmp, "picker.py")
            with open(script, "w") as f:
                f.write(f"import sys\nopen({self.marker!r}, 'w').close()\n{picker}\n")
            text += f"picker: [{sys.executable}, {script}]\n"
        return text + section

    def use(self, config):
        path = os.path.join(self.tmp, "thebees.yaml")
        with open(path, "w") as f:
            f.write(config)
        self.env["THEBEES_CONFIG"] = path

    def run_thebees(self, *args, room=None, timeout=60):
        argv = ["--url", URL, "--room", room or self.room, *args]
        return subprocess.run(
            [sys.executable, "-m", "thebees", *argv],
            capture_output=True, text=True, env=self.env, timeout=timeout,
        )

    def spawn(self, *args, room=None):
        return self.run_thebees("spawn", *args, room=room)

    def spawn_ok(self, *args, room=None):
        res = self.spawn(*args, room=room)
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        return out

    def status(self, room=None):
        res = self.run_thebees("--json", "local", room=room)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def seat_row(self, room=None):
        return self.status(room)["seats"][0]

    def stream_length(self, room=None):
        return self.r.xlen(store.k_stream(room or self.room))

    def has_member(self, agent, room=None):
        return bool(self.r.exists(store.k_member(room or self.room, agent)))

    # ---- probe ----------------------------------------------------------------------------------

    def test_a_seat_whose_probe_fails_is_excluded_and_local_says_why(self):
        cases = (
            (dict(), True, ""),
            (dict(status=500), False, "HTTP 500"),
            (dict(refused=True), False, "refused"),
            (dict(delay=4), False, "timed out"),
        )
        for options, up, reason in cases:
            with self.subTest(options=options):
                self.server.status = options.get("status", 200)
                self.server.delay = options.get("delay", 0)
                self.use(self.config(probe=closed_port_url() if options.get("refused") else None))
                row = self.seat_row()
                self.assertEqual(row["up"], up)
                self.assertIn(reason, row["reason"])
                self.assertEqual(row["score"], 100.0 if up else None)
        text = self.run_thebees("local").stdout
        self.assertIn("gpu", text)
        self.assertIn("timed out", text)

    def test_a_seat_without_a_probe_is_assumed_up(self):
        self.use(self.config().replace(f", probe: '{self.server.url}'", ""))
        self.assertTrue(self.seat_row()["up"])

    # ---- capacity -------------------------------------------------------------------------------

    def fill_the_pool(self):
        self.spawn_ok("--as", "a1", "--harness", "gpu", "--model", MODEL)
        self.wait_for(lambda: self.member("a1").get("state") == "waiting")

    def test_a_full_pool_across_rooms_excludes_the_seat(self):
        self.use(self.config(capacity=1))
        self.fill_the_pool()
        row = self.seat_row(self.room_b)
        self.assertEqual((row["used"], row["free"], row["capacity"], row["score"]), (1, 0, 1, None))
        self.assertIn("full", row["reason"])

    def test_prefer_falls_back_to_cloud_and_names_the_full_pool(self):
        self.use(self.config(capacity=1))
        self.fill_the_pool()
        self.assertEqual(self.run_thebees("local", "prefer", room=self.room_b).returncode, 0)
        res = self.spawn("--as", "b1", room=self.room_b)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.pids.append(json.loads(res.stdout)["pid"])
        self.assertEqual(json.loads(res.stdout)["harness"], "cloud")
        self.assertIn(self.pool, res.stderr)
        self.assertIn("1/1", res.stderr)

    def test_only_exits_5_when_the_pool_is_full(self):
        self.use(self.config(capacity=1))
        self.fill_the_pool()
        self.run_thebees("local", "only", room=self.room_b)
        res = self.spawn("--as", "b1", room=self.room_b)
        self.assertEqual(res.returncode, 5)
        self.assertIn(self.pool, res.stderr)
        self.assertIn("1/1", res.stderr)
        self.assertFalse(self.has_member("b1", self.room_b))

    def test_only_exits_5_when_the_probe_is_down(self):
        self.use(self.config(probe=closed_port_url()))
        self.run_thebees("local", "only")
        res = self.spawn("--as", "w1")
        self.assertEqual(res.returncode, 5)
        self.assertIn("refused", res.stderr)

    def test_two_spawns_racing_for_the_last_slot_in_different_rooms_cannot_both_win(self):
        self.server.delay = 0.6
        self.use(self.config(capacity=1))
        for room in (self.room, self.room_b):
            self.run_thebees("local", "only", room=room)
        procs = [
            subprocess.Popen(
                [sys.executable, "-m", "thebees", "--url", URL, "--room", room, "spawn", "--as", "w1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
            )
            for room in (self.room, self.room_b)
        ]
        outs = [p.communicate(timeout=60) for p in procs]
        codes = sorted(p.returncode for p in procs)
        self.pids += [json.loads(out)["pid"] for out, _ in outs if out]
        self.assertEqual(codes, [0, 5], [err for _, err in outs])
        self.assertEqual(sum(self.r.exists(store.k_member(room, "w1")) for room in (self.room, self.room_b)), 1)

    def test_two_racing_spawns_in_prefer_rooms_split_between_local_and_cloud(self):
        self.server.delay = 0.6
        self.use(self.config(capacity=1))
        for room in (self.room, self.room_b):
            self.run_thebees("local", "prefer", room=room)
        procs = [
            subprocess.Popen(
                [sys.executable, "-m", "thebees", "--url", URL, "--room", room, "spawn", "--as", "w1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
            )
            for room in (self.room, self.room_b)
        ]
        outs = [json.loads(p.communicate(timeout=60)[0]) for p in procs]
        self.pids += [out["pid"] for out in outs]
        self.assertEqual(sorted(out["harness"] for out in outs), ["cloud", "gpu"])

    def test_an_explicit_local_harness_still_needs_a_free_slot_and_a_probe_in_any_mode(self):
        self.use(self.config(capacity=1))
        self.fill_the_pool()
        res = self.spawn("--as", "b1", "--harness", "gpu", "--model", MODEL, room=self.room_b)
        self.assertEqual(res.returncode, 5)
        self.assertIn("1/1", res.stderr)
        self.assertFalse(self.has_member("b1", self.room_b))
        self.use(self.config(probe=closed_port_url()))
        res = self.spawn("--as", "b2", "--harness", "gpu", "--model", MODEL, room=self.room_b)
        self.assertEqual(res.returncode, 5)
        self.assertIn("refused", res.stderr)

    def test_a_spawn_that_cannot_use_a_local_seat_does_not_wait_for_the_pool_locks(self):
        self.use(self.config())
        with self.r.lock(store.k_pool_lock(self.pool), timeout=60):
            self.spawn_ok("--as", "c1", "--harness", "cloud", "--model", "cloud-1")
            self.spawn_ok("--as", "c2", "--role", "worker")

    def test_a_respawn_does_not_count_its_own_slot(self):
        self.use(self.config(capacity=1))
        self.run_thebees("local", "only")
        first = self.spawn_ok("--as", "w1")
        os.kill(first["pid"], signal.SIGKILL)
        self.wait_for(lambda: subprocess.run(["kill", "-0", str(first["pid"])], capture_output=True).returncode)
        again = self.spawn_ok("--as", "w1")
        self.assertEqual(again["harness"], "gpu")

    def test_respawning_a_retired_member_holds_its_slot_before_the_worker_starts(self):
        self.use(self.config(capacity=1))
        self.fill_the_pool()
        self.run_thebees("stop", "a1", "done")
        self.wait_for(lambda: self.member("a1").get("state") == "retired")
        self.assertEqual(self.seat_row(self.room_b)["free"], 1)
        args = types.SimpleNamespace(room=self.room, agent="a1", role="worker", workspace=None, group=None, track=None)
        with mock.patch.dict(os.environ, {"THEBEES_STATE_DIR": os.path.join(self.tmp, "state")}):
            spawn.join_or_rejoin(self.r, args, {"harness": "gpu", "model": MODEL, "effort": None})
        self.assertEqual(self.member("a1")["state"], "waiting")
        self.assertEqual(self.seat_row(self.room_b)["free"], 0)

    def test_a_spawn_reads_the_clock_once(self):
        self.use(self.config(section="local: {roles: [simple]}\n"))
        reads = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                reads.append(1)
                return super().now(tz)

        args = types.SimpleNamespace(
            url=URL, room=self.room, room_given=True, agent="s1", harness=None, model=None, effort=None, role="simple",
            group=None, workspace=None, brief=None, frm="coordinator", base=None, track=None,
        )
        env = {
            "THEBEES_KEY_PREFIX": self.prefix,
            "THEBEES_STATE_DIR": os.path.join(self.tmp, "state"),
            "THEBEES_CONFIG": self.env["THEBEES_CONFIG"],
        }
        with mock.patch.dict(os.environ, env), mock.patch.object(spawn, "refuse_if_sandboxed"), \
                mock.patch.object(spawn, "start_worker", return_value=(0, "log")), \
                mock.patch.object(spawn.datetime, "datetime", Clock), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(spawn.run_spawn(args), 0)
        self.assertEqual(len(reads), 1)

    def stop_and_wait(self, agent="w1"):
        self.thebees("stop", agent, "switching seats")
        self.wait_for(lambda: self.member(agent).get("state") == "retired")

    def wake(self, count, agent="w1"):
        self.thebees("send", "--from", "coord", "--to", agent, f"wake {count}")
        self.wait_for(lambda: self.member(agent).get("turns") == str(count))

    def test_a_session_is_resumed_on_the_same_seat_and_dropped_on_another(self):
        self.use(self.config(capacity=2))
        self.spawn_ok("--as", "w1", "--harness", "cloud", "--model", "cloud-1")
        self.wake(1)
        self.stop_and_wait()
        self.spawn_ok("--as", "w1", "--harness", "cloud", "--model", "cloud-1")
        self.wake(2)
        self.stop_and_wait()
        self.spawn_ok("--as", "w1", "--harness", "gpu", "--model", MODEL)
        self.wake(3)
        self.assertEqual([call["session"] for call in self.seat_calls()], ["", "sess-1", ""])

    def test_the_session_files_are_keyed_by_seat_so_an_old_unkeyed_file_is_never_read(self):
        self.use(self.config(capacity=2))
        folder = os.path.join(self.tmp, "state", self.room)
        os.makedirs(folder)
        for name in ("w1.session", "w1.cloud-old.session"):
            with open(os.path.join(folder, name), "w") as f:
                f.write("old-session")
        self.spawn_ok("--as", "w1", "--harness", "cloud", "--model", "cloud-1")
        self.wake(1)
        self.assertEqual([call["session"] for call in self.seat_calls()], [""])
        self.assertTrue(os.path.exists(os.path.join(folder, "w1.cloud.session")))

    def test_a_local_seat_never_sees_a_session_made_with_another_model(self):
        self.use(self.config(capacity=2).replace(
            f"  - {{model: {MODEL}, index: 48, seats: [gpu]}}\n", f"  - {{model: {MODEL}, index: 48, seats: [gpu]}}\n  - {{model: gpu-box/other, index: 47, seats: [gpu]}}\n"
        ))
        self.spawn_ok("--as", "w1", "--harness", "gpu", "--model", MODEL)
        self.wake(1)
        self.stop_and_wait()
        self.spawn_ok("--as", "w1", "--harness", "gpu", "--model", "gpu-box/other")
        self.wake(2)
        self.stop_and_wait()
        self.spawn_ok("--as", "w1", "--harness", "gpu", "--model", MODEL)
        self.wake(3)
        self.assertEqual([call["session"] for call in self.seat_calls()], ["", "", "sess-1"])

    def run_in_process(self, *extra, role="worker", harness=None, agent="s1", room=None):
        args = types.SimpleNamespace(
            url=URL, room=room or self.room, room_given=True, agent=agent, harness=harness, model=None, effort=None, role=role,
            group=None, workspace=None, brief=None, frm="coordinator", base=None, track=None,
        )
        env = {"THEBEES_STATE_DIR": os.path.join(self.tmp, "state"), "THEBEES_CONFIG": self.env["THEBEES_CONFIG"]}
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(spawn, "refuse_if_sandboxed"), \
                mock.patch.object(spawn, "start_worker", return_value=(0, "log")) as started, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = spawn.run_spawn(args)
        return code, err.getvalue(), started

    def test_a_spawn_that_cannot_get_the_pool_lock_in_time_exits_cleanly_and_joins_nobody(self):
        self.use(self.config(capacity=2))
        self.run_thebees("local", "prefer")
        lock = self.r.lock(store.k_pool_lock(self.pool), timeout=60)
        lock.acquire()
        try:
            with mock.patch.object(spawn, "LOCK_WAIT", 1):
                code, err, started = self.run_in_process()
        finally:
            lock.release()
        self.assertEqual(code, 1)
        self.assertIn(self.pool, err)
        self.assertFalse(self.has_member("s1"))
        started.assert_not_called()

    def test_locks_that_expire_while_a_spawn_works_never_leave_a_member_without_its_worker(self):
        self.server.delay = 1.6
        self.use(self.config(capacity=2))
        self.run_thebees("local", "prefer")
        with mock.patch.object(spawn, "LOCK_LIFE", 1):
            code, err, started = self.run_in_process()
        self.assertEqual(code, 0, err)
        self.assertTrue(self.has_member("s1"))
        started.assert_called_once()

    def test_the_mode_is_read_once_and_inside_the_room_lock(self):
        self.use(self.config(capacity=2, section="local: {roles: [simple]}\n"))
        reads = []
        real = local.get_mode

        def spy(r, room):
            reads.append(bool(self.r.exists(store.k_spawn_lock(room))))
            return real(r, room)

        with mock.patch.object(local, "get_mode", spy):
            code, err, _ = self.run_in_process(role="simple")
        self.assertEqual(code, 0, err)
        self.assertEqual(reads.count(True), 1)

    def test_a_mode_set_to_only_while_a_spawn_waits_for_the_room_lock_still_applies(self):
        self.use(self.config(capacity=2))
        lock = self.r.lock(store.k_spawn_lock(self.room), timeout=60)
        lock.acquire()
        results = []
        thread = threading.Thread(target=lambda: results.append(self.run_in_process(harness="cloud")))
        thread.start()
        time.sleep(0.5)
        self.run_thebees("local", "only")
        lock.release()
        thread.join(30)
        self.assertEqual(results[0][0], 5, results[0][1])
        self.assertFalse(self.has_member("s1"))

    def test_a_retired_member_frees_its_slot(self):
        self.use(self.config(capacity=1))
        self.fill_the_pool()
        self.run_thebees("stop", "a1", "done")
        self.wait_for(lambda: self.member("a1").get("state") == "retired")
        self.assertEqual(self.seat_row(self.room_b)["free"], 1)

    # ---- only -----------------------------------------------------------------------------------

    def test_only_with_a_cloud_harness_exits_5_and_joins_nobody(self):
        self.use(self.config())
        self.run_thebees("local", "only")
        brief = os.path.join(self.tmp, "brief.md")
        with open(brief, "w") as f:
            f.write("do the thing")
        res = self.spawn("--as", "w1", "--harness", "cloud", "--model", "cloud-1", "--brief", brief)
        self.assertEqual(res.returncode, 5)
        self.assertIn(self.room, res.stderr)
        self.assertIn("local-only", res.stderr)
        self.assertIn(f"thebees --room {self.room} local off", res.stderr)
        self.assertFalse(self.has_member("w1"))
        self.assertEqual(self.stream_length(), 0)

    def test_a_coordinator_role_spawn_follows_the_worker_rules(self):
        self.use(self.config())
        self.run_thebees("local", "only")
        res = self.spawn("--as", "boss", "--role", "coordinator", "--harness", "cloud", "--model", "cloud-1")
        self.assertEqual(res.returncode, 5)
        self.assertFalse(self.has_member("boss"))

    def test_only_needs_a_listed_model_on_a_local_seat(self):
        self.use(self.config())
        self.run_thebees("local", "only")
        for extra in ([], ["--model", "somebody-elses-model"]):
            with self.subTest(extra=extra):
                res = self.spawn("--as", "w1", "--harness", "gpu", *extra)
                self.assertEqual(res.returncode, 5)
                self.assertIn(MODEL, res.stderr)
                self.assertFalse(self.has_member("w1"))
        auto = self.spawn("--as", "w2", "--model", "somebody-elses-model")
        self.assertEqual(auto.returncode, 5)
        self.assertIn(MODEL, auto.stderr)
        self.assertEqual(self.stream_length(), 0)

    def test_only_spawns_a_local_seat_with_a_listed_model_and_never_runs_the_picker(self):
        self.use(self.config(capacity=2, picker="sys.exit(1)"))
        self.run_thebees("local", "only")
        out = self.spawn_ok("--as", "w1", "--role", "worker")
        self.assertEqual((out["harness"], out["model"]), ("gpu", MODEL))
        explicit = self.spawn_ok("--as", "w2", "--harness", "gpu", "--model", MODEL)
        self.assertEqual(explicit["harness"], "gpu")
        self.assertFalse(os.path.exists(self.marker))

    def test_a_track_survives_the_pool_locks_on_a_spawn_and_a_respawn(self):
        self.use(self.config(capacity=2))
        self.run_thebees("local", "only")
        first = self.spawn_ok("--as", "w1", "--track", "parser")
        self.assertEqual(self.member("w1")["track"], "parser")
        os.kill(first["pid"], signal.SIGKILL)
        self.wait_for(lambda: subprocess.run(["kill", "-0", str(first["pid"])], capture_output=True).returncode)
        self.spawn_ok("--as", "w1", "--track", "lexer")
        self.assertEqual((self.member("w1")["track"], self.member("w1")["state"]), ("lexer", "waiting"))

    def test_an_unknown_mode_in_redis_is_treated_as_only(self):
        self.use(self.config())
        self.r.hset(store.k_meta(self.room), "local_mode", "bogus")
        self.assertEqual(self.status()["mode"], "only")
        res = self.spawn("--as", "w1", "--harness", "cloud")
        self.assertEqual(res.returncode, 5)

    def test_without_local_seats_prefer_falls_back_and_only_exits_5(self):
        self.use(self.config(local_seat=False))
        self.run_thebees("local", "prefer")
        out = self.spawn("--as", "w1")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.pids.append(json.loads(out.stdout)["pid"])
        self.assertEqual(json.loads(out.stdout)["harness"], "cloud")
        self.assertIn("no local seats", out.stderr)
        self.run_thebees("local", "only", room=self.room_b)
        res = self.spawn("--as", "w2", room=self.room_b)
        self.assertEqual(res.returncode, 5)
        self.assertIn("no local seats", res.stderr)

    def test_a_failing_picker_stops_an_unset_room_as_before(self):
        self.use(self.config(picker="sys.exit(1)"))
        res = self.spawn("--as", "w1", "--role", "worker")
        self.assertEqual(res.returncode, 1)
        self.assertIn("picker", res.stderr)
        self.assertIn("exited 1", res.stderr)
        self.assertTrue(os.path.exists(self.marker))

    # ---- worker start-up ------------------------------------------------------------------------

    def run_worker(self, agent, seat, *args):
        return subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", agent, seat, *args],
            capture_output=True, text=True, env=self.env, timeout=30,
        )

    def test_a_worker_refuses_to_start_a_cloud_seat_in_an_only_room(self):
        self.use(self.config())
        self.join_coordinator()
        self.thebees("join", "--as", "w1", "--replay", "--role", "worker", "--harness", "cloud")
        self.run_thebees("local", "only")
        res = self.run_worker("w1", "cloud")
        self.assertEqual(res.returncode, 5, res.stderr)
        self.assertEqual(self.member("w1")["state"], "retired")
        notes = [p for p in self.posts() if p["kind"] == "system"]
        self.assertEqual(len(notes), 1)
        self.assertEqual((notes[0]["from"], notes[0]["to"]), ("w1", "coordinator"))
        self.assertIn("local-only", notes[0]["body"])
        self.assertIn("w1", notes[0]["body"])
        self.assertEqual(self.seat_calls(), [])

    def test_a_worker_refuses_a_local_seat_with_a_model_the_config_does_not_list(self):
        self.use(self.config())
        self.thebees("join", "--as", "w1", "--role", "worker", "--harness", "gpu")
        self.run_thebees("local", "only")
        self.assertEqual(self.run_worker("w1", "gpu", "--model", "elsewhere/other").returncode, 5)
        self.assertEqual(self.run_worker("w1", "gpu").returncode, 5)

    def test_a_worker_on_a_local_seat_with_a_listed_model_starts_in_an_only_room(self):
        self.use(self.config())
        self.run_thebees("local", "only")
        self.thebees("join", "--as", "w1", "--role", "worker", "--harness", "gpu")
        proc = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "worker", "w1", "gpu", "--model", MODEL],
            env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.procs.append(proc)
        self.wait_for(lambda: self.member("w1").get("state") == "waiting")

    # ---- the local command ----------------------------------------------------------------------

    def test_setting_a_mode_needs_an_explicit_room(self):
        self.use(self.config())
        res = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "local", "only"],
            capture_output=True, text=True, env=dict(self.env, THEBEES_ROOM=self.room), timeout=30,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("--room", res.stderr)
        self.assertIsNone(self.r.hget(store.k_meta(self.room), "local_mode"))

    def test_local_sets_prints_and_clears_the_mode(self):
        self.use(self.config())
        self.assertIsNone(self.status()["mode"])
        for mode in ("prefer", "only"):
            res = self.run_thebees("local", mode)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(self.status()["mode"], mode)
            self.assertIn(mode, self.run_thebees("local").stdout)
        self.assertEqual(self.run_thebees("local", "off").returncode, 0)
        self.assertIsNone(self.status()["mode"])
        self.assertIsNone(self.r.hget(store.k_meta(self.room), "local_mode"))

    def test_local_reports_pools_free_slots_and_models(self):
        self.use(self.config(capacity=3))
        self.spawn_ok("--as", "a1", "--harness", "gpu", "--model", MODEL)
        self.wait_for(lambda: self.member("a1").get("state") == "waiting")
        row = self.seat_row()
        self.assertEqual(
            {k: row[k] for k in ("seat", "pool", "capacity", "used", "free", "up", "models")},
            {"seat": "gpu", "pool": self.pool, "capacity": 3, "used": 1, "free": 2, "up": True, "models": [MODEL]},
        )
        self.assertAlmostEqual(row["score"], 100 * 2 / 3)
        text = self.run_thebees("local").stdout
        self.assertIn("1/3", text)
        self.assertIn(self.pool, text)

    def test_local_with_no_local_seats_says_so(self):
        self.use(self.config(local_seat=False))
        self.assertEqual(self.status()["seats"], [])
        self.assertIn("no local seats", self.run_thebees("local").stdout)

    def test_only_lists_running_cloud_workers_and_stops_none_of_them(self):
        self.use(self.config())
        cloud = self.spawn_ok("--as", "c1", "--harness", "cloud", "--model", "cloud-1")
        self.wait_for(lambda: self.member("c1").get("state") == "waiting")
        self.thebees("join", "--as", "boss-pane", "--role", "coordinator", "--harness", "cloud")
        res = self.run_thebees("local", "only")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("c1", res.stdout)
        self.assertIn(f"thebees --room {self.room} stop c1", res.stdout)
        self.assertNotIn("boss-pane", res.stdout)
        os.kill(cloud["pid"], 0)
        self.assertEqual(self.member("c1")["state"], "waiting")
        self.assertEqual([w["agent"] for w in self.status()["cloud_workers"]], ["c1"])

    def test_archive_and_unarchive_keep_the_mode_and_clear_drops_it(self):
        self.use(self.config())
        self.run_thebees("local", "only")
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("send", "--from", "coord", "--to", "all", "hello")
        archived = store.archive_room(self.r, self.room, 100, force=True)
        self.assertEqual(archived["status"], "ok")
        self.assertEqual(self.r.hget(store.archive_meta(archived["archive_id"]), "local_mode"), "only")
        self.assertIsNone(local.get_mode(self.r, self.room))
        self.assertEqual(store.unarchive_room(self.r, archived["archive_id"])["status"], "ok")
        self.assertEqual(local.get_mode(self.r, self.room), "only")
        self.assertEqual(store.clear_room(self.r, self.room, force=True)["status"], "ok")
        self.assertIsNone(local.get_mode(self.r, self.room))

    # ---- the default mode -----------------------------------------------------------------------

    def test_default_mode_uses_a_local_seat_for_a_listed_role_inside_the_window(self):
        self.use(self.config(section=f"local: {{roles: [simple], hours: ['{window(-1, 1)}']}}\n"))
        out = self.spawn_ok("--as", "s1", "--role", "simple")
        self.assertEqual((out["harness"], out["model"]), ("gpu", MODEL))

    def test_default_mode_keeps_roles_that_are_not_listed_on_cloud_seats(self):
        self.use(self.config(section=f"local: {{roles: [simple], hours: ['{window(-1, 1)}']}}\n"))
        self.assertEqual(self.spawn_ok("--as", "w1", "--role", "worker")["harness"], "cloud")

    def test_default_mode_stays_on_cloud_outside_the_window(self):
        self.use(self.config(section=f"local: {{roles: [simple], hours: ['{window(2, 3)}']}}\n"))
        self.assertEqual(self.spawn_ok("--as", "s1", "--role", "simple")["harness"], "cloud")

    def test_default_mode_uses_local_outside_the_window_only_when_cloud_headroom_is_below_the_threshold(self):
        section = f"local: {{roles: [simple], hours: ['{window(2, 3)}'], below: 20}}\n"
        self.use(self.config(capacity=2, section=section, picker='print(\'{"cloud": 5}\')'))
        self.assertEqual(self.spawn_ok("--as", "s1", "--role", "simple")["harness"], "gpu")
        self.use(self.config(capacity=2, section=section, picker='print(\'{"cloud": 50}\')'))
        self.assertEqual(self.spawn_ok("--as", "s2", "--role", "simple")["harness"], "cloud")

    def test_below_alone_keeps_local_seats_for_when_the_cloud_runs_low(self):
        section = "local: {roles: [simple], below: 20}\n"
        self.use(self.config(capacity=3, section=section, picker='print(\'{"cloud": 90}\')'))
        self.assertEqual(self.spawn_ok("--as", "s1", "--role", "simple")["harness"], "cloud")
        self.use(self.config(capacity=3, section=section, picker='print(\'{"cloud": 10}\')'))
        self.assertEqual(self.spawn_ok("--as", "s2", "--role", "simple")["harness"], "gpu")

    def test_default_mode_never_picks_a_full_or_down_local_seat(self):
        self.use(self.config(section="local: {roles: [simple]}\n", probe=closed_port_url()))
        self.assertEqual(self.spawn_ok("--as", "s1", "--role", "simple")["harness"], "cloud")

    # ---- prefer ---------------------------------------------------------------------------------

    def test_prefer_takes_a_local_seat_for_any_role_and_waives_the_band_minimum(self):
        self.use(self.config())
        self.run_thebees("local", "prefer")
        out = self.spawn_ok("--as", "w1", "--role", "worker")
        self.assertEqual((out["harness"], out["model"]), ("gpu", MODEL))

    def test_prefer_falls_back_to_cloud_when_the_seat_is_down_and_says_so(self):
        self.use(self.config(probe=closed_port_url()))
        self.run_thebees("local", "prefer")
        res = self.spawn("--as", "w1", "--role", "worker")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.pids.append(json.loads(res.stdout)["pid"])
        self.assertEqual(json.loads(res.stdout)["harness"], "cloud")
        self.assertIn("prefers local", res.stderr)
        self.assertIn("refused", res.stderr)

    def test_prefer_honors_an_explicit_cloud_harness(self):
        self.use(self.config())
        self.run_thebees("local", "prefer")
        self.assertEqual(self.spawn_ok("--as", "w1", "--harness", "cloud", "--model", "cloud-1")["harness"], "cloud")

    # ---- doctor ---------------------------------------------------------------------------------

    def test_doctor_reports_the_probe_of_each_local_seat(self):
        self.use(self.config(probe=closed_port_url()))
        report = json.loads(self.run_thebees("--json", "doctor").stdout)
        self.assertFalse(report["seats"]["gpu"]["probe"]["up"])
        self.assertIn("refused", report["seats"]["gpu"]["probe"]["reason"])
        self.assertNotIn("probe", report["seats"]["cloud"])


if __name__ == "__main__":
    unittest.main()
