"""Exercise blocked seats and stalled rooms through the CLI and real Redis."""
import json
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from thebees import blocks, store
from tests.fake_blocked_seat import CREDITS, RESET, STALE
from tests.inproc_cli import run_cli_inproc
from tests.test_worker_e2e import ThebeesE2E, URL, redis_up


class BlockedRoom(ThebeesE2E):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp)
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.marks = Path(self.env["THEBEES_STATE_DIR"]) / "blocked"
        self.env.pop("THEBEES_BLOCK_PROBE_SECS", None)
        # Blocked turns must not sit through the default 3s quiet window.
        self.env.update(THEBEES_COORDINATOR="coord", THEBEES_WAIT_SECS="0.05", THEBEES_COALESCE_SECS="0")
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
        self.env["THEBEES_BIN"] = str(self.root / "thebees")
        self.cfg = {
            "coalesce_seconds": 0,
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
        Path(self.env["THEBEES_CONFIG"]).write_text(json.dumps(self.cfg))

    def mode(self, mode, agent=None):
        (self.root / (f"{agent}.mode" if agent else "mode")).write_text(mode)

    def cli(self, *args, room=True, url=URL):
        command = [sys.executable, "-m", "thebees", "--url", url]
        return command + (["--room", self.room] if room else []) + list(args)

    def run_cli(self, *args, room=True, check=True, stdin=None):
        argv = ["--url", URL] + (["--room", self.room] if room else []) + list(args)
        result = run_cli_inproc(argv, stdin=stdin, env=self.env, timeout=10)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def launch(self, agent="w1", seat="billing-a", *, rejoin=True, url=URL, model="expensive", clock_step=False, worker_patch=None, **overrides):
        if rejoin:
            self.run_cli("join", "--as", agent, "--role", "worker", "--harness", seat, "--model", model)
        command = self.cli("worker", agent, seat, "--model", model, "--workspace", str(self.worktree), url=url)
        if clock_step or worker_patch:
            entry = ["from thebees import cli, worker"]
            if clock_step:
                entry.extend((
                    "from pathlib import Path",
                    "wall_time = worker.time.time",
                    f"worker.time.time = lambda: wall_time() - (86400 if Path({str(self.root / 'clock-step')!r}).exists() else 0)",
                ))
            if worker_patch:
                entry.append(worker_patch)
            command[1:3] = ["-c", "; ".join([*entry, "raise SystemExit(cli.main())"])]
        with (self.root / f"{agent}.stderr").open("ab") as stderr:
            proc = subprocess.Popen(
                command,
                env=dict(self.env, FAKE_ACCOUNT_AGENT=agent, **overrides), stdout=subprocess.DEVNULL, stderr=stderr,
            )
        self.procs.append(proc)
        return proc

    def send(self, body, agent="w1"):
        return json.loads(self.run_cli("--json", "send", "--from", "coord", "--to", agent, body).stdout)["id"]

    def own_posts(self, agent="w1", kind=None):
        return [p for p in self.posts() if p["from"] == agent and (kind is None or p["kind"] == kind)]

    def wait_for(self, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.01)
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
        self.refresh_cycle()
        self.refresh_cycle()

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
        # Marks are written with an atomic tempfile + rename; only the finished .json file is a mark.
        return [p for p in self.marks.iterdir() if p.suffix == ".json"] if self.marks.exists() else []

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
    def add_local_codex(self):
        self.cfg["seats"]["on-box"] = {
            "kind": "codex", "local": True, "endpoint": "http://127.0.0.1:12345",
            "pool": "cloud-credit",
        }
        self.cfg["models"][0]["seats"].append("on-box")
        self.write_config()

    def test_local_codex_credit_errors_are_ordinary_crashes_without_account_checks(self):
        self.add_local_codex()
        _, post = self.start_failure(seat="on-box", THEBEES_BLOCK_PROBE_SECS="0.5")
        self.assertEqual(post["kind"], "system", post["body"])
        self.assertIn(CREDITS, post["body"])
        self.mode("success", "w1")
        self.send("unrelated work following a local crash")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(self.own_posts(kind="blocked"), [])
        self.assertEqual(self.mark_files(), [])
        self.assertEqual(self.account_checks(), [])
        self.assertEqual(len(self.seat_calls()), 2)

    def test_blocked_cloud_worker_retires_when_room_switches_to_local_only(self):
        self.add_local_codex()
        proc, _ = self.blocked(THEBEES_BLOCK_PROBE_SECS="30")
        self.run_cli("local", "only")
        self.assertEqual(proc.wait(timeout=5), 5)
        self.assertEqual(self.member()["state"], "retired")
        self.assertTrue(any("local-only" in p["body"] for p in self.own_posts(kind="system")))
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(self.account_checks(), [])
        self.assertEqual(len(self.mark_files()), 1)

    def test_local_respawn_uses_queued_work_despite_the_former_cloud_pool_mark(self):
        self.add_local_codex()
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)
        before, = self.mark_files()
        self.mode("success", "w1")
        self.run_cli("local", "only")
        self.assertEqual(self.spawn("w1")["harness"], "on-box")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(len(self.own_posts(kind="blocked")), 1)
        self.assertEqual(self.own_posts(kind="system"), [])
        self.assertIn("finish the assigned work", self.seat_calls()[-1]["prompt"])
        self.assertEqual(self.seat_calls()[-1]["session"], "")
        self.assertEqual(self.mark_files(), [before])
        report = json.loads(self.run_cli("--json", "doctor").stdout)
        self.assertEqual(report["seats"]["on-box"]["endpoint"], "http://127.0.0.1:12345")
        self.assertNotIn("blocked", report["seats"]["on-box"])
        self.assertIn("blocked", report["seats"]["billing-a"])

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
            self.assertAlmostEqual(mark["next_probe_at"] - mark["created_at"], 300, places=2)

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
                # Only the idle-timeout case needs a short fuse. The others must not be mistaken for a
                # silent seat when a loaded machine is slow to exec the launcher.
                seat_timeout = "0.3" if mode == "timeout" else "5"
                _, post = self.start_failure(mode, agent, seat, THEBEES_SEAT_TIMEOUT=seat_timeout)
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
        from thebees import board, hive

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
            ("shutdown post",),
            ("done", "--from", "coord", "end room"),
        ), start=1):
            with self.subTest(command=command[0]):
                agent = f"w{index}"
                proc = self.launch(agent)
                self.send(f"waiting work for {agent}", agent)
                self.assertEqual(self.wait_for(lambda: self.own_posts(agent))[0]["kind"], "blocked")
                if command[0] == "shutdown post":
                    stop_id = self.r.xadd(store.k_stream(self.room), store.make_fields("coord", agent, store.SHUTDOWN))
                else:
                    stop_id = json.loads(self.run_cli("--json", *command).stdout)["id"]
                self.assertEqual(proc.wait(timeout=4), 0)
                self.assertEqual(self.member(agent)["state"], "retired")
                self.assertEqual(len(self.seat_calls()), 1)
                self.assertIsNotNone(self.cursor(agent))
                self.assertGreaterEqual(store.id_key(self.cursor(agent)), store.id_key(stop_id))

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

    def test_idle_worker_waits_without_a_recovery_post_after_manual_unblock(self):
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)
        self.launch("w2", "billing-b")
        self.wait_for(lambda: self.member("w2").get("state") == "blocked")
        self.run_cli("unblock", "billing-b")
        self.wait_for(lambda: self.member("w2").get("state") == "waiting")
        self.assertEqual(self.own_posts("w2", "system"), [])
        self.mode("success", "w2")
        self.send("first wake since unblock", "w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        self.resumed("w2")

    def test_same_failure_after_unblock_has_a_new_unread_episode(self):
        self.blocked()
        first = self.member()["failure_id"]
        self.run_cli("poll", "--as", "coord")
        self.run_cli("unblock", "billing-a")
        self.wait_for(lambda: len(self.own_posts(kind="blocked")) == 2)
        self.assertGreater(store.id_key(self.member()["failure_id"]), store.id_key(first))
        self.refresh_cycle()
        self.assertEqual(store.stalled_room(self.r, self.room, minutes=0)[0], self.member()["failure_id"])

    def test_idle_unblock_clears_age_before_a_new_failure(self):
        self.cfg["stall_minutes"] = 60
        self.write_config()
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)
        self.launch("w2", "billing-b")
        self.wait_for(lambda: self.member("w2").get("state") == "blocked")
        first = self.member("w2")["failure_id"]
        member = store.k_member(self.room, "w2")
        self.r.hset(member, "failure_at", int(time.time() * 1000) - 16 * 60_000)
        self.run_cli("unblock", "billing-b")
        self.wait_for(lambda: self.member("w2").get("state") == "waiting")
        self.assertFalse(any(field in self.member("w2") for field in store.FAILURE_FIELDS))
        self.send("new work after idle unblock", "w2")
        self.wait_for(lambda: len(self.own_posts("w2", "blocked")) == 2)
        self.assertGreater(store.id_key(self.member("w2")["failure_id"]), store.id_key(first))
        self.assertIsNone(store.stalled_room(self.r, self.room))

    def test_same_seat_respawn_clears_a_crash_before_the_worker_has_work(self):
        self.cfg["stall_minutes"] = 60
        self.write_config()
        proc, _ = self.start_failure(mode="runtime")
        self.wait_for(lambda: self.cursor())
        proc.kill()
        proc.wait(timeout=4)
        self.r.hset(store.k_member(self.room, "w1"), "failure_at", int(time.time() * 1000) - 16 * 60_000)
        result = self.run_cli("spawn", "--as", "w1", "--from", "coord", "--harness", "billing-a")
        self.addCleanup(self.stop_detached, json.loads(result.stdout)["pid"])
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.assertFalse(any(field in self.member() for field in store.FAILURE_FIELDS))
        self.assertIsNone(store.stalled_room(self.r, self.room))
        self.assertEqual(len(self.seat_calls()), 1)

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

    def test_orphaned_overdue_mark_is_last_choice_for_an_ordinary_turn(self):
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)
        path, = self.mark_files()
        mark = json.loads(path.read_text())
        now = time.time()
        mark.update(created_at=now - 2000, next_probe_at=now - 350, delay=300)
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
        self.wait_for(lambda: bool(self.own_posts("retry", "blocked")))
        self.assertEqual(self.member("retry")["state"], "blocked")
        self.run_cli("stop", "retry", "--from", "coord")
        self.wait_for(lambda: self.member("retry")["state"] == "retired")

        mark.update(created_at=now - 4000, next_probe_at=now - 650, delay=600)
        path.write_text(json.dumps(mark))
        self.mode("success")
        self.spawn("recovered")
        self.wait_for(lambda: not path.exists())
        self.wait_for(lambda: self.own_posts("recovered", "auto"))
        self.run_cli("stop", "recovered", "--from", "coord")
        turns = [call for call in self.seat_calls() if call["agent"] in ("retry", "recovered")]
        self.assertEqual([call["mode"] for call in turns], ["clean", "success"])
        self.assertTrue(all(call["cwd"] == str(self.worktree.resolve()) for call in turns))
        self.assertTrue(all("Work waits for the seat" in call["prompt"] for call in turns))

    def spawn(self, agent):
        result = self.run_cli(
            "spawn", "--as", agent, "--from", "coord", "--workspace", str(self.worktree),
            "--brief", "-", stdin="Work waits for the seat.",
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
        self.assertIn("thebees unblock billing-a", error)

    def account_mode(self, mode, agent="w1"):
        (self.root / f"{agent}.account").write_text(mode)

    def account_checks(self):
        path = self.root / "account.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_nested_app_server_event_does_not_abort_the_probe(self):
        self.account_mode("deep")
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25")
        path, = self.mark_files()
        before = json.loads(path.read_text())
        self.wait_for(lambda: json.loads(path.read_text())["next_probe_at"] > before["next_probe_at"])
        self.assertEqual(json.loads(path.read_text())["delay"], before["delay"])
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(len(self.account_checks()), 1)
        self.assertNotIn("RecursionError", (self.root / "w1.stderr").read_text())

    def test_unexpected_account_check_failure_uses_the_queued_turn(self):
        patch = "worker.read_codex_usage = lambda *args: (_ for _ in ()).throw(RuntimeError('account check exploded'))"
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25", worker_patch=patch)
        self.mode("success", "w1")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(self.mark_files(), [])
        self.assertEqual(len(self.seat_calls()), 2)
        self.assertIn("finish the assigned work", self.seat_calls()[-1]["prompt"])

    def test_codex_billing_probe_clears_only_when_ordinary_usage_is_allowed(self):
        seat = self.cfg["seats"]["billing-a"]
        seat["launcher"] = ["env", "THEBEES_FAKE_PROFILE=account-a", *seat["launcher"]]
        self.write_config()
        self.account_mode("depleted")
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25")
        path, = self.mark_files()
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 0.5)
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(self.member()["state"], "blocked")

        self.account_mode("disallowed")
        before = json.loads(path.read_text())
        self.wait_for(lambda: json.loads(path.read_text())["next_probe_at"] > before["next_probe_at"])
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(json.loads(path.read_text())["delay"], 0.5)

        self.account_mode("ready")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertFalse(path.exists())
        self.assertEqual(len(self.seat_calls()), 2)
        checks = self.account_checks()
        self.assertEqual([check["mode"] for check in checks], ["depleted", "disallowed", "ready"])
        self.assertTrue(all(check["profile"] == "account-a" for check in checks))

    def test_ambiguous_codex_account_status_uses_the_queued_turn(self):
        self.account_mode("malformed")
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(len(self.account_checks()), 1)
        self.assertEqual(len(self.seat_calls()), 2)
        turn = self.seat_calls()[-1]
        self.assertNotIn("--ephemeral", turn["argv"])
        self.assertNotIn("resume", turn["argv"])
        self.assertEqual(turn["cwd"], str(self.worktree.resolve()))
        self.assertIn("finish the assigned work", turn["prompt"])

    def test_claude_api_key_auth_recovers_using_only_the_queued_turn(self):
        seat = self.cfg["seats"]["claude-code"]
        seat["launcher"] = ["env", "ANTHROPIC_API_KEY=fake", *seat["launcher"]]
        self.write_config()
        self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="0.25")
        self.mode("success", "w1")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(self.account_checks(), [])
        self.assertEqual(len(self.seat_calls()), 2)
        turn = self.seat_calls()[-1]
        self.assertNotIn("/usage", turn["argv"])
        self.assertNotIn("--resume", turn["argv"])
        self.assertEqual(turn["cwd"], str(self.worktree.resolve()))
        self.assertIn("finish the assigned work", turn["prompt"])

    def test_only_one_worker_retries_pending_work_until_the_pool_recovers(self):
        # The test controls exactly when the one shared-pool retry is due.
        self.env["THEBEES_BLOCK_PROBE_SECS"] = "30"
        self.blocked()
        self.launch("w2", "billing-b")
        self.send("w2's pending work", "w2")
        self.wait_for(lambda: self.own_posts("w2", "blocked"))
        for agent in ("w1", "w2"):
            self.mode("gated-success", agent)
        # Due for retry without expiring out of blocks.active() (which drops next_probe_at + delay).
        path, = self.mark_files()
        before = len(self.seat_calls())
        mark = json.loads(path.read_text())
        now = time.time()
        mark.update(created_at=now - 2, next_probe_at=now - 1, delay=60)
        path.write_text(json.dumps(mark))
        self.wait_for(lambda: len(self.seat_calls()) > before)
        self.two_wait_slices()
        # Exactly one of the two workers retries: the shared pool mark is probe-retried by one worker per
        # cycle, and the gated seat holds it until released.
        self.assertEqual(len(self.seat_calls()), before + 1)
        for agent in ("w1", "w2"):
            (self.root / f"release-{agent}").touch()
        for agent in ("w1", "w2"):
            self.wait_for(lambda agent=agent: self.own_posts(agent, "auto"), timeout=15)
        self.assertEqual(self.mark_files(), [])
        self.assertLessEqual(len(self.seat_calls()), 4)
        self.assertTrue(all(call["cwd"] == str(self.worktree.resolve()) for call in self.seat_calls()))

    def test_nonfatal_retry_clears_mark_and_commits_queued_posts(self):
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25")
        self.mode("runtime", "w1")
        queued = self.send("process this once")
        self.wait_for(lambda: self.cursor() == queued or (
            self.cursor() and store.id_key(self.cursor()) > store.id_key(queued)
        ))
        self.assertEqual(self.mark_files(), [])
        self.assertTrue(any("exited 1" in post["body"] for post in self.own_posts(kind="system")))
        self.assertIn("process this once", self.seat_calls()[-1]["prompt"])

    def test_fatal_retries_double_delay_up_to_the_cap(self):
        self.env["THEBEES_BLOCK_PROBE_SECS"] = "0.5"
        proc, body = self.blocked()
        failure_id = self.member()["failure_id"]
        self.assertRegex(body.lower(), r"(?:next )?retry.*(?:\d|utc)")
        self.mode("clean")
        self.mode("clean", "w1")
        self.wait_for(lambda: len(self.seat_calls()) >= 4, timeout=11)
        initial, first, second, third = [call["at"] for call in self.seat_calls()[:4]]
        self.assertGreaterEqual(first - initial, 0.4)
        self.assertGreaterEqual(second - first, 0.85)
        self.assertGreaterEqual(third - second, 1.8)
        path, = self.mark_files()
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 4)
        capped = json.loads(path.read_text())
        now = time.time()
        capped.update(delay=500, created_at=now - 1, next_probe_at=now - 0.1)
        staged = path.with_suffix(".fixture")
        staged.write_text(json.dumps(capped))
        staged.chmod(0o600)
        staged.replace(path)
        self.two_wait_slices()
        self.assertEqual(len(self.seat_calls()), 4)
        proc.kill()
        proc.wait(timeout=4)
        self.launch(rejoin=False)
        self.wait_for(lambda: len(self.seat_calls()) >= 5)
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 900)
        self.assertEqual(self.member()["failure_id"], failure_id)
        self.assertEqual(len(self.own_posts(kind="blocked")), 1)

    def test_unsaved_mark_retries_queued_work(self):
        self.marks.parent.mkdir()
        self.marks.write_text("block mark directory is unwritable")
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        initial, replay = self.seat_calls()
        self.assertIn("finish the assigned work", initial["prompt"])
        self.assertIn("finish the assigned work", replay["prompt"])
        self.assertIn("cut off", replay["prompt"].lower())

    def test_success_which_started_before_a_new_mark_cannot_clear_it(self):
        self.mode("gated-success", "w2")
        self.launch("w2", "billing-b")
        self.send("start before billing failure", "w2")
        self.wait_for(self.seat_calls)
        self.blocked()
        (self.root / "release-w2").touch()
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        self.assertEqual(len(self.mark_files()), 1)
        self.assertEqual(self.member()["state"], "blocked")

    def test_3_explicit_pool_shares_billing_across_custom_launchers(self):
        self.cfg["seats"]["claude-code"]["launcher"] = [
            "env", "CLAUDE_CONFIG_DIR=alternate", *self.cfg["seats"]["claude-code"]["launcher"],
        ]
        self.write_config()
        self.blocked("claude-billing", seat="claude-code")
        self.refuse_omp_on_shared_pool()

    def test_4_explicit_pool_shares_billing_across_provider_aliases(self):
        self.cfg["models"].append({"model": "anthropic/sonnet", "index": 55, "seats": ["omp-code"]})
        self.write_config()
        self.blocked("claude-billing", seat="claude-code")
        self.refuse_omp_on_shared_pool()

    def refuse_omp_on_shared_pool(self):
        error = self.assert_spawn_refused("shared-account", "--harness", "omp-code", "--model", "anthropic/sonnet")
        self.assertIn(CREDITS, error)
        self.launch("w2", "omp-code")
        self.send("same account, different harness", "w2")
        self.wait_for(lambda: self.own_posts("w2", "blocked"))
        self.assertEqual(len(self.seat_calls()), 1)

    def test_unsaved_mark_uses_monotonic_retry_time(self):
        self.marks.parent.mkdir()
        self.marks.write_text("block mark directory is unwritable")
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25", clock_step=True)
        (self.root / "clock-step").touch()
        self.account_mode("ready")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))

    def test_plan_mark_only_retries_the_blocked_model(self):
        self.cfg["models"] = [
            {"model": model, "index": score, "seats": ["claude-code"]}
            for model, score in (("cheap", 55), ("expensive", 56))
        ]
        self.write_config()
        # Keep the probe far enough away that setting up the included model cannot race an automatic retry.
        self.blocked("claude-plan", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="60")
        self.mode("success", "w2")
        self.launch("w2", "claude-code", model="cheap")
        self.send("use an included model", "w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        error = self.assert_spawn_refused("excluded-model", "--harness", "claude-code", "--model", "expensive")
        self.assertIn("model expensive", error)
        self.mode("success", "included-model")
        self.assertEqual(self.spawn("included-model")["model"], "cheap")
        self.run_cli("stop", "included-model", "--from", "coord")
        # Make the plan mark due now, then let the blocked model retry on its own.
        path = next(p for p in self.mark_files() if p.name.startswith("plan-"))
        mark = json.loads(path.read_text())
        now = time.time()
        mark.update(created_at=now - 61, next_probe_at=now - 1)
        path.write_text(json.dumps(mark))
        self.mode("success", "w1")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        turns = [call for call in self.seat_calls() if call["agent"] == "w1"]
        self.assertEqual(len(turns), 2)
        self.assertIn("expensive", turns[-1]["argv"])
        self.assertIn("finish the assigned work", turns[-1]["prompt"])

    def test_retry_that_finds_a_different_fatal_error_waits_for_its_due_time(self):
        self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="0.8")
        first = self.member()["failure_id"]
        self.run_cli("poll", "--as", "coord")
        self.mode("claude-billing", "w1")
        self.wait_for(lambda: len(self.own_posts(kind="blocked")) == 2, timeout=7)
        self.two_wait_slices()
        self.assertEqual(len(self.seat_calls()), 2)
        self.assertEqual(self.member()["state"], "blocked")
        second = self.member()["failure_id"]
        self.assertGreater(store.id_key(second), store.id_key(first))
        self.assertEqual(store.stalled_room(self.r, self.room, minutes=0)[0], second)

    def test_first_fatal_creates_no_session_and_nonfatal_retry_commits(self):
        self.blocked("claude-auth", seat="claude-code")
        self.assertFalse((Path(self.env["THEBEES_STATE_DIR"]) / self.room / "w1.claude-code.session").exists())
        self.assertEqual(int(self.member().get("turns", "0")), 0)
        first = self.r.xrange(store.k_stream(self.room))[0][0]
        self.assertTrue(self.cursor() is None or store.id_key(self.cursor()) < store.id_key(first))
        self.mode("runtime", "w1")
        self.run_cli("unblock", "claude-code")
        self.resumed()
        self.wait_for(lambda: any("exited 1" in p["body"] for p in self.own_posts(kind="system")))
        self.wait_for(lambda: self.cursor() and store.id_key(self.cursor()) >= store.id_key(first))
        self.assertEqual(len(self.seat_calls()), 2)
        self.assertNotIn("Your earlier session is not available.", self.seat_calls()[-1]["prompt"])
        self.mode("success", "w1")
        self.send("retry with new evidence")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertNotIn("finish the assigned work", self.seat_calls()[-1]["prompt"])
        self.assertIn("retry with new evidence", self.seat_calls()[-1]["prompt"])

    def test_redis_error_before_unblocked_wake_follows_normal_crash_delivery(self):
        patch = """import redis
original = worker.Worker.set_state
starts = 0
def guarded(self, state, doing=None):
    global starts
    if state == 'working':
        starts += 1
        if starts == 2:
            raise redis.ConnectionError('injected disconnect at wake')
    return original(self, state, doing)
worker.Worker.set_state = guarded
"""
        self.blocked(worker_patch=f"exec({patch!r})")
        first = self.r.xrange(store.k_stream(self.room))[0][0]
        self.mode("success", "w1")
        self.run_cli("unblock", "billing-a")
        self.wait_for(lambda: any("injected disconnect" in post["body"] for post in self.own_posts(kind="system")))
        self.wait_for(lambda: store.id_key(self.cursor()) >= store.id_key(first))
        self.assertEqual(len(self.seat_calls()), 1)
        self.send("next ordinary wake")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertNotIn("finish the assigned work", self.seat_calls()[-1]["prompt"])

    def test_an_unsaved_block_stays_stalled_until_a_nonfatal_turn(self):
        self.marks.parent.mkdir()
        self.marks.write_text("block mark directory is unwritable")
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25")
        self.wait_for(lambda: len(self.seat_calls()) == 2)
        self.refresh_cycle()
        self.assertFalse(any(post["topic"] == store.SEAT_RECOVERY_TOPIC for post in self.own_posts()))
        self.assertEqual(len(self.own_posts(kind="blocked")), 1)
        self.assertEqual(self.member()["state"], "blocked")
        self.mode("success", "w1")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(len(self.resumed()), 1)

    def test_cannot_unlink_an_overdue_mark_does_not_delay_the_next_turn(self):
        self.blocked()
        path, = self.mark_files()
        now = time.time()
        mark = json.loads(path.read_text())
        mark.update(created_at=now - 1200, next_probe_at=now - 500, delay=300)
        self.mode("success", "w1")
        self.marks.chmod(0o500)
        try:
            path.write_text(json.dumps(mark))
            self.wait_for(lambda: self.own_posts(kind="auto"))
            self.send("follow-up after successful recovery")
            self.wait_for(lambda: len(self.own_posts(kind="auto")) == 2)
            self.assertTrue(path.exists())
        finally:
            self.marks.chmod(0o700)

    def test_cannot_unlink_an_active_mark_does_not_reblock_a_recovered_worker(self):
        self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="2.5")
        path, = self.mark_files()
        path.with_suffix(".retry.lock").touch()
        self.marks.chmod(0o500)
        try:
            self.mode("success", "w1")
            self.wait_for(lambda: self.own_posts(kind="auto"), timeout=6)
            self.send("follow-up while the mark is still active")
            self.wait_for(lambda: len(self.own_posts(kind="auto")) == 2, timeout=2)
            self.assertTrue(path.exists())
            self.assertLess(time.time(), sum(json.loads(path.read_text())[key] for key in ("next_probe_at", "delay")))
        finally:
            self.marks.chmod(0o700)

    def test_overlapping_marks_wait_together_and_renew_the_fatal_scope(self):
        self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="10")
        auth_path, = self.mark_files()
        now = time.time()
        auth = json.loads(auth_path.read_text())
        auth.update(next_probe_at=now - 0.1, created_at=now - 2, delay=8)
        pool = dict(auth, code="billing", reason=CREDITS, next_probe_at=now + 0.5)
        pool_path = auth_path.parent / "pool-claude-sigint.json"
        pool_path.write_text(json.dumps(pool))
        auth_path.write_text(json.dumps(auth))
        self.refresh_cycle()
        self.assertEqual(len(self.seat_calls()), 1)
        self.wait_for(lambda: len(self.seat_calls()) >= 2)
        self.refresh_cycle()
        self.assertEqual(len(self.seat_calls()), 2)
        self.assertEqual(json.loads(auth_path.read_text())["delay"], 16)
        self.assertEqual(json.loads(pool_path.read_text())["delay"], 8)
        notices = self.own_posts(kind="blocked")
        self.assertEqual(len(notices), 2)
        self.assertIn("Not logged in", notices[-1]["body"])
        self.assertIn(CREDITS, notices[-1]["body"])

    def test_redis_error_in_seat_preparation_preserves_blocked_posts_until_launch(self):
        fault = self.root / "redis-in-seat"
        attempted = self.root / "redis-attempted"
        fault.touch()
        patch = f"""import redis
from pathlib import Path
original = worker.Worker.has_earlier_turns
calls = 0
def earlier(self):
    global calls
    calls += 1
    if calls > 1 and Path({str(fault)!r}).exists():
        Path({str(attempted)!r}).touch()
        raise redis.ConnectionError('injected Redis error in seat preparation')
    return original(self)
worker.Worker.has_earlier_turns = earlier
"""
        self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="0.5", worker_patch=f"exec({patch!r})")
        first = self.r.xrange(store.k_stream(self.room))[0][0]
        self.wait_for(attempted.exists)
        self.refresh_cycle()
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertTrue(self.cursor() is None or store.id_key(self.cursor()) < store.id_key(first))
        self.mode("success", "w1")
        fault.unlink()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertIn("finish the assigned work", self.seat_calls()[-1]["prompt"])

    def test_non_redis_error_before_blocked_retry_reports_once_and_commits(self):
        patch = """original = worker.Worker.set_state
starts = 0
def guarded(self, state, doing=None):
    global starts
    if state == 'working':
        starts += 1
        if starts > 1:
            raise ValueError('injected retry preflight error')
    return original(self, state, doing)
worker.Worker.set_state = guarded
"""
        self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="0.3", worker_patch=f"exec({patch!r})")
        first = self.r.xrange(store.k_stream(self.room))[0][0]
        def errors():
            return [p for p in self.own_posts(kind="system") if "injected retry preflight error" in p["body"]]

        self.wait_for(errors)
        self.wait_for(lambda: self.cursor() and store.id_key(self.cursor()) >= store.id_key(first))
        self.two_wait_slices()
        self.assertEqual(len(errors()), 1)
        self.assertEqual(len(self.seat_calls()), 1)

    def test_blocked_retry_preserves_queued_posts_on_preflight_redis_errors(self):
        fault = self.root / "redis-fault"
        attempted = self.root / "redis-attempted"
        fault.touch()
        patch = f"""import redis
from pathlib import Path
original = worker.Worker.set_state
starts = 0
def guarded(self, state, doing=None):
    global starts
    if state == 'working':
        starts += 1
        if starts > 1 and Path({str(fault)!r}).exists():
            Path({str(attempted)!r}).touch()
            raise redis.ConnectionError('injected disconnect before retry ran')
    return original(self, state, doing)
worker.Worker.set_state = guarded
"""
        proc, _ = self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="0.6", worker_patch=f"exec({patch!r})")
        first = self.r.xrange(store.k_stream(self.room))[0][0]
        self.wait_for(attempted.exists)
        self.two_wait_slices()
        self.assertIsNone(proc.poll())
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertTrue(self.cursor() is None or store.id_key(self.cursor()) < store.id_key(first))
        self.mode("success", "w1")
        fault.unlink()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertIn("finish the assigned work", self.seat_calls()[-1]["prompt"])

    def test_blocked_retry_survives_redis_errors_while_reporting_a_crash(self):
        attempted = self.root / "redis-attempted"
        patch = f"""import redis
from pathlib import Path
original_head = worker.Worker.stream_head
original_wake = worker.Worker.wake
retrying = False
def wake(self, msgs, retry=None, blocked_reason=None):
    global retrying
    retrying = retry is not None
    try:
        return original_wake(self, msgs, retry, blocked_reason)
    finally:
        retrying = False
def head(self):
    if retrying and not Path({str(attempted)!r}).exists():
        Path({str(attempted)!r}).touch()
        raise redis.TimeoutError('injected disconnect before retry ran')
    return original_head(self)
def report(self, exc, *, keep_block=False):
    raise redis.ConnectionError('redis remains down')
worker.Worker.wake = wake
worker.Worker.stream_head = head
worker.Worker.report_wake_error = report
"""
        proc, _ = self.blocked("claude-auth", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="0.6", worker_patch=f"exec({patch!r})")
        self.mode("success", "w1")
        self.wait_for(attempted.exists)
        self.wait_for(lambda: proc.poll() is not None or self.own_posts(kind="auto"))
        self.assertIsNone(proc.poll())
        self.assertEqual(len(self.seat_calls()), 2)
        self.assertIn("finish the assigned work", self.seat_calls()[-1]["prompt"])

    def test_due_billing_retry_uses_the_queued_models_normal_turn(self):
        self.cfg["models"] = [
            {"model": model, "index": score, "seats": ["claude-code"]}
            for model, score in (("cheap", 55), ("expensive", 56))
        ]
        self.write_config()
        self.blocked("claude-billing", seat="claude-code", THEBEES_BLOCK_PROBE_SECS="0.25")
        self.mode("success", "w1")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(len(self.seat_calls()), 2)
        attempt = self.seat_calls()[-1]
        self.assertIn("expensive", attempt["argv"])
        self.assertIn("finish the assigned work", attempt["prompt"])
        self.assertEqual(attempt["cwd"], str(self.worktree.resolve()))

    def test_unsearchable_mark_directory_does_not_crash_worker(self):
        self.blocked(THEBEES_BLOCK_PROBE_SECS="0.25")
        self.marks.chmod(0o500)
        try:
            self.mode("runtime", "w1")
            self.wait_for(lambda: len(self.seat_calls()) >= 2)
            self.marks.chmod(0)
            self.two_wait_slices()
            self.assertIsNone(self.procs[0].poll())
        finally:
            self.marks.chmod(0o700)

    def test_null_pool_defaults_to_seat_and_an_explicit_alias_shares_the_mark(self):
        self.cfg["seats"]["billing-a"]["pool"] = None
        self.cfg["seats"]["billing-b"]["pool"] = "billing-a"
        self.write_config()
        self.blocked()
        self.launch("w2", "billing-b")
        self.send("same underlying billing account", "w2")
        self.wait_for(lambda: self.own_posts("w2", "blocked"))
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertIn("pool billing-a", self.run_cli("unblock", "billing-b").stdout)

    def test_idle_aging_mark_never_launches_an_agy_probe(self):
        self.cfg["seats"]["agy-pool"] = {
            "kind": "agy", "pool": "cloud-credit", "writes": True,
            "command": [*self.cfg["seats"]["billing-a"]["launcher"][:-1], "agy"],
        }
        self.write_config()
        proc, _ = self.blocked(THEBEES_BLOCK_PROBE_SECS="1")
        proc.kill()
        proc.wait(timeout=4)
        self.mode("success", "w2")
        self.launch("w2", "agy-pool")
        self.wait_for(lambda: self.own_posts("w2", "blocked"))
        mark = json.loads(self.mark_files()[0].read_text())
        self.wait_for(lambda: time.time() > mark["next_probe_at"] + mark["delay"])
        self.wait_for(lambda: self.member("w2")["state"] == "waiting")
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(self.own_posts("w2", "system"), [])
        self.send("ordinary work after the mark ages out", "w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        self.resumed("w2")

    def test_failed_meter_is_chosen_before_any_overdue_mark(self):
        self.cfg["seats"]["billing-b"]["pool"] = "separate"
        self.cfg["models"] = [
            {"model": "expensive", "index": 56, "seats": ["billing-a"]},
            {"model": "cheap", "index": 55, "seats": ["billing-b"]},
        ]
        scores = {"billing-a": 100, "billing-b": "failed"}
        self.cfg["picker"] = [sys.executable, "-c", f"print({json.dumps(scores)!r})"]
        self.write_config()
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)
        path, = self.mark_files()
        now = time.time()
        mark = json.loads(path.read_text())
        mark.update(created_at=now - 1200, next_probe_at=now - 500, delay=300)
        path.write_text(json.dumps(mark))
        result = json.loads(self.run_cli("headroom", "--pick", "worker").stdout)
        self.assertEqual(result["harness"], "billing-b")

    def test_overdue_mark_preserves_named_limit_throttle(self):
        self.cfg["seats"]["billing-b"]["pool"] = "separate"
        self.cfg["models"] = [
            {"model": "expensive", "index": 56, "seats": ["billing-a"], "limit": "fable"},
            {"model": "cheap", "index": 55, "seats": ["billing-b"]},
        ]
        scores = {"billing-a": 100, "billing-a:fable": "throttled", "billing-b": 80}
        self.cfg["picker"] = [sys.executable, "-c", f"print({json.dumps(scores)!r})"]
        self.write_config()
        for agent, seat in (("w1", "billing-a"), ("w2", "billing-b")):
            proc, _ = self.blocked(agent=agent, seat=seat)
            proc.kill()
            proc.wait(timeout=4)
        now = time.time()
        for path in self.mark_files():
            mark = json.loads(path.read_text())
            mark.update(created_at=now - 1200, next_probe_at=now - 500, delay=300)
            path.write_text(json.dumps(mark))
        self.assertEqual(json.loads(self.run_cli("headroom", "--pick", "worker").stdout)["harness"], "billing-b")
        self.cfg["models"].pop()
        self.write_config()
        self.assertEqual(json.loads(self.run_cli("headroom", "--pick", "worker").stdout)["harness"], "billing-a")
        self.run_cli("unblock", "billing-a")
        refused = self.run_cli("headroom", "--pick", "worker", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("no unthrottled seat", refused.stderr)

    def test_codex_recovery_and_newer_live_read_supersede_depletion(self):
        self.cfg["headroom"] = {}
        self.cfg["seats"].pop("billing-b")
        for model in self.cfg["models"]:
            model["seats"] = ["billing-a"]
        self.write_config()
        home = self.root / "codex-home"
        self.env.update(CODEX_HOME=str(home), FAKE_ACCOUNT_AGENT="meter")
        self.account_mode("depleted", "meter")
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)

        def meter():
            return json.loads(self.run_cli("--json", "headroom").stdout)["seats"]["billing-a"]

        def refresh():
            return json.loads(self.run_cli("--json", "headroom", "refresh").stdout)["billing-a"]

        reading = refresh()
        self.assertEqual(reading["score"], "throttled")
        self.assertEqual(reading["source"], "live")
        self.assertIsNotNone(reading["age_s"])
        self.assertIn(f"blocked: {CREDITS}", reading["note"])
        self.run_cli("unblock", "billing-a")
        reading = meter()
        self.assertEqual(reading["source"], "live")
        self.assertIsNone(reading["score"])

        folder = home / "sessions" / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        now = time.time()
        reading = {
            "rate_limit_reached_type": "workspace_owner_credits_depleted",
            "primary": {"used_percent": 99, "window_minutes": 300, "resets_at": now + 3600},
        }
        (folder / "rollout.jsonl").write_text(json.dumps({
            "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "payload": {"rate_limits": reading},
        }) + "\n")
        reading = meter()
        self.assertEqual(reading["source"], "session")
        self.assertEqual(reading["score"], "throttled")
        self.account_mode("ready", "meter")
        reading = refresh()
        self.assertEqual(reading["source"], "live")
        self.assertIsNotNone(reading["age_s"])
        self.assertIsNone(reading["score"])

    def test_codex_meter_drops_only_depletion_older_than_verified_recovery(self):
        self.cfg["headroom"] = {"refresh_minutes": 0}
        self.cfg["seats"]["billing-b"].update(pool="separate", launcher=None)
        self.write_config()
        home = self.root / "codex-home"
        self.env["CODEX_HOME"] = str(home)
        folder = home / "sessions" / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        rollout = folder / "rollout.jsonl"

        def depleted(seconds):
            timestamp = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
            reading = {"rate_limit_reached_type": "workspace_owner_credits_depleted"}
            rollout.write_text(json.dumps({"timestamp": timestamp, "payload": {"rate_limits": reading}}) + "\n")

        def meter(seat):
            return json.loads(self.run_cli("--json", "headroom").stdout)["seats"][seat]

        for agent, seat, account in (("w1", "billing-a", "ready"), ("w2", "billing-b", "error")):
            with self.subTest(account=account):
                depleted(time.time() - 30)
                self.blocked(agent=agent, seat=seat, THEBEES_BLOCK_PROBE_SECS="0.25")
                reading = meter(seat)
                self.assertEqual(reading["score"], "throttled")
                self.assertIn(f"blocked: {CREDITS}", reading["note"])
                self.account_mode(account, agent)
                self.mode("success", agent)
                self.wait_for(lambda: self.own_posts(agent, "auto"))
                self.assertIsNone(meter(seat)["score"])
                depleted(time.time())
                self.assertEqual(meter(seat)["score"], "throttled")

    def test_manual_unblock_makes_codex_pickable_until_a_new_depletion(self):
        self.cfg["headroom"] = {"refresh_minutes": 0}
        self.cfg["models"] = [{"model": "expensive", "index": 56, "seats": ["billing-a"]}]
        self.write_config()
        home = self.root / "codex-home"
        self.env["CODEX_HOME"] = str(home)
        folder = home / "sessions" / "2026" / "12" / "01"
        folder.mkdir(parents=True)
        rollout = folder / "rollout.jsonl"

        def depleted(seconds):
            timestamp = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
            reading = {"rate_limit_reached_type": "workspace_owner_credits_depleted"}
            rollout.write_text(json.dumps({"timestamp": timestamp, "payload": {"rate_limits": reading}}) + "\n")

        depleted(time.time() - 30)
        proc, _ = self.blocked()
        proc.kill()
        proc.wait(timeout=4)
        self.run_cli("unblock", "billing-a")
        selected = json.loads(self.run_cli("headroom", "--pick", "worker").stdout)
        self.assertEqual(selected["harness"], "billing-a")
        self.assertEqual(len(self.seat_calls()), 1)
        depleted(time.time())
        refused = self.run_cli("headroom", "--pick", "worker", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("no unthrottled seat", refused.stderr)

    def test_overdue_picker_respects_throttle_until_only_one_seat_remains(self):
        self.cfg["seats"]["billing-b"]["pool"] = "separate"
        self.cfg["models"] = [
            {"model": "cheap", "index": 55, "seats": ["billing-a"]},
            {"model": "expensive", "index": 56, "seats": ["billing-b"]},
        ]
        scores = json.dumps({"billing-a": 10, "billing-b": "throttled"})
        self.cfg["picker"] = [sys.executable, "-c", f"print({scores!r})"]
        self.write_config()
        for agent, seat in (("w1", "billing-a"), ("w2", "billing-b")):
            proc, _ = self.blocked(agent=agent, seat=seat)
            proc.kill()
            proc.wait(timeout=4)
        now = time.time()
        for path in self.mark_files():
            mark = json.loads(path.read_text())
            mark.update(created_at=now - 1200, next_probe_at=now - 500, delay=300)
            path.write_text(json.dumps(mark))
        self.assertEqual(self.spawn("unthrottled")["harness"], "billing-a")
        self.run_cli("stop", "unthrottled", "--from", "coord")
        self.cfg["models"].pop(0)
        self.write_config()
        self.assertEqual(self.spawn("only-alternative")["harness"], "billing-b")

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
            path, = self.mark_files()
            path.unlink()
            self.assertEqual(len(self.seat_calls()), 1)
            with self.assertRaises(subprocess.TimeoutExpired):
                worker.wait(timeout=0.5)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class StalledRoomE2E(BlockedRoom):
    ALERT = (
        "import json, os, sys; "
        "open(sys.argv[1], 'a').write(json.dumps([sys.stdin.read(), os.environ['THEBEES_ALERT_TEXT']]) + '\\n')"
    )

    def setUp(self):
        super().setUp()
        self.alert_log = self.root / "alerts.jsonl"
        self.cfg["alert_command"] = [sys.executable, "-c", self.ALERT, str(self.alert_log)]
        self.write_config()

    def seed_episode(self, *, coord_read=False, other_state="blocked"):
        self.run_cli("join", "--as", "w1", "--role", "worker")
        self.run_cli("join", "--as", "w2", "--role", "worker")
        reason = "Workspace is out of credits"
        self.cfg["seats"]["billing-b"]["pool"] = "w2-credit"
        self.write_config()
        with mock.patch.dict(os.environ, THEBEES_STATE_DIR=self.env["THEBEES_STATE_DIR"]):
            blocks.record(blocks.Key("pool", "w2-credit"), blocks.Mark.new(blocks.Fatal("billing", reason)))
        stream = store.k_stream(self.room)
        seconds, micros = self.r.time()
        old = seconds * 1000 + micros // 1000 - 16 * 60_000
        first = self.r.xadd(stream, store.make_fields("w1", "coord", "seat crashed", kind="system"), id=f"{old}-0")
        latest = self.r.xadd(stream, store.make_fields("w2", "coord", reason, kind="blocked"), id=f"{old}-1")
        self.r.hset(store.k_member(self.room, "w1"), mapping={
            "state": "waiting", "doing": "crashed (exit 1)", "failure_kind": "crash",
            "failure_id": first, "failure_at": old, "failure_reason": "seat crashed",
        })
        self.r.hset(store.k_member(self.room, "w2"), mapping={
            "state": other_state, "doing": reason, "failure_kind": "blocked",
            "failure_id": latest, "failure_at": old, "failure_reason": reason,
        })
        if coord_read:
            self.run_cli("poll", "--as", "coord")
        else:
            self.r.delete(store.k_presence(self.room, "coord"))
        return latest

    def alerts(self):
        if not self.alert_log.exists():
            return []
        return [json.loads(line) for line in self.alert_log.read_text().splitlines()]

    def room_row(self):
        rows = json.loads(self.run_cli("--json", "rooms", room=False).stdout)
        return next(row for row in rows if row["room"] == self.room)

    def start_watchers(self, **launch_kw):
        self.launch(rejoin=False, **launch_kw)
        self.launch("w2", "billing-b", rejoin=False, **launch_kw)

    def test_old_episode_with_missing_coordinator_alerts_once_and_rooms_show_stalled(self):
        self.seed_episode()
        self.start_watchers()
        self.assertTrue(self.room_row().get("stalled", False))
        self.wait_for(self.alerts)
        self.two_wait_slices()
        (stdin, value), = self.alerts()
        self.assertEqual(stdin.strip(), value.strip())
        self.assertIn(self.room, stdin)
        row = self.room_row()
        self.assertTrue(row["stalled"])
        from thebees import board
        state = board.BoardState(self.room)
        state.ingest(board.fetch(self.r, self.room, "-", 0))
        self.assertIn("stalled", board.header_text(state).plain)
        self.assertIn("stalled", board.room_cells(row, time.time() * 1000)[0].plain)
        self.assertIn("stalled", self.run_cli("roster").stdout.lower())
        self.assertIn("w2", stdin)
        self.assertIn("out of credits", stdin)

    def test_coordinator_who_read_latest_failure_receives_no_alert(self):
        latest = self.seed_episode(coord_read=True)
        self.start_watchers()
        self.two_wait_slices()
        self.assertEqual(self.cursor("coord"), latest)
        self.assertEqual(self.alerts(), [])
        self.assertFalse(self.room_row().get("stalled", False))

    def test_operator_presence_and_polls_do_not_count_as_coordinator_activity(self):
        self.seed_episode()
        self.run_cli("join", "--as", "operator")
        self.run_cli("send", "--from", "operator", "--to", "coord", "checking the board")
        self.assertEqual(self.run_cli("poll", "--as", "operator", check=False).returncode, 10)
        self.start_watchers()
        self.assertTrue(self.room_row().get("stalled", False))
        self.wait_for(self.alerts)
        self.assertEqual(len(self.alerts()), 1)

    def test_present_coordinator_with_unread_failure_still_alerts(self):
        self.seed_episode()
        store.touch_presence(self.r, self.room, "coord")
        self.cfg["stall_minutes"] = 0.01
        self.write_config()
        self.start_watchers()
        self.assertTrue(self.room_row().get("stalled", False))
        self.wait_for(self.alerts)

    def test_old_failure_survives_5000_posts_and_polls_never_range_the_stream(self):
        from thebees import board

        newest = self.seed_episode()
        stream = store.k_stream(self.room)
        with self.r.pipeline(transaction=False) as pipe:
            for _ in range(5000):
                pipe.xadd(stream, store.make_fields("nobody", "coord", "other traffic"))
            last = pipe.execute()[-1]
        pipeline = type(self.r.pipeline())
        with (
            mock.patch.object(self.r, "xrange", side_effect=AssertionError("board polled with XRANGE")),
            mock.patch.object(self.r, "xrevrange", side_effect=AssertionError("polled with XREVRANGE")),
            mock.patch.object(pipeline, "xrange", side_effect=AssertionError("pipelined XRANGE")),
            mock.patch.object(pipeline, "xrevrange", side_effect=AssertionError("pipelined XREVRANGE")),
        ):
            self.assertEqual(store.stalled_room(self.r, self.room)[0], newest)
            self.assertTrue(board.fetch(self.r, self.room, last, 5002).stalled)
            rows, _ = board.PickerScreen(self.r).fetch_live_rooms()
            self.assertTrue(next(row for row in rows if row["room"] == self.room)["stalled"])
        self.start_watchers()
        self.wait_for(self.alerts)
        self.two_wait_slices()
        self.assertEqual(len(self.alerts()), 1)

    def test_display_surfaces_fall_back_to_default_for_broken_config(self):
        from thebees import board

        self.seed_episode()
        for config in ("seats: [", "stall_minutes: bad", "[invalid, root]"):
            with self.subTest(config=config):
                Path(self.env["THEBEES_CONFIG"]).write_text(config)
                self.assertIn("stalled", self.run_cli("roster").stdout.lower())
                self.assertTrue(self.room_row()["stalled"])
                with mock.patch.dict(os.environ, THEBEES_CONFIG=self.env["THEBEES_CONFIG"]):
                    self.assertEqual(board.BoardScreen(self.r, self.room).stall_minutes, store.DEFAULT_STALL_MINUTES)
                    self.assertEqual(board.PickerScreen(self.r).stall_minutes, store.DEFAULT_STALL_MINUTES)

    def test_idle_completed_neighbor_does_not_hide_a_stalled_room(self):
        self.seed_episode()
        store.join_member(self.r, self.room, "finished-peer", role="worker")
        self.r.xadd(store.k_stream(self.room), store.make_fields("finished-peer", "coord", "my work is done", kind="auto"))
        self.assertTrue(self.room_row().get("stalled", False))

    def test_no_live_failure_means_no_stall(self):
        self.seed_episode()
        self.r.delete(store.k_presence(self.room, "w1"), store.k_presence(self.room, "w2"))
        self.assertFalse(self.room_row().get("stalled", False))

    def test_recovery_posts_do_not_start_a_stall_episode(self):
        self.seed_episode()
        self.r.delete(store.k_presence(self.room, "w1"))
        self.run_cli("unblock", "billing-b")
        self.mode("success", "w2")
        self.launch("w2", "billing-b", rejoin=False)
        self.wait_for(lambda: self.member("w2")["state"] == "waiting")
        self.assertFalse(self.room_row()["stalled"])
        self.assertEqual(self.own_posts("w2", "system"), [])
        self.send("check the recovered seat", "w2")
        self.resumed("w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        self.assertFalse(self.room_row()["stalled"])
        self.assertEqual(self.alerts(), [])

    def test_failure_age_uses_redis_time_when_the_local_clock_is_wrong(self):
        self.seed_episode()
        with mock.patch.object(store.time, "time", return_value=0):
            self.assertIsNotNone(store.stalled_room(self.r, self.room))

    def test_expired_coordinator_presence_keeps_their_acknowledgement(self):
        latest = self.seed_episode(coord_read=True)
        self.r.delete(store.k_presence(self.room, "coord"))
        self.assertEqual(self.cursor("coord"), latest)
        self.assertFalse(self.room_row().get("stalled", False))

    def test_gone_nonfailure_worker_does_not_mask_live_blocked_worker(self):
        self.seed_episode()
        self.r.delete(store.k_presence(self.room, "w1"))
        self.r.xadd(store.k_stream(self.room), store.make_fields("w1", "coord", "completed", kind="auto"))
        self.assertTrue(self.room_row().get("stalled", False))

    def test_only_a_present_working_coordinator_suppresses_the_stall(self):
        self.seed_episode()
        self.r.hset(store.k_member(self.room, "coord"), "state", "working")
        store.touch_presence(self.r, self.room, "coord")
        self.assertIsNone(store.stalled_room(self.r, self.room))
        self.r.delete(store.k_presence(self.room, "coord"))
        self.assertIsNotNone(store.stalled_room(self.r, self.room))

    def test_working_member_prevents_a_stall_alert(self):
        self.seed_episode(other_state="working")
        self.launch(rejoin=False)
        self.two_wait_slices()
        self.assertEqual(self.member("w2")["state"], "working")
        self.assertEqual(self.alerts(), [])
        self.assertFalse(self.room_row().get("stalled", False))

    def test_missing_failed_or_hanging_alert_command_reports_once_and_returns(self):
        for index, (mode, argv) in enumerate((
            ("missing", [str(self.root / "missing-alert")]),
            ("nonzero", [sys.executable, "-c", "raise SystemExit(17)"]),
            ("timeout", [sys.executable, "-c", "import time; time.sleep(40)"]),
        )):
            with self.subTest(mode=mode):
                original_room = self.room
                self.room = f"{original_room}-{index}"
                procs_before = len(self.procs)
                try:
                    self.cfg["alert_command"] = argv
                    self.write_config()
                    self.run_cli("join", "--as", "coord", "--role", "coordinator")
                    self.seed_episode()
                    self.start_watchers(worker_patch="worker.STALL_ALERT_TIMEOUT = 0.5" if mode == "timeout" else None)
                    self.assertTrue(self.room_row().get("stalled", False))
                    failures = lambda: [
                        p for p in self.posts() if p["kind"] == "system" and "alert" in p["body"].lower()
                    ]
                    self.wait_for(failures, timeout=13 if mode == "timeout" else 5)
                    self.refresh_cycle()
                    self.refresh_cycle("w2")
                    self.assertEqual(len(failures()), 1)
                    self.assertIn(mode if mode != "nonzero" else "17", failures()[0]["body"].lower())
                    self.assertTrue(all(p.poll() is None for p in self.procs[procs_before:]))
                finally:
                    for proc in self.procs[procs_before:]:
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait(timeout=4)
                    self.room = original_room

    def test_archived_or_finished_rooms_do_not_alert(self):
        self.seed_episode()
        self.run_cli("done", "--from", "coord", "finished")
        worker = self.launch(rejoin=False)
        self.assertEqual(worker.wait(timeout=4), 0)
        self.assertEqual(self.alerts(), [])
        self.assertFalse(self.room_row().get("stalled", False))
        archive = json.loads(self.run_cli("--json", "archive", "--force").stdout)["archive_id"]
        self.addCleanup(store.delete_archive, self.r, archive)
        archived = json.loads(self.run_cli("--json", "rooms", "--archived", room=False).stdout)
        self.assertFalse(next(row for row in archived if row["archive_id"] == archive).get("stalled", False))
