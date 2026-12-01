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

    def launch(self, agent="w1", seat="billing-a", *, rejoin=True, url=URL, model="expensive", probe_timeout=None, clock_step=False, **overrides):
        if rejoin:
            self.run_cli("join", "--as", agent, "--role", "worker", "--harness", seat, "--model", model)
        command = self.cli("worker", agent, seat, "--model", model, "--workspace", str(self.worktree), url=url)
        if probe_timeout is not None or clock_step:
            entry = ["from swarm import cli, worker"]
            if probe_timeout is not None:
                entry.append(f"worker.PROBE_TIMEOUT = {probe_timeout}")
            if clock_step:
                entry.extend((
                    "from pathlib import Path",
                    "wall_time = worker.time.time",
                    f"worker.time.time = lambda: wall_time() - (86400 if Path({str(self.root / 'clock-step')!r}).exists() else 0)",
                ))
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
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 600)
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

    def account_mode(self, mode, agent="w1"):
        (self.root / f"{agent}.account").write_text(mode)

    def account_checks(self):
        path = self.root / "account.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_codex_billing_probe_clears_only_when_ordinary_usage_is_allowed(self):
        seat = self.cfg["seats"]["billing-a"]
        seat["launcher"] = ["env", "SWARM_FAKE_PROFILE=account-a", *seat["launcher"]]
        self.write_config()
        self.account_mode("depleted")
        self.blocked(SWARM_BLOCK_PROBE_SECS="1")
        path, = self.mark_files()
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 2)
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(self.member()["state"], "blocked")

        self.account_mode("disallowed")
        before = json.loads(path.read_text())
        self.wait_for(lambda: json.loads(path.read_text())["next_probe_at"] > before["next_probe_at"])
        self.assertEqual(len(self.seat_calls()), 1)
        self.assertEqual(json.loads(path.read_text())["delay"], 2)

        self.account_mode("ready")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertFalse(path.exists())
        self.assertEqual(len(self.seat_calls()), 2)
        checks = self.account_checks()
        self.assertEqual([check["mode"] for check in checks], ["depleted", "disallowed", "ready"])
        self.assertTrue(all(check["profile"] == "account-a" for check in checks))

    def test_codex_account_error_falls_back_to_a_saved_turn(self):
        self.account_mode("malformed")
        self.blocked(SWARM_BLOCK_PROBE_SECS="1")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(len(self.account_checks()), 1)
        probe = next(call for call in self.seat_calls() if call["cwd"] != str(self.worktree.resolve()))
        self.assertNotIn("--ephemeral", probe["argv"])
        self.assertNotIn("resume", probe["argv"])
        self.assertEqual(probe["files"], [])

    def test_claude_auth_probe_uses_usage_on_the_configured_launcher(self):
        seat = self.cfg["seats"]["claude-code"]
        seat["launcher"] = ["env", "SWARM_FAKE_PROFILE=claude-a", *seat["launcher"]]
        self.write_config()
        self.account_mode("denied")
        self.blocked("claude-auth", seat="claude-code", SWARM_BLOCK_PROBE_SECS="1")
        path, = self.mark_files()
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 2)
        self.assertEqual(len(self.seat_calls()), 1)

        self.account_mode("ready")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(len(self.seat_calls()), 2)
        checks = self.account_checks()
        self.assertEqual([check["mode"] for check in checks], ["denied", "ready"])
        self.assertTrue(all(check["profile"] == "claude-a" for check in checks))
        self.assertTrue(all(
            check["argv"] == ["-p", "/usage", "--setting-sources", "", "--strict-mcp-config"]
            for check in checks
        ))

    def test_claude_billing_still_probes_with_a_turn(self):
        self.blocked("claude-billing", seat="claude-code", SWARM_BLOCK_PROBE_SECS="1")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertEqual(self.account_checks(), [])
        self.assertEqual(len(self.seat_calls()), 3)
        probe = self.seat_calls()[1]
        args = probe["argv"]
        self.assertEqual(probe["swarm_env"], [])
        self.assertNotIn("--allowedTools", args)
        self.assertNotIn("--permission-mode", args)
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        self.assertEqual(args[args.index("--tools") + 1], "")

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
        self.mode("clean")
        self.mode("clean", "w1")
        self.wait_for(lambda: len(self.seat_calls()) >= 4, timeout=11)
        initial, first, second, third = [call["at"] for call in self.seat_calls()[:4]]
        self.assertGreaterEqual(first - initial, 0.9)
        self.assertGreaterEqual(second - first, 1.8)
        self.assertGreaterEqual(third - second, 3.8)
        path, = self.mark_files()
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 8)
        capped = json.loads(path.read_text())
        capped.update(delay=500, next_probe_at=time.time() + 0.5)
        staged = path.with_suffix(".fixture")
        staged.write_text(json.dumps(capped))
        staged.chmod(0o600)
        staged.replace(path)
        self.wait_for(lambda: len(self.seat_calls()) >= 5)
        self.wait_for(lambda: json.loads(path.read_text())["delay"] == 900)

    def test_probe_waits_two_minutes_by_default_and_timeout_preserves_delay(self):
        from swarm import worker

        self.assertEqual(worker.PROBE_TIMEOUT, 120)
        self.blocked(SWARM_BLOCK_PROBE_SECS="1", probe_timeout=0.4)
        self.mode("timeout", "w1")
        path, = self.mark_files()
        initial = json.loads(path.read_text())
        after = self.wait_for(lambda: (mark := json.loads(path.read_text())) != initial and mark)
        self.assertEqual(after["delay"], initial["delay"])
        self.assertGreater(after["next_probe_at"], initial["next_probe_at"])
        self.assertEqual(self.member()["state"], "blocked")

    def test_unsaved_mark_still_probes_and_replays_work(self):
        self.marks.parent.mkdir()
        self.marks.write_text("block mark directory is unwritable")
        self.blocked(SWARM_BLOCK_PROBE_SECS="1")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))
        initial, probe, replay = self.seat_calls()
        self.assertIn("finish the assigned work", initial["prompt"])
        self.assertEqual(probe["files"], [])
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

    def test_an_undeclared_pool_is_private_to_the_seat(self):
        self.cfg["seats"]["billing-a"].pop("pool")
        self.cfg["seats"]["billing-b"]["pool"] = "billing-a"
        self.write_config()
        _, note = self.blocked()
        self.assertIn("pool billing-a", note)
        self.mode("success", "w2")
        self.launch("w2", "billing-b")
        self.send("a declared label matches another seat name", "w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))

    def test_5_readable_mark_recovers_when_disk_cannot_remove_it(self):
        self.blocked(SWARM_BLOCK_PROBE_SECS="2")
        path, = self.mark_files()
        path.with_suffix(".probe.lock").touch()
        self.marks.chmod(0o500)
        try:
            self.account_mode("ready")
            self.mode("success", "w1")
            self.resumed()
            self.wait_for(lambda: self.own_posts(kind="auto"))
            self.assertTrue(path.exists())
            self.two_wait_slices()
            self.assertEqual(len(self.account_checks()), 1)
        finally:
            self.marks.chmod(0o700)

    def test_5_fresh_failure_reblocks_after_in_memory_recovery(self):
        self.blocked(SWARM_BLOCK_PROBE_SECS="2")
        path, = self.mark_files()
        path.with_suffix(".probe.lock").touch()
        self.marks.chmod(0o500)
        try:
            self.account_mode("ready")
            self.mode("success", "w1")
            self.resumed()
            self.wait_for(lambda: self.own_posts(kind="auto"))
            self.account_mode("depleted")
            self.mode("clean", "w1")
            self.send("a new billing failure after recovery")
            self.wait_for(lambda: len(self.own_posts(kind="blocked")) == 2)
            self.refresh_cycle()
            self.assertEqual(len(self.seat_calls()), 3)
            self.assertEqual(self.member()["state"], "blocked")
        finally:
            self.marks.chmod(0o700)

    def test_5_failed_lock_uses_memory_and_transient_probe_keeps_delay(self):
        self.blocked(SWARM_BLOCK_PROBE_SECS="2")
        self.marks.chmod(0o500)
        try:
            self.mode("runtime", "w1")
            self.wait_for(lambda: len(self.seat_calls()) >= 2)
            self.refresh_cycle()
            self.assertEqual(len(self.seat_calls()), 2)
            self.assertEqual(self.member()["state"], "blocked")
            self.account_mode("ready")
            self.mode("success", "w1")
            self.resumed()
            self.wait_for(lambda: self.own_posts(kind="auto"))
        finally:
            self.marks.chmod(0o700)

    def test_6_unsaved_mark_uses_monotonic_probe_time(self):
        self.marks.parent.mkdir()
        self.marks.write_text("block mark directory is unwritable")
        self.blocked(SWARM_BLOCK_PROBE_SECS="1", clock_step=True)
        (self.root / "clock-step").touch()
        self.account_mode("ready")
        self.mode("success", "w1")
        self.resumed()
        self.wait_for(lambda: self.own_posts(kind="auto"))

    def test_7_plan_mark_is_model_specific_and_probes_the_blocked_model(self):
        self.cfg["models"] = [
            {"model": model, "index": score, "seats": ["claude-code"]}
            for model, score in (("cheap", 55), ("expensive", 56))
        ]
        self.write_config()
        self.blocked("claude-plan", seat="claude-code", SWARM_BLOCK_PROBE_SECS="2")
        self.mode("success", "w2")
        self.launch("w2", "claude-code", model="cheap")
        self.send("use an included model", "w2")
        self.wait_for(lambda: self.own_posts("w2", "auto"))
        error = self.assert_spawn_refused("excluded-model", "--harness", "claude-code", "--model", "expensive")
        self.assertIn("model expensive", error)
        self.mode("success", "included-model")
        self.assertEqual(self.spawn("included-model")["model"], "cheap")
        self.run_cli("stop", "included-model", "--from", "coord")
        probe = self.wait_for(lambda: next((
            call for call in self.seat_calls() if call["cwd"] != str(self.worktree.resolve())
        ), None))
        self.assertIn("expensive", probe["argv"])
        self.assertEqual(self.own_posts(kind="system"), [])

    def test_11_first_fatal_preserves_unhandled_posts_across_a_failed_replay(self):
        self.blocked("claude-auth", seat="claude-code")
        self.assertFalse((Path(self.env["SWARM_STATE_DIR"]) / self.room / "w1.session").exists())
        cursor = self.cursor()
        self.mode("runtime", "w1")
        self.run_cli("unblock", "claude-code")
        self.resumed()
        self.wait_for(lambda: any("exited 1" in p["body"] for p in self.own_posts(kind="system")))
        self.refresh_cycle()
        self.assertEqual(self.cursor(), cursor)
        self.assertEqual(len(self.seat_calls()), 2)
        self.mode("success", "w1")
        self.send("retry with new evidence")
        self.wait_for(lambda: self.own_posts(kind="auto"))
        self.assertIn("finish the assigned work", self.seat_calls()[-1]["prompt"])
        self.assertIn("retry with new evidence", self.seat_calls()[-1]["prompt"])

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

    def test_probe_shutdown_reaps_the_group_and_removes_the_temporary_directory(self):
        for agent, reason in (("w1", "stop"), ("w2", "term"), ("w3", "orphan")):
            with self.subTest(reason=reason):
                proc, _ = self.blocked(agent=agent, SWARM_BLOCK_PROBE_SECS="0.8")
                self.mode("probe-orphan" if reason == "orphan" else "probe-child", agent)
                child_file = self.root / f"child-{agent}"
                self.wait_for(child_file.exists)
                pid = int(child_file.read_text())
                folder = Path(self.seat_calls()[-1]["cwd"]).parent

                def child_reaped():
                    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=2)
                    return not result.stdout.strip() or result.stdout.lstrip().startswith("Z")

                self.addCleanup(self.stop_detached, pid)
                if reason == "stop":
                    self.run_cli("stop", agent, "--from", "coord")
                elif reason == "term":
                    proc.terminate()
                else:
                    self.wait_for(child_reaped, timeout=2)
                    self.run_cli("stop", agent, "--from", "coord")
                proc.wait(timeout=4)
                self.assertTrue(child_reaped())
                self.assertFalse(folder.exists())
                self.run_cli("unblock", "billing-a")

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
                worker.wait(timeout=4)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class StalledRoomE2E(BlockedRoom):
    ALERT = (
        "import json, os, sys; "
        "open(sys.argv[1], 'a').write(json.dumps([sys.stdin.read(), os.environ['SWARM_ALERT_TEXT']]) + '\\n')"
    )

    def setUp(self):
        super().setUp()
        self.alert_log = self.root / "alerts.jsonl"
        self.cfg["alert_command"] = [sys.executable, "-c", self.ALERT, str(self.alert_log)]
        self.write_config()

    def seed_episode(self, *, coord_read=False, other_state="blocked"):
        self.run_cli("join", "--as", "w1", "--role", "worker")
        self.run_cli("join", "--as", "w2", "--role", "worker")
        self.r.hset(
            store.k_member(self.room, "w2"),
            mapping={"state": other_state, "doing": "Workspace is out of credits"},
        )
        stream = store.k_stream(self.room)
        old = int(time.time() * 1000) - 16 * 60_000
        self.r.xadd(stream, store.make_fields("w1", "coord", "seat crashed", kind="system"), id=f"{old}-0")
        latest = self.r.xadd(
            stream, store.make_fields("w2", "coord", "billing blocked", kind="blocked"), id=f"{old}-1",
        )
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

    def start_watchers(self):
        self.launch(rejoin=False)
        self.launch("w2", "billing-b", rejoin=False)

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
        from swarm import board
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
                    self.start_watchers()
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
