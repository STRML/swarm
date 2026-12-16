"""Tests for optional blocked-worker failover (`failover: true`)."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import uuid
from unittest import mock

try:
    import redis
except ImportError:  # pragma: no cover
    redis = None

from thebees import blocks, store, worker
from thebees import config as thebees_config

try:
    from tests.e2e_isolation import isolate_redis_keys
except ModuleNotFoundError:
    from e2e_isolation import isolate_redis_keys

try:
    from tests.probe_server import ProbeServer
except ModuleNotFoundError:
    from probe_server import ProbeServer

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
SRC = os.path.join(ROOT, "src")
URL = os.environ.get("THEBEES_TEST_URL", "redis://127.0.0.1:6379/15")


def redis_up():
    try:
        up = redis is not None and redis.Redis.from_url(URL).ping()
    except redis.RedisError:
        up = False
    if not up and os.environ.get("THEBEES_TEST_REQUIRE_REDIS"):
        raise RuntimeError(f"THEBEES_TEST_REQUIRE_REDIS is set but Redis is not reachable at {URL}")
    return up


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


FAILOVER_SEAT = textwrap.dedent("""\
    import json, os, subprocess, sys
    seat_name = sys.argv[1]
    state_root = sys.argv[2]
    prompt = sys.stdin.read()
    argv = sys.argv[3:]
    resumed = argv[argv.index("--resume") + 1] if "--resume" in argv else ""
    sid = resumed or (argv[argv.index("--session-id") + 1] if "--session-id" in argv else f"sid-{seat_name}")
    log = os.path.join(state_root, "calls.jsonl")
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "seat": seat_name,
            "agent": os.environ.get("THEBEES_AGENT", ""),
            "resumed": resumed,
            "sid": sid,
            "base": os.environ.get("THEBEES_BASE", ""),
            "cwd": os.getcwd(),
            "prompt": prompt,
        }) + "\\n")
    mode_path = os.path.join(state_root, f"{seat_name}.mode")
    mode = open(mode_path, encoding="utf-8").read().strip() if os.path.exists(mode_path) else "ok"
    if mode == "billing":
        print(json.dumps({
            "type": "result", "subtype": "error_during_execution", "is_error": True,
            "result": "Credit balance is too low",
        }))
        sys.exit(1)
    subprocess.run([
        sys.executable, "-m", "thebees", "--url", os.environ["THEBEES_REDIS_URL"],
        "--room", os.environ["THEBEES_ROOM"], "send", "--from", os.environ["THEBEES_AGENT"],
        "--to", "coord", f"done on {seat_name}",
    ], check=True, capture_output=True, timeout=10)
    print(json.dumps({
        "type": "result", "result": f"done on {seat_name}", "session_id": sid,
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }))
""")


class FailoverConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_config_failover_defaults_false_and_validates_bool(self):
        cfg_path = os.path.join(self.tmp, "thebees.yaml")
        self.assertIs(thebees_config.load(cfg_path)["failover"], False)

        for value, expected in (("true", True), ("false", False)):
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(f"failover: {value}\n")
            self.assertIs(thebees_config.load(cfg_path)["failover"], expected)

        for bad in ('"yes"', "1", "0", "[]", "null"):
            with self.subTest(bad=bad):
                with open(cfg_path, "w", encoding="utf-8") as f:
                    f.write(f"failover: {bad}\n")
                with self.assertRaises(SystemExit) as caught:
                    thebees_config.load(cfg_path)
                self.assertIn("failover", str(caught.exception))


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class FailoverE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.room = "swfo-" + uuid.uuid4().hex[:8]
        self.prefix = isolate_redis_keys(self)
        self.r = redis.Redis.from_url(URL, decode_responses=True)
        self.home = os.path.join(self.tmp, "home")
        self.state = os.path.join(self.tmp, "state")
        self.codex = os.path.join(self.tmp, "codex")
        self.claude_dir = os.path.join(self.tmp, "claude-cfg")
        self.work = os.path.join(self.tmp, "work")
        for folder in (self.home, self.state, self.codex, self.claude_dir, self.work):
            os.makedirs(folder, exist_ok=True)
        self.seat_script = os.path.join(self.tmp, "failover_seat.py")
        with open(self.seat_script, "w", encoding="utf-8") as f:
            f.write(FAILOVER_SEAT)
        self.cfg_path = os.path.join(self.tmp, "thebees.yaml")
        pypath = os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p)
        self.env = {
            "THEBEES_KEY_PREFIX": self.prefix,
            "THEBEES_HOME": self.home,
            "HOME": self.home,
            "THEBEES_STATE_DIR": self.state,
            "CODEX_HOME": self.codex,
            "CLAUDE_CONFIG_DIR": self.claude_dir,
            "THEBEES_CONFIG": self.cfg_path,
            "THEBEES_REDIS_URL": URL,
            "THEBEES_ROOM": self.room,
            "THEBEES_COORDINATOR": "coord",
            "THEBEES_WAIT_SECS": "0.1",
            "THEBEES_HEARTBEAT_SECS": "0.2",
            "THEBEES_COALESCE_SECS": "0",
            "THEBEES_BLOCK_PROBE_SECS": "30",
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": pypath,
        }
        self.pids = []

    def tearDown(self):
        # Stop any live worker processes (including respawned failover workers via pid files).
        room_dir = os.path.join(self.state, self.room)
        if os.path.isdir(room_dir):
            for name in os.listdir(room_dir):
                if name.endswith(".pid"):
                    try:
                        self.pids.append(int(read_text(os.path.join(room_dir, name)).strip()))
                    except (OSError, ValueError):
                        pass
        for pid in set(self.pids):
            if pid == os.getpid():
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for pid in set(self.pids):
            if pid == os.getpid():
                continue
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if not pid_alive(pid):
                    break
                time.sleep(0.05)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        prefix = store.key_prefix()
        for key in self.r.scan_iter(match=f"{prefix}:*:{self.room}*"):
            self.r.delete(key)
        self.r.delete(store.k_stream(self.room))
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seat_launcher(self, name):
        return [sys.executable, self.seat_script, name, self.tmp]

    def set_mode(self, seat_name, mode):
        with open(os.path.join(self.tmp, f"{seat_name}.mode"), "w", encoding="utf-8") as f:
            f.write(mode)

    def write_config(self, cfg):
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def base_config(self, *, failover=True, seats=None, models=None, extra=None):
        cfg = {
            "failover": failover,
            "coalesce_seconds": 0,
            "seats": seats or {
                "seat-a": {"kind": "claude", "launcher": self.seat_launcher("seat-a")},
                "seat-b": {"kind": "claude", "launcher": self.seat_launcher("seat-b")},
            },
            "models": models or [
                {"model": "m-a", "index": 56, "seats": ["seat-a"]},
                {"model": "m-b", "index": 55, "seats": ["seat-b"]},
            ],
            "roles": {
                "worker": {"min": 50, "max": 60},
                "verifier": {"min": 50, "max": 60, "writes": False},
            },
        }
        if extra:
            cfg.update(extra)
        return cfg

    def thebees(self, *args, env=None, timeout=20):
        try:
            from tests.inproc_cli import run_cli_inproc
        except ModuleNotFoundError:
            from inproc_cli import run_cli_inproc
        return run_cli_inproc(
            ("--url", URL, "--room", self.room, *args),
            env={**self.env, **(env or {})},
            timeout=timeout,
        )

    def spawn_ok(self, *args):
        res = self.thebees("spawn", *args)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        out = json.loads(res.stdout)
        self.pids.append(out["pid"])
        return out

    def wait_for(self, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        self.fail(f"timed out; roster={self.member()!r}; posts={self.posts()[-6:]!r}")

    def member(self, agent="w1"):
        return self.r.hgetall(store.k_member(self.room, agent))

    def posts(self):
        return [f for _, f in self.r.xrange(store.k_stream(self.room))]

    def calls(self):
        path = os.path.join(self.tmp, "calls.jsonl")
        if not os.path.exists(path):
            return []
        return [json.loads(line) for line in read_text(path).splitlines() if line.strip()]

    def pid_of(self, agent="w1"):
        path = os.path.join(self.state, self.room, f"{agent}.pid")
        return int(read_text(path).strip()) if os.path.exists(path) else None

    def test_failover_off_by_default_stays_blocked(self):
        cfg = self.base_config(failover=False)
        del cfg["failover"]
        self.write_config(cfg)
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.set_mode("seat-a", "billing")
        out = self.spawn_ok("--as", "w1", "--role", "worker", "--workspace", self.work)
        self.assertEqual(out["harness"], "seat-a")
        self.thebees("send", "--from", "coord", "--to", "w1", "task 1")
        self.wait_for(lambda: self.member().get("state") == "blocked")
        time.sleep(0.8)
        self.assertEqual(self.member()["harness"], "seat-a")
        self.assertEqual(self.member()["state"], "blocked")
        self.assertFalse(any("moved from" in p["body"] for p in self.posts()))

    def test_failover_moves_role_worker_preserves_metadata_brief_unread_and_clears_stall(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        brief_path = os.path.join(self.tmp, "brief.md")
        with open(brief_path, "w", encoding="utf-8") as f:
            f.write("BRIEF_BODY_FOR_FAILOVER_TEST")
        out = self.spawn_ok(
            "--as", "w1", "--from", "coord", "--role", "worker", "--track", "t1", "--group", "devs",
            "--workspace", self.work, "--base", "origin/main", "--brief", brief_path,
        )
        old_pid = out["pid"]
        self.assertEqual(out["harness"], "seat-a")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")

        # Now seat-a fails with billing error on turn 2; w1 should fail over to seat-b.
        self.set_mode("seat-a", "billing")
        self.thebees("send", "--from", "coord", "--to", "w1", "SECOND_TASK_UNREAD")
        self.wait_for(lambda: any(p["body"] == "done on seat-b" for p in self.posts()), timeout=20)
        self.wait_for(lambda: not pid_alive(old_pid), timeout=10)

        new_pid = self.pid_of("w1")
        self.assertIsNotNone(new_pid)
        self.assertNotEqual(new_pid, old_pid)
        self.assertTrue(pid_alive(new_pid))

        # Roster & stall check.
        roster = json.loads(self.thebees("--json", "roster").stdout)
        w1_row = next(row for row in roster if row["agent"] == "w1")
        self.assertEqual(w1_row["harness"], "seat-b")
        self.assertEqual(w1_row["model"], "m-b")
        self.assertEqual(w1_row["role"], "worker")
        self.assertEqual(w1_row["track"], "t1")
        self.assertEqual(w1_row["workspace"], self.work)
        self.assertEqual(w1_row["groups"], ["devs"])
        self.assertNotIn("auto_seat", w1_row)
        self.assertNotIn("failover_at", w1_row)
        self.assertIsNone(store.stalled_room(self.r, self.room, minutes=0))

        # Move post to coordinator: "<id> moved from <seat> to <seat>: <reason>".
        move_posts = [p for p in self.posts() if p["body"].startswith("w1 moved from seat-a to seat-b: ")]
        self.assertEqual(len(move_posts), 1, self.posts())
        self.assertEqual(move_posts[0]["to"], "coord")
        self.assertNotIn("\n", move_posts[0]["body"])

        # New seat call got fresh session, catch-up note, brief, own recent post, unread mail, and base.
        b_calls = [c for c in self.calls() if c["seat"] == "seat-b"]
        self.assertEqual(len(b_calls), 1)
        call = b_calls[0]
        self.assertEqual(call["resumed"], "")
        self.assertEqual(call["base"], "origin/main")
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.work))
        self.assertIn("BRIEF_BODY_FOR_FAILOVER_TEST", call["prompt"])
        self.assertIn("SECOND_TASK_UNREAD", call["prompt"])
        self.assertIn("done on seat-a", call["prompt"])
        self.assertIn("thebees tail --room", call["prompt"])

    def test_failover_rate_limited_to_once_per_hour_no_ping_pong(self):
        cfg = self.base_config(
            failover=True,
            seats={
                "seat-a": {"kind": "claude", "launcher": self.seat_launcher("seat-a")},
                "seat-b": {"kind": "claude", "launcher": self.seat_launcher("seat-b")},
                "seat-c": {"kind": "claude", "launcher": self.seat_launcher("seat-c")},
            },
            models=[
                {"model": "m-a", "index": 57, "seats": ["seat-a"]},
                {"model": "m-b", "index": 56, "seats": ["seat-b"]},
                {"model": "m-c", "index": 55, "seats": ["seat-c"]},
            ],
        )
        self.write_config(cfg)
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.set_mode("seat-a", "billing")
        self.set_mode("seat-b", "billing")
        out = self.spawn_ok("--as", "w1", "--role", "worker", "--workspace", self.work)
        self.assertEqual(out["harness"], "seat-a")
        self.thebees("send", "--from", "coord", "--to", "w1", "work")
        # First block fails over seat-a -> seat-b; second block within the hour stays blocked on seat-b.
        self.wait_for(
            lambda: self.member().get("harness") == "seat-b" and self.member().get("state") == "blocked",
            timeout=20,
        )
        time.sleep(0.8)
        self.assertEqual(self.member()["harness"], "seat-b")
        self.assertEqual(self.member()["state"], "blocked")
        self.assertEqual([c["seat"] for c in self.calls() if c["seat"] == "seat-c"], [])

    def test_failover_stays_blocked_when_only_same_seat_or_nothing_available(self):
        cfg = self.base_config(
            failover=True,
            seats={"seat-a": {"kind": "claude", "launcher": self.seat_launcher("seat-a")}},
            models=[{"model": "m-a", "index": 56, "seats": ["seat-a"]}],
        )
        self.write_config(cfg)
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.set_mode("seat-a", "billing")
        out = self.spawn_ok("--as", "w1", "--role", "worker", "--workspace", self.work)
        pid = out["pid"]
        self.thebees("send", "--from", "coord", "--to", "w1", "work")
        self.wait_for(lambda: self.member().get("state") == "blocked")
        time.sleep(0.8)
        self.assertTrue(pid_alive(pid))
        self.assertEqual(self.member()["harness"], "seat-a")
        self.assertEqual(self.member()["state"], "blocked")

    def test_pinned_harness_never_fails_over(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.set_mode("seat-a", "billing")
        out = self.spawn_ok("--as", "w-harness", "--role", "worker", "--workspace", self.work, "--harness", "seat-a")
        self.assertEqual(out["harness"], "seat-a")
        self.thebees("send", "--from", "coord", "--to", "w-harness", "pinned task")
        self.wait_for(lambda: self.member("w-harness").get("state") == "blocked")
        time.sleep(0.8)
        self.assertEqual(self.member("w-harness")["harness"], "seat-a")
        self.assertEqual(self.member("w-harness")["state"], "blocked")

    def test_pinned_model_never_fails_over(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.set_mode("seat-a", "billing")
        out = self.spawn_ok("--as", "w-model", "--role", "worker", "--workspace", self.work, "--model", "m-a")
        self.assertEqual(out["harness"], "seat-a")
        self.thebees("send", "--from", "coord", "--to", "w-model", "pinned task")
        self.wait_for(lambda: self.member("w-model").get("state") == "blocked")
        time.sleep(0.8)
        self.assertEqual(self.member("w-model")["harness"], "seat-a")
        self.assertEqual(self.member("w-model")["state"], "blocked")

    def test_local_only_room_picks_only_local_seat_or_retires(self):
        server = ProbeServer()
        self.addCleanup(server.stop)
        gpu_seat = f"gpu-{self.room}"
        local_cmd = os.path.join(self.tmp, "local_seat.py")
        with open(local_cmd, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(f"""\
                import json, os, subprocess, sys
                prompt = sys.stdin.read()
                with open({os.path.join(self.tmp, 'calls.jsonl')!r}, "a", encoding="utf-8") as out:
                    out.write(json.dumps({{"seat": {gpu_seat!r}, "prompt": prompt}}) + "\\n")
                subprocess.run([
                    sys.executable, "-m", "thebees", "--url", os.environ["THEBEES_REDIS_URL"],
                    "--room", os.environ["THEBEES_ROOM"], "send", "--from", os.environ["THEBEES_AGENT"],
                    "--to", "coord", "done on gpu",
                ], check=True, capture_output=True, timeout=10)
            """))
        cfg = self.base_config(
            failover=True,
            seats={
                "seat-a": {"kind": "claude", "launcher": self.seat_launcher("seat-a")},
                "seat-b": {"kind": "claude", "launcher": self.seat_launcher("seat-b")},
                gpu_seat: {
                    "kind": "cmd", "local": True, "pool": gpu_seat, "capacity": 2,
                    "probe": server.url, "command": [sys.executable, local_cmd],
                },
            },
            models=[
                {"model": "m-a", "index": 56, "seats": ["seat-a"]},
                {"model": "m-b", "index": 55, "seats": ["seat-b"]},
                {"model": "local-m", "index": 50, "seats": [gpu_seat]},
            ],
        )
        self.write_config(cfg)
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        out = self.spawn_ok("--as", "w1", "--role", "worker", "--workspace", self.work)
        self.assertEqual(out["harness"], "seat-a")
        self.wait_for(lambda: self.member().get("state") == "waiting")

        # Switch room to local-only, then block seat-a: must move to gpu (NOT cloud seat-b).
        self.assertEqual(self.thebees("local", "only").returncode, 0)
        self.set_mode("seat-a", "billing")
        self.thebees("send", "--from", "coord", "--to", "w1", "local failover task")
        self.wait_for(lambda: any(p["body"] == "done on gpu" for p in self.posts()), timeout=20)
        self.assertEqual(self.member()["harness"], gpu_seat)
        self.assertEqual([c for c in self.calls() if c["seat"] == "seat-b"], [])

        # When local probe is down in a local-only room, a cloud worker that cannot move retires under PR 27's rule.
        self.thebees("local", "off")
        out2 = self.spawn_ok("--as", "w2", "--role", "worker", "--workspace", self.work)
        self.assertEqual(out2["harness"], "seat-b")
        self.wait_for(lambda: self.member("w2").get("state") == "waiting")
        server.status = 500
        self.assertEqual(self.thebees("local", "only").returncode, 0)
        self.set_mode("seat-b", "billing")
        self.thebees("send", "--from", "coord", "--to", "w2", "no local up")
        self.wait_for(lambda: self.member("w2").get("state") == "retired", timeout=15)
        self.wait_for(lambda: not pid_alive(out2["pid"]), timeout=10)
        self.assertEqual(self.member("w2")["harness"], "seat-b")
        self.assertIn("local-only", self.member("w2").get("doing", ""))
        self.assertTrue(any("local-only" in p["body"] and p["from"] == "w2" for p in self.posts()))

    def test_failover_prefetches_scores_outside_locks(self):
        lock_log = os.path.join(self.tmp, "lock-states")
        meter_py = os.path.join(self.tmp, "lock_meter.py")
        with open(meter_py, "w", encoding="utf-8") as f:
            f.write(
                "import os, redis\n"
                "r = redis.Redis.from_url(os.environ['THEBEES_REDIS_URL'])\n"
                "room = os.environ['THEBEES_ROOM']\n"
                "prefix = os.environ.get('THEBEES_KEY_PREFIX') or 'thebees'\n"
                "held = r.exists(f'{prefix}:lock:spawn:{room}')\n"
                f"open({lock_log!r}, 'a').write('locked\\n' if held else 'free\\n')\n"
                "print(20)\n"
            )
        cfg = self.base_config(
            failover=True,
            seats={
                "seat-a": {"kind": "claude", "launcher": self.seat_launcher("seat-a"), "meter": {"command": [sys.executable, meter_py]}},
                "seat-b": {"kind": "claude", "launcher": self.seat_launcher("seat-b"), "meter": {"command": [sys.executable, meter_py]}},
            },
            extra={"headroom": {"daily_pct": 14, "floor_pct": 5, "refresh_minutes": 0}},
        )
        self.write_config(cfg)
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.set_mode("seat-a", "billing")
        self.spawn_ok("--as", "w1", "--role", "worker", "--workspace", self.work)
        self.thebees("send", "--from", "coord", "--to", "w1", "trigger failover")
        self.wait_for(lambda: any(p["body"] == "done on seat-b" for p in self.posts()), timeout=20)
        lines = read_text(lock_log).splitlines()
        self.assertGreaterEqual(len(lines), 3)
        self.assertTrue(all(line == "free" for line in lines), lines)

    def test_failover_failure_keeps_old_worker_blocked_and_reports_why(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker", "--harness", "seat-a", "--model", "m-a", "--workspace", self.work)
        self.r.hset(store.k_member(self.room, "w1"), mapping={"auto_seat": "1", "state": "blocked", "failure_id": "1-0", "failure_kind": "blocked", "failure_reason": "Credit balance is too low"})
        with mock.patch.dict(os.environ, self.env):
            cfg = thebees_config.load(self.cfg_path)
            w = worker.Worker(
                type("Args", (), {
                    "agent": "w1", "harness": "seat-a", "model": "m-a", "effort": None,
                    "workspace": self.work, "url": URL, "room": self.room,
                })(),
                cfg,
            )
            with open(w.path("pid"), "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
            mark = blocks.Mark.new(blocks.Fatal("billing", "Credit balance is too low"), default=300, cap=3600)
            key = blocks.Key("pool", "seat-a")
            blocks.record(key, mark)
            with mock.patch("thebees.spawn.launch_worker", side_effect=OSError("spawn exploded")):
                moved = w.attempt_failover([(key, mark)])
        self.assertFalse(moved)
        m = self.member("w1")
        self.assertEqual(m["harness"], "seat-a")
        self.assertEqual(m["state"], "blocked")
        self.assertNotIn("failover_at", m)
        self.assertEqual(self.pid_of("w1"), os.getpid())
        self.assertTrue(any("failover" in p["body"].lower() and "spawn exploded" in p["body"] for p in self.posts()))
        self.assertFalse(any("moved from" in p["body"] for p in self.posts()))

    def test_failover_early_exit_rolls_back_brief_and_redis(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker", "--harness", "seat-a", "--model", "m-a", "--workspace", self.work)
        self.thebees("send", "--from", "coord", "--to", "@w1", "--topic", "brief", "ORIGINAL_BRIEF")
        # Move cursor past brief so failover re-sends it, then verify rollback deletes the re-sent brief.
        head = self.r.xrevrange(store.k_stream(self.room), count=1)[0][0]
        self.r.set(store.k_cursor(self.room, "w1"), head)
        self.r.hset(store.k_member(self.room, "w1"), mapping={
            "auto_seat": "1", "state": "blocked", "failure_id": "1-0",
            "failure_kind": "blocked", "failure_reason": "Credit balance is too low",
        })
        with mock.patch.dict(os.environ, self.env):
            cfg = thebees_config.load(self.cfg_path)
            w = worker.Worker(
                type("Args", (), {
                    "agent": "w1", "harness": "seat-a", "model": "m-a", "effort": None,
                    "workspace": self.work, "url": URL, "room": self.room,
                })(),
                cfg,
            )
            with open(w.path("pid"), "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
            mark = blocks.Mark.new(blocks.Fatal("billing", "Credit balance is too low"), default=300, cap=3600)
            key = blocks.Key("pool", "seat-a")
            blocks.record(key, mark)

            def dying_worker(args, seat, *, extra_env=None):
                proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(2)"], start_new_session=True)
                return proc, os.path.join(self.state, self.room, "w1.log")

            with mock.patch("thebees.spawn.launch_worker", side_effect=dying_worker):
                moved = w.attempt_failover([(key, mark)])
        self.assertFalse(moved)
        m = self.member("w1")
        self.assertEqual(m["harness"], "seat-a")
        self.assertEqual(m["state"], "blocked")
        self.assertNotIn("failover_at", m)
        self.assertEqual(self.pid_of("w1"), os.getpid())
        briefs = [p for p in self.posts() if p["topic"] == "brief"]
        self.assertEqual(len(briefs), 1)
        self.assertTrue(any("exited 2" in p["body"] for p in self.posts()))

    def test_failover_skips_overdue_marks(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker", "--harness", "seat-a", "--model", "m-a", "--workspace", self.work)
        self.r.hset(store.k_member(self.room, "w1"), mapping={"auto_seat": "1", "state": "blocked"})
        with mock.patch.dict(os.environ, self.env):
            cfg = thebees_config.load(self.cfg_path)
            w = worker.Worker(
                type("Args", (), {
                    "agent": "w1", "harness": "seat-a", "model": "m-a", "effort": None,
                    "workspace": self.work, "url": URL, "room": self.room,
                })(),
                cfg,
            )
            overdue_mark = blocks.Mark(
                code="billing", reason="Credit balance is too low",
                created_at=time.time() - 1200, next_probe_at=time.time() - 500, delay=300,
            )
            key = blocks.Key("pool", "seat-a")
            self.assertTrue(overdue_mark.overdue())
            self.assertFalse(w.should_attempt_failover([(key, overdue_mark)]))

    def test_failover_respects_vendor_docks_for_track_verifier(self):
        cfg = self.base_config(
            failover=True,
            seats={
                "claude-a": {"kind": "claude", "launcher": self.seat_launcher("claude-a")},
                "claude-b": {"kind": "claude", "launcher": self.seat_launcher("claude-b")},
                "codex-b": {"kind": "codex", "launcher": self.seat_launcher("codex-b")},
            },
            models=[
                {"model": "claude-sonnet-5-5", "index": 56, "seats": ["claude-a", "claude-b"]},
                {"model": "gpt-6.2-sol", "index": 55, "seats": ["codex-b"]},
            ],
        )
        self.write_config(cfg)
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        # A Claude writer already wrote on track t1; codex-b should win over claude-b on verifier failover.
        self.thebees("join", "--as", "writer1", "--role", "worker", "--track", "t1", "--harness", "claude-a", "--model", "claude-sonnet-5-5")
        self.thebees("join", "--as", "v1", "--role", "verifier", "--track", "t1", "--harness", "claude-a", "--model", "claude-sonnet-5-5", "--workspace", self.work)
        self.r.hset(store.k_member(self.room, "v1"), mapping={"auto_seat": "1", "state": "blocked"})
        from thebees import spawn as thebees_spawn
        import datetime
        with mock.patch.dict(os.environ, self.env):
            loaded = thebees_config.load(self.cfg_path)
            mark = blocks.Mark.new(blocks.Fatal("billing", "Credit balance is too low"), default=300, cap=3600)
            key = blocks.Key("pool", "claude-a")
            blocks.record(key, mark)
            args = type("Args", (), {
                "agent": "v1", "room": self.room, "url": URL, "harness": None, "model": None,
                "effort": None, "role": "verifier", "track": "t1", "group": [], "workspace": self.work,
                "brief": None, "frm": "coord", "base": None,
            })()
            seat, _ = thebees_spawn.failover_pick_and_join(loaded, args, self.r, datetime.datetime.now(), "claude-a")
        self.assertIsNotNone(seat)
        self.assertEqual(seat["harness"], "codex-b")

    def test_failover_keeps_replay_floor_and_stop_sentinel(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        from thebees import spawn as thebees_spawn
        import datetime
        with mock.patch.dict(os.environ, self.env):
            loaded = thebees_config.load(self.cfg_path)
            args = type("Args", (), {
                "agent": "w1", "room": self.room, "url": URL, "harness": None, "model": None,
                "effort": None, "role": "worker", "track": "", "group": [], "workspace": self.work,
                "brief": None, "frm": "coord", "base": "",
            })()
            self.r.xadd(store.k_stream(self.room), store.make_fields("coord", "@w1", "brief text", topic="brief"))
            thebees_spawn.join_or_rejoin(self.r, args, {"harness": "seat-a", "model": "m-a", "effort": None})
            original_floor = self.member("w1").get("replay_floor")
            sentinel = os.path.join(self.state, self.room, "stop-w1")
            os.makedirs(os.path.dirname(sentinel), exist_ok=True)
            with open(sentinel, "w", encoding="utf-8") as f:
                f.write("stop now\n")
            # A thebees done arrives during the failover pick window.
            store.finish_room(self.r, self.room, store.finish_fields("coord", "wrap up"))
            mark = blocks.Mark.new(blocks.Fatal("billing", "Credit balance is too low"), default=300, cap=3600)
            blocks.record(blocks.Key("pool", "seat-a"), mark)
            seat, _ = thebees_spawn.failover_pick_and_join(loaded, args, self.r, datetime.datetime.now(), "seat-a")
        self.assertIsNotNone(seat)
        self.assertEqual(seat["harness"], "seat-b")
        self.assertEqual(self.member("w1").get("replay_floor"), original_floor)
        self.assertTrue(os.path.exists(sentinel))
        msgs, _ = store.read_from_cursor(self.r, self.room, "w1")
        self.assertIn("done", [m["kind"] for m in msgs])

    def test_failover_checks_stop_and_done_before_launch(self):
        for trigger in ("done", "sentinel"):
            with self.subTest(trigger=trigger):
                agent = f"w-{trigger}"
                self.write_config(self.base_config(failover=True))
                self.thebees("join", "--as", "coord", "--role", "coordinator")
                self.thebees("join", "--as", agent, "--role", "worker", "--harness", "seat-a", "--model", "m-a", "--workspace", self.work)
                self.r.hset(store.k_member(self.room, agent), mapping={
                    "auto_seat": "1", "state": "blocked", "failure_id": "1-0",
                    "failure_kind": "blocked", "failure_reason": "Credit balance is too low",
                })
                from thebees import spawn as thebees_spawn
                real_pick = thebees_spawn.failover_pick_and_join

                def pick_then_stop(*a, **kw):
                    res = real_pick(*a, **kw)
                    if trigger == "done":
                        store.finish_room(self.r, self.room, store.finish_fields("coord", "wrap up"))
                    else:
                        sentinel = os.path.join(self.state, self.room, f"stop-{agent}")
                        os.makedirs(os.path.dirname(sentinel), exist_ok=True)
                        with open(sentinel, "w", encoding="utf-8") as f:
                            f.write("stop now\n")
                    return res

                with mock.patch.dict(os.environ, self.env):
                    cfg = thebees_config.load(self.cfg_path)
                    w = worker.Worker(
                        type("Args", (), {
                            "agent": agent, "harness": "seat-a", "model": "m-a", "effort": None,
                            "workspace": self.work, "url": URL, "room": self.room,
                        })(),
                        cfg,
                    )
                    mark = blocks.Mark.new(blocks.Fatal("billing", "Credit balance is too low"), default=300, cap=3600)
                    key = blocks.Key("pool", "seat-a")
                    blocks.record(key, mark)
                    with mock.patch("thebees.spawn.failover_pick_and_join", side_effect=pick_then_stop), \
                         mock.patch("thebees.spawn.launch_worker") as launch_mock:
                        moved = w.attempt_failover([(key, mark)])
                self.assertFalse(moved)
                launch_mock.assert_not_called()
                m = self.member(agent)
                self.assertEqual(m["harness"], "seat-a")
                self.assertEqual(m["state"], "blocked")
                self.assertNotIn("failover_at", m)
                self.assertFalse(any("moved from" in p["body"] for p in self.posts()))
                self.assertFalse(any("failover from" in p["body"] for p in self.posts()))
                if trigger == "done":
                    msgs, _ = store.read_from_cursor(self.r, self.room, agent)
                    self.assertIn("done", [msg["kind"] for msg in msgs])

    def test_failover_lock_busy_does_not_burn_attempt(self):
        self.write_config(self.base_config(failover=True))
        self.thebees("join", "--as", "coord", "--role", "coordinator")
        self.thebees("join", "--as", "w1", "--role", "worker", "--harness", "seat-a", "--model", "m-a", "--workspace", self.work)
        self.r.hset(store.k_member(self.room, "w1"), mapping={"auto_seat": "1", "state": "blocked"})
        from thebees import spawn as thebees_spawn
        with mock.patch.dict(os.environ, self.env):
            cfg = thebees_config.load(self.cfg_path)
            w = worker.Worker(
                type("Args", (), {
                    "agent": "w1", "harness": "seat-a", "model": "m-a", "effort": None,
                    "workspace": self.work, "url": URL, "room": self.room,
                })(),
                cfg,
            )
            mark = blocks.Mark.new(blocks.Fatal("billing", "Credit balance is too low"), default=300, cap=3600)
            key = blocks.Key("pool", "seat-a")
            blocks.record(key, mark)
            marks = [(key, mark)]
            with mock.patch("thebees.spawn.failover_pick_and_join", side_effect=thebees_spawn.LockBusy(f"room {self.room}")):
                self.assertFalse(w.attempt_failover(marks))
            # LockBusy must NOT count as an attempt: next check is still eligible.
            self.assertTrue(w.should_attempt_failover(marks))
            # Once a move actually happens (failover_at recorded), cooldown still caps at 1/hr.
            self.r.hset(store.k_member(self.room, "w1"), "failover_at", str(time.time()))
            self.assertFalse(w.should_attempt_failover(marks))


if __name__ == "__main__":
    unittest.main()
