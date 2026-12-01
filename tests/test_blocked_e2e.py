"""Exercise blocked seats and stalled rooms through the CLI and real Redis."""
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time
import unittest

from swarm import store
from tests.fake_blocked_seat import CREDITS, RESET, STALE
from tests.test_worker_e2e import SwarmE2E, URL, redis_up


class BlockedRoom(SwarmE2E):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.marks = Path(self.env["SWARM_STATE_DIR"]) / "blocked"
        self.env.pop("SWARM_BLOCK_PROBE_SECS", None)
        self.env.update(SWARM_COORDINATOR="coord", SWARM_WAIT_SECS="0.25")
        self.mode("clean")
        launcher = [sys.executable, str(Path(__file__).with_name("fake_blocked_seat.py")), self.tmp]
        for kind in ("codex", "omp"):
            shim = self.root / kind
            shim.write_text(
                f"#!{sys.executable}\nimport os, sys\n"
                f"os.execv(sys.executable, {[*launcher, kind]!r} + sys.argv[1:])\n"
            )
            shim.chmod(0o700)
        self.env["PATH"] = str(self.root) + os.pathsep + self.env["PATH"]
        self.env["SWARM_BIN"] = str(self.root / "swarm")
        self.cfg = {
            "seats": {
                "billing-a": {"kind": "codex", "pool": "cloud-credit", "launcher": [*launcher, "codex"]},
                "billing-b": {"kind": "codex", "pool": "cloud-credit", "launcher": [*launcher, "codex"]},
                "claude-code": {"kind": "claude", "pool": "claude-sigint", "launcher": [*launcher, "claude"]},
                "omp-code": {"kind": "omp", "pool": "claude-sigint", "launcher": [*launcher, "omp"]},
            },
            "models": [
                {"model": "expensive", "index": 56, "seats": ["billing-a", "billing-b"]},
                {"model": "cheap", "index": 55, "seats": ["billing-a", "billing-b"]},
            ],
            "roles": {"worker": {"min": 55, "max": 56}},
            "rates": {
                "expensive": {"input": 10, "cached": 5, "output": 20},
                "cheap": {"input": 1, "cached": 0.5, "output": 2},
            },
        }
        self.write_config()
        self.run_cli("join", "--as", "coord", "--role", "coordinator")

    def write_config(self):
        Path(self.env["SWARM_CONFIG"]).write_text(json.dumps(self.cfg))

    def mode(self, mode, agent=None):
        (self.root / (f"{agent}.mode" if agent else "mode")).write_text(mode)

    def cli(self, *args, room=True, url=URL):
        command = [sys.executable, "-m", "swarm", "--url", url]
        return command + (["--room", self.room] if room else []) + list(args)

    def run_cli(self, *args, room=True, check=True, stdin=None):
        result = subprocess.run(self.cli(*args, room=room), input=stdin, capture_output=True, text=True, env=self.env, timeout=10)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def launch(self, agent="w1", seat="billing-a", *, rejoin=True, url=URL, **overrides):
        if rejoin:
            self.run_cli("join", "--as", agent, "--role", "worker", "--harness", seat, "--model", "expensive")
        with (self.root / f"{agent}.stderr").open("ab") as stderr:
            proc = subprocess.Popen(
                self.cli("worker", agent, seat, "--model", "expensive", "--workspace", str(self.worktree), url=url),
                env=dict(self.env, **overrides), stdout=subprocess.DEVNULL, stderr=stderr,
            )
        self.procs.append(proc)
        return proc

    def send(self, body, agent="w1"):
        return json.loads(self.run_cli("--json", "send", "--from", "coord", "--to", agent, body).stdout)["id"]

    def own_posts(self, agent="w1", kind=None):
        return [p for p in self.posts() if p["from"] == agent and (kind is None or p["kind"] == kind)]

    def wait_for(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        self.fail(f"timed out; roster={self.member()!r}; recent posts={self.posts()[-6:]!r}")

    def start_failure(self, mode="clean", agent="w1", seat="billing-a", **env):
        self.mode(mode, agent)
        proc = self.launch(agent, seat, **env)
        self.send("finish the assigned work", agent)
        post = self.wait_for(lambda: self.own_posts(agent))[0]
        return proc, post

    def blocked(self, mode="clean", agent="w1", seat="billing-a", **env):
        proc, post = self.start_failure(mode, agent, seat, **env)
        self.assertEqual(post["kind"], "blocked", post["body"])
        self.assertEqual(post["to"], "coord")
        self.wait_for(lambda: self.member(agent).get("state") == "blocked")
        return proc, post["body"]

    def two_wait_slices(self):
        key = store.k_presence(self.room, "w1")
        stamp = self.r.get(key)
        self.wait_for(lambda: self.r.get(key) not in (None, stamp))
        stamp = self.r.get(key)
        self.wait_for(lambda: self.r.get(key) not in (None, stamp))

    def refresh_cycle(self, agent="w1"):
        key = store.k_presence(self.room, agent)
        self.r.delete(key)
        self.wait_for(lambda: self.r.exists(key))

    def resumed(self, agent="w1"):
        return self.wait_for(lambda: [
            p for p in self.own_posts(agent, "system") if "unblocked" in p["body"].lower()
        ])

    def cursor(self, agent="w1"):
        return self.r.get(store.k_cursor(self.room, agent))

    def mark_files(self):
        return [p for p in self.marks.iterdir() if p.suffix != ".lock"] if self.marks.exists() else []

    def assert_spawn_refused(self, agent, *args):
        result = self.run_cli("spawn", "--as", agent, "--workspace", str(self.worktree), *args, check=False)
        if result.returncode == 0:
            try:
                os.kill(json.loads(result.stdout)["pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.member(agent), {})
        return result.stderr


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class BillingWorkerE2E(BlockedRoom):
    def test_codex_billing_reports_jsonl_with_or_without_stale_stderr(self):
        for agent, seat, mode in (("w1", "billing-a", "noisy"), ("w2", "billing-b", "clean")):
            with self.subTest(mode=mode):
                if agent == "w2":
                    self.cfg["seats"][seat]["pool"] = "second-credit"
                    self.write_config()
                _, body = self.blocked(mode, agent, seat)
                self.assertIn(CREDITS, body)
                self.assertIn(self.cfg["seats"][seat]["pool"], body)
                self.assertNotIn(STALE, body)
                self.assertIn(CREDITS, self.member(agent)["doing"])
        for path in self.mark_files():
            mark = json.loads(path.read_text())
            self.assertAlmostEqual(mark["next_probe_at"] - mark["created_at"], 900, places=2)

    def test_credits_quoted_by_agent_or_tool_stays_transient(self):
        _, post = self.start_failure("quoted")
        self.refresh_cycle()
        self.assertEqual(post["kind"], "system")
        self.assertEqual(self.member()["state"], "waiting")
        self.assertEqual(self.mark_files(), [])

    def test_runtime_replaced_timeout_missing_launcher_and_kill_are_transient(self):
        for index, (mode, expected) in enumerate((
            ("runtime", "1"), ("timeout", "124"), ("missing", "127"), ("kill", "-9"),
        )):
            with self.subTest(mode=mode):
                agent = f"w{index}"
                seat = "billing-a"
                if mode == "missing":
                    seat = "missing"
                    self.cfg["seats"][seat] = {"kind": "claude", "launcher": [str(self.root / "absent")]}
                    self.write_config()
                _, post = self.start_failure(mode, agent, seat, SWARM_SEAT_TIMEOUT="0.3")
                self.refresh_cycle(agent)
                self.assertEqual(post["kind"], "system")
                self.assertIn(f"exited {expected}", post["body"])
                self.assertEqual(self.member(agent)["state"], "waiting")
        self.assertEqual(self.mark_files(), [])

    def test_claude_auth_plan_and_omp_401_are_reported_as_seat_blocks(self):
        for agent, seat, mode, code in (
            ("w1", "claude-code", "claude-auth", "auth"),
            ("w2", "claude-plan-code", "claude-plan", "plan"),
            ("w3", "omp-code", "omp-auth", "auth"),
        ):
            with self.subTest(mode=mode):
                if seat == "claude-plan-code":
                    self.cfg["seats"][seat] = self.cfg["seats"]["claude-code"]
                    self.write_config()
                _, body = self.blocked(mode, agent, seat)
                self.assertIn(seat, body)
                self.assertRegex(body.lower(), rf"\b{code}\b")

    def test_limit_with_reset_is_transient_and_structured_error_leads(self):
        _, post = self.start_failure("reset")
        self.refresh_cycle()
        self.assertEqual(post["kind"], "system")
        self.assertIn(RESET, post["body"])
        self.assertLess(post["body"].index(RESET), post["body"].index(STALE))
        self.assertEqual(self.member()["state"], "waiting")
        self.assertEqual(self.mark_files(), [])

    def test_messages_wait_without_running_a_seat_or_committing_the_cursor(self):
        self.blocked()
        cursor = self.cursor()
        self.send("queued while blocked")
        self.two_wait_slices()
        roster = json.loads(self.run_cli("--json", "roster").stdout)
        member = next(row for row in roster if row["agent"] == "w1")
        self.assertEqual(member["state"], "blocked")
        self.assertTrue(member["present"])
        self.assertEqual(self.cursor(), cursor)
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(len(self.own_posts(kind="blocked")), 1)

    def test_blocked_member_is_visible_in_doctor_rooms_picker_and_hive(self):
        from swarm import board, hive

        self.blocked()
        doctor = json.loads(self.run_cli("--json", "doctor").stdout)
        marks = doctor["seats"]["billing-a"]["blocked"]
        self.assertEqual(marks, [{"scope": "pool", "name": "cloud-credit", "reason": CREDITS}])
        rows = json.loads(self.run_cli("--json", "rooms", room=False).stdout)
        row = next(room for room in rows if room["room"] == self.room)
        self.assertEqual((row["working"], row["blocked"]), (0, 1))
        self.assertIn("⊘1", board.room_cells(row, time.time() * 1000)[-1].plain)

        state = board.BoardState(self.room)
        state.members = {member["agent"]: member for member in store.list_roster(self.r, self.room)}
        state.assign_colors()
        card = board.status_text(state, "w1", time.time())
        self.assertEqual(card.plain, "⊘ blocked")
        self.assertIn("#f0883e", str(card.style))
        scene = hive.build(state, 118, 18)
        badges = [segment for row in scene.frame(state, time.time()) for segment in row if segment.text == "⊘"]
        self.assertEqual(len(badges), 1)
        self.assertEqual(badges[0].style.color.triplet, (240, 136, 62))

    def test_done_stop_and_shutdown_retire_blocked_members(self):
        for index, command in enumerate((
            ("stop", "w1", "--from", "coord"),
            ("send", "--from", "coord", "--to", "w2", "__SHUTDOWN__"),
            ("done", "--from", "coord", "end room"),
        ), start=1):
            with self.subTest(command=command[0]):
                agent = f"w{index}"
                proc = self.launch(agent)
                self.send(f"waiting work for {agent}", agent)
                self.assertEqual(self.wait_for(lambda: self.own_posts(agent))[0]["kind"], "blocked")
                self.run_cli(*command)
                self.assertEqual(proc.wait(timeout=4), 0)
                self.assertEqual(self.member(agent)["state"], "retired")
                self.assertEqual(len(self.seat_calls()), 1)

    def test_second_seat_in_billing_pool_blocks_once_without_a_turn(self):
        self.blocked()
        self.launch("w2", "billing-b")
        self.send("ask sibling", "w2")
        self.wait_for(lambda: self.own_posts("w2", "blocked"))
        self.send("ask sibling again", "w2")
        self.refresh_cycle("w2")
        self.refresh_cycle("w2")
        self.assertEqual(self.member("w2")["state"], "blocked")
        self.assertEqual(len(self.own_posts("w2", "blocked")), 1)
        self.assertEqual([call["agent"] for call in self.seat_calls()], ["w1"])

    def test_killed_blocked_worker_preserves_cursor_and_replays_after_restart(self):
        proc, _ = self.blocked()
        cursor = self.cursor()
        pending = self.send("recover this work after restart")
        proc.kill()
        proc.wait(timeout=4)
        self.launch(rejoin=False)
        self.refresh_cycle()
        self.assertEqual(self.member()["state"], "blocked")
        self.assertEqual(self.cursor(), cursor)
        self.assertEqual(len(self.seat_calls()), 1)
        self.mode("success", "w1")
        self.run_cli("unblock", "billing-a")
        self.resumed()
        self.wait_for(lambda: self.cursor() == pending or self.own_posts(kind="auto"))
        self.assertIn("recover this work after restart", self.seat_calls()[-1]["prompt"])

    def test_corrupt_unreadable_and_future_marks_are_ignored_and_replaced(self):
        for variant in ("half-written", "unreadable", "future"):
            with self.subTest(variant=variant):
                self.blocked(agent=f"old-{variant}")
                path, = self.mark_files()
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.run_cli("stop", f"old-{variant}", "--from", "coord")
                self.assertEqual(self.procs[-1].wait(timeout=4), 0)
                if variant == "half-written":
                    path.write_text("{")
                elif variant == "unreadable":
                    path.chmod(0)
                else:
                    future = time.time() + 86400
                    os.utime(path, (future, future))
                agent = f"new-{variant}"
                before = len(self.seat_calls())
                self.blocked(agent=agent)
                self.assertEqual(len(self.seat_calls()), before + 1)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                warning = (self.root / f"{agent}.stderr").read_text()
                self.assertEqual(sum("mark" in line.lower() for line in warning.splitlines()), 1, warning)
                self.run_cli("stop", agent, "--from", "coord")
                self.assertEqual(self.procs[-1].wait(timeout=4), 0)
                self.run_cli("unblock", "billing-a")

    def test_unwritable_marks_leave_worker_blocked_and_report_unsaved_mark(self):
        self.marks.parent.mkdir()
        self.marks.write_text("a file occupies the marks directory")
        _, body = self.blocked()
        self.assertRegex(body.lower(), r"mark.*(?:not|couldn.t|failed)")
        self.send("new work while mark unavailable")
        self.two_wait_slices()
        self.assertEqual(self.member()["state"], "blocked")
        self.assertEqual(len(self.seat_calls()), 1)

    def test_billing_after_edit_adds_cut_off_note_to_the_replayed_prompt(self):
        self.blocked("edited")
        self.assertEqual((self.worktree / "partial-work.txt").read_text(), "already edited\n")
        self.mode("success", "w1")
        self.run_cli("unblock", "billing-a")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        prompt = self.seat_calls()[-1]["prompt"]
        self.assertIn("finish the assigned work", prompt)
        self.assertIn("cut off", prompt.lower())
        self.assertIn("check what you already did", prompt.lower())

    def test_omp_auth_block_does_not_block_claude_in_its_shared_pool(self):
        _, body = self.blocked("omp-auth", seat="omp-code")
        self.assertIn("omp-code", body)
        self.mode("success", "w2")
        self.launch("w2", "claude-code")
        self.send("claude still works", "w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        self.assertEqual([call["agent"] for call in self.seat_calls()], ["w1", "w2"])

    def test_manual_unblock_removes_pool_mark_and_resumes_pending_work(self):
        self.blocked()
        self.send("pending manual recovery")
        self.mode("success", "w1")
        result = self.run_cli("unblock", "billing-b")
        self.assertIn("cloud-credit", result.stdout)
        self.assertEqual(self.mark_files(), [])
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertIn("pending manual recovery", self.seat_calls()[-1]["prompt"])

    def test_picker_excludes_blocked_pool_even_when_picker_scores_it_high(self):
        self.blocked()
        self.cfg["picker"] = [sys.executable, "-c", "print('{\"billing-a\": 100, \"billing-b\": 99}')"]
        self.write_config()
        error = self.assert_spawn_refused("picked")
        self.assertIn("cloud-credit", error)
        self.assertIn("blocked", error.lower())

    def test_orphaned_overdue_mark_becomes_a_last_choice_probe(self):
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)
        path, = self.mark_files()
        mark = json.loads(path.read_text())
        now = time.time()
        mark.update(created_at=now - 2000, next_probe_at=now - 950, delay=900)
        path.write_text(json.dumps(mark))
        self.cfg["seats"]["healthy"] = {**self.cfg["seats"]["billing-a"], "pool": "healthy-pool"}
        self.cfg["models"][0]["seats"].append("healthy")
        self.cfg["picker"] = [sys.executable, "-c", "print('{\"billing-a\": 100, \"billing-b\": 99, \"healthy\": -100}')"]
        self.mode("success")
        self.write_config()

        healthy = self.spawn("preferred")
        self.assertEqual(healthy["harness"], "healthy")
        self.run_cli("stop", "preferred", "--from", "coord")

        self.cfg["models"][0]["seats"].remove("healthy")
        self.write_config()
        self.mode("clean")
        retried = self.spawn("retry")
        self.assertIn(retried["harness"], ("billing-a", "billing-b"))
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 1800)
        self.assertEqual(self.member("retry")["state"], "blocked")
        self.run_cli("stop", "retry", "--from", "coord")
        self.wait_for(lambda: self.member("retry")["state"] == "retired")

        mark.update(created_at=now - 4000, next_probe_at=now - 1900, delay=1800)
        path.write_text(json.dumps(mark))
        self.mode("success")
        self.spawn("recovered")
        self.wait_for(lambda: not path.exists())
        self.wait_for(lambda: self.own_posts("recovered", "auto"))
        self.run_cli("stop", "recovered", "--from", "coord")
        probes = [call for call in self.seat_calls() if call["cwd"] != str(self.worktree.resolve())]
        self.assertEqual([call["mode"] for call in probes], ["clean", "success"])
        self.assertTrue(all(not call["session"] for call in probes))

    def spawn(self, agent):
        result = self.run_cli(
            "spawn", "--as", agent, "--from", "coord", "--workspace", str(self.worktree),
            "--brief", "-", stdin="Work waits for the seat's probe.",
        )
        receipt = json.loads(result.stdout)
        self.addCleanup(self.stop_detached, receipt["pid"])
        return receipt

    def stop_detached(self, pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    def test_explicit_spawn_refuses_blocked_seat_and_prints_unblock_command(self):
        self.blocked()
        error = self.assert_spawn_refused("pinned", "--harness", "billing-a")
        self.assertIn(CREDITS, error)
        self.assertIn("swarm unblock billing-a", error)

    def test_one_successful_probe_unblocks_pool_and_uses_empty_workspace(self):
        self.env["SWARM_BLOCK_PROBE_SECS"] = "3"
        self.blocked()
        self.launch("w2", "billing-b")
        self.send("w2's pending work", "w2")
        self.wait_for(lambda: self.own_posts("w2", "blocked"))
        (self.worktree / "user-work.txt").write_text("preserve this file")
        self.mode("success")
        self.mode("success", "w1")
        self.resumed("w1")
        self.resumed("w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        probes = [call for call in self.seat_calls() if call["cwd"] != str(self.worktree.resolve())]
        self.assertEqual(len(probes), 1, probes)
        probe = probes[0]
        self.assertEqual(probe["files"], [])
        self.assertEqual(probe["session"], "")
        self.assertNotIn("resume", probe["argv"])
        self.assertIn("cheap", probe["argv"])
        self.assertEqual(self.mark_files(), [])
        self.assertEqual((self.worktree / "user-work.txt").read_text(), "preserve this file")

    def test_transient_probe_failure_keeps_mark_and_does_not_replay_work(self):
        self.env["SWARM_BLOCK_PROBE_SECS"] = "2"
        self.blocked()
        self.mode("runtime")
        self.mode("runtime", "w1")
        self.send("leave this queued")
        self.wait_for(lambda: len(self.seat_calls()) >= 2)
        self.refresh_cycle()
        self.assertEqual(self.member()["state"], "blocked")
        self.assertEqual(len(self.mark_files()), 1)
        self.assertEqual(self.own_posts(kind="system"), [])
        self.assertEqual(sum("leave this queued" in call["prompt"] for call in self.seat_calls()), 0)

    def test_probe_backoff_doubles_and_blocked_post_names_the_next_probe_time(self):
        self.env["SWARM_BLOCK_PROBE_SECS"] = "1"
        _, body = self.blocked()
        self.assertRegex(body.lower(), r"(?:next )?probe.*(?:\d|utc)")
        self.mode("runtime")
        self.mode("runtime", "w1")
        self.wait_for(lambda: len(self.seat_calls()) >= 4, timeout=11)
        initial, first, second, third = [call["at"] for call in self.seat_calls()[:4]]
        self.assertGreaterEqual(first - initial, 0.9)
        self.assertGreaterEqual(second - first, 1.8)
        self.assertGreaterEqual(third - second, 3.8)
        path, = self.mark_files()
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 8)
        capped = json.loads(path.read_text())
        capped.update(delay=5000, next_probe_at=time.time() + 0.5)
        staged = path.with_suffix(".fixture")
        staged.write_text(json.dumps(capped))
        staged.chmod(0o600)
        staged.replace(path)
        self.wait_for(lambda: len(self.seat_calls()) >= 5)
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 7200)

    @unittest.skipUnless(shutil.which("redis-server"), "redis-server required for outage fixture")
    def test_redis_outage_leaves_blocked_worker_alive_without_running_seat(self):
        from redis import Redis

        socket_path = self.root / "outage.sock"
        url = f"unix://{socket_path}?db=15"
        server = subprocess.Popen(
            ["redis-server", "--port", "0", "--unixsocket", str(socket_path), "--save", "", "--appendonly", "no"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.procs.append(server)
        self.wait_for(socket_path.exists)
        with Redis.from_url(url, decode_responses=True, socket_timeout=2) as private:
            stream = store.k_stream(self.room)
            store.join_member(private, self.room, "coord", role="coordinator")
            store.join_member(private, self.room, "w1", role="worker", harness="billing-a")
            worker = self.launch(rejoin=False, url=url)
            private.xadd(stream, store.make_fields("coord", "w1", "hit billing"))
            self.wait_for(lambda: private.xlen(stream) >= 2)
            self.assertEqual(private.hget(store.k_member(self.room, "w1"), "state"), "blocked")
            server.terminate()
            server.wait(timeout=4)
            self.assertEqual(len(self.seat_calls()), 1)
            with self.assertRaises(subprocess.TimeoutExpired):
                worker.wait(timeout=1.25)
