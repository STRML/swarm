"""End-to-end: `thebees room roll` carries a room's people into a fresh one; `thebees stats`; the busy-room warning."""
import contextlib
import io
import json
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import redis
try:
    import fakeredis
except ImportError:  # pragma: no cover
    fakeredis = None

from thebees import cli, store
try:
    from tests import test_token_savings
    from tests.test_cli_e2e import CliE2E, redis_up
except ImportError:
    import test_token_savings
    from test_cli_e2e import CliE2E, redis_up


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class RoomRollE2E(CliE2E):
    def setUp(self):
        super().setUp()
        self.new = self.room + "-2"

    def tearDown(self):
        for key in self.r.scan_iter(match=f"*{self.new}*"):
            self.r.delete(key)
        for key in self.r.scan_iter(match=f"*archived*{self.room}*"):
            self.r.delete(key)
        for key in self.r.scan_iter(match=f"*moved*{self.room}*"):
            self.r.delete(key)
        super().tearDown()

    def populate(self):
        self.run_thebees("title", "Build 52")
        self.join("boss", "--role", "coordinator")
        self.join("w1", "--role", "worker", "--group", "crew")
        self.run_thebees("state", "--as", "w1", "working", "--doing", "fixing the lock")
        self.run_thebees("notes", "--as", "w1", "branch kevin/lock at abc1234; next: rerun tests")
        self.send("old brief", "--to", "w1", "--topic", "brief")
        self.send("Your brief: own the lock code.", "--to", "w1", "--topic", "brief")
        self.send("chatter", "--to", "w1")
        self.run_thebees("poll", "--as", "w1")
        self.cli("--url", self.url, "--room", self.room, "poll", "--as", "boss")

    def roll(self, *extra, rc=0):
        return self.cli("--url", self.url, "room", "roll", self.room, self.new, *extra)

    @property
    def url(self):
        return test_token_savings.URL

    def test_roll_carries_title_roster_state_notes_and_newest_brief(self):
        self.populate()
        res = self.roll()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.r.hget(store.k_meta(self.new), "title"), "Build 52")
        w1 = self.r.hgetall(store.k_member(self.new, "w1"))
        self.assertEqual((w1["role"], w1["state"], w1["doing"]), ("worker", "working", "fixing the lock"))
        self.assertEqual(self.r.smembers(store.k_groups(self.new, "w1")), {"crew"})
        notes, _ = store.load_notes(self.r, self.new, "w1")
        self.assertIn("abc1234", notes)
        posts = [f for _, f in self.r.xrange(store.k_stream(self.new))]
        briefs = [p for p in posts if p.get("topic") == "brief"]
        self.assertEqual([b["body"] for b in briefs], ["Your brief: own the lock code."])
        pinned = [p for p in posts if p.get("topic") == "pinned"]
        self.assertEqual(len(pinned), 1)
        self.assertIn("fixing the lock", pinned[0]["body"])
        self.assertIn("abc1234", pinned[0]["body"])
        self.assertEqual(pinned[0]["kind"], "fyi")

    def test_old_room_is_archived_and_named_as_moved(self):
        self.populate()
        self.assertEqual(self.roll().returncode, 0)
        self.assertFalse(self.r.exists(store.k_stream(self.room)))
        archived = json.loads(self.cli("--url", self.url, "--json", "rooms", "--archived").stdout)
        self.assertIn(self.room, [store.archive_room_name(a["archive_id"]) for a in archived])
        self.assertEqual(self.r.get(store.k_moved(self.room)), self.new)

    def test_carried_posts_wake_no_one(self):
        self.populate()
        self.assertEqual(self.roll().returncode, 0)
        res = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w1", "--timeout", "0.3")
        self.assertEqual(res.stdout.strip(), "")

    def test_cli_on_the_old_name_follows_the_move(self):
        self.populate()
        self.assertEqual(self.roll().returncode, 0)
        sent = self.cli("--url", self.url, "--room", self.room, "send", "--from", "boss", "--to", "w1", "after roll")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertIn(f"moved to {self.new}", sent.stderr)
        got = self.cli("--url", self.url, "--room", self.room, "--json", "wait", "--as", "w1", "--timeout", "2")
        bodies = [json.loads(line)["body"] for line in got.stdout.splitlines()]
        self.assertEqual(bodies[-1], "after roll")
        self.assertTrue(bodies[0].startswith(f"Room {self.room} was rolled"), "the pinned summary rides along")
        self.assertFalse(self.r.exists(store.k_stream(self.room)), "following the move must not recreate the old room")

    def test_roll_refuses_a_taken_name_a_missing_room_and_itself(self):
        self.populate()
        self.r.xadd(store.k_stream(self.new), store.make_fields("x", "all", "squatter"))
        taken = self.roll()
        self.assertEqual(taken.returncode, 1)
        self.assertIn("already exists", taken.stderr)
        self.assertTrue(self.r.exists(store.k_stream(self.room)), "a refused roll changes nothing")
        missing = self.cli("--url", self.url, "room", "roll", self.room + "-nope", self.room + "-nope2")
        self.assertEqual(missing.returncode, 1)
        same = self.cli("--url", self.url, "room", "roll", self.room, self.room)
        self.assertEqual(same.returncode, 2)

    def test_a_post_that_follows_the_redirect_mid_roll_is_delivered(self):
        self.populate()
        real = store.archive_room

        def archive_then_post(r, room, *args, **kwargs):
            sent = self.cli("--url", self.url, "--room", self.room, "send", "--from", "boss", "--to", "w1", "mid-roll")
            self.assertEqual(sent.returncode, 0, sent.stderr)
            return real(r, room, *args, **kwargs)

        with mock.patch.object(store, "archive_room", archive_then_post):
            self.assertEqual(store.roll_room(self.r, self.room, self.new, 3600)[0], "ok")
        got = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w1", "--timeout", "2")
        self.assertIn("mid-roll", [json.loads(line)["body"] for line in got.stdout.splitlines()])

    def test_roll_window_post_written_to_old_before_archive_is_carried_to_new(self):
        self.populate()
        real = store.archive_room

        def post_to_old_then_archive(r, room, *args, **kwargs):
            r.xadd(store.k_stream(self.room), store.make_fields("boss", "w1", "in-window"))
            return real(r, room, *args, **kwargs)

        with mock.patch.object(store, "archive_room", post_to_old_then_archive):
            self.assertEqual(store.roll_room(self.r, self.room, self.new, 3600)[0], "ok")
        self.assertFalse(self.r.exists(store.k_stream(self.room)))
        got = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w1", "--timeout", "2")
        bodies = [json.loads(line)["body"] for line in got.stdout.splitlines()]
        self.assertEqual(bodies[-1], "in-window")

    def test_unread_posts_at_roll_time_are_carried_only_to_lagging_active_members(self):
        self.populate()
        self.join("w2", "--role", "worker")
        self.join("retiree", "--role", "worker")
        self.run_thebees("state", "--as", "retiree", "retired", "--doing", "done")
        self.send("for both", "--to", "w1,w2")
        self.send("for retiree", "--to", "retiree")
        self.run_thebees("poll", "--as", "w1")
        self.assertEqual(self.roll().returncode, 0)
        # w1 already read "for both" before the roll and must not be woken again.
        w1_wait = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w1", "--timeout", "0.3")
        self.assertEqual(w1_wait.stdout.strip(), "")
        # w2 had not read "for both", so it wakes on it in the new room.
        w2_wait = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w2", "--timeout", "2")
        w2_bodies = [json.loads(line)["body"] for line in w2_wait.stdout.splitlines()]
        self.assertEqual(w2_bodies[-1], "for both")
        # Retired members' unread posts are not carried into the fresh room.
        new_bodies = [f["body"] for _, f in self.r.xrange(store.k_stream(self.new))]
        self.assertNotIn("for retiree", new_bodies)

    def test_unread_cc_post_stays_held_after_roll_until_next_wake(self):
        self.populate()
        self.join("w2", "--role", "worker")
        self.send("cc report", "--to", "w1", "--cc", "w2")
        self.run_thebees("poll", "--as", "w1")
        self.assertEqual(self.roll().returncode, 0)
        # w2 was only cc'd, so the carried post must stay held and not wake w2.
        held_wait = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w2", "--timeout", "0.3")
        self.assertEqual(held_wait.stdout.strip(), "")
        self.cli("--url", self.url, "--room", self.new, "send", "--from", "boss", "--to", "w2", "real wake")
        got = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w2", "--timeout", "2")
        bodies = [json.loads(line)["body"] for line in got.stdout.splitlines()]
        self.assertIn("cc report", bodies)
        self.assertEqual(bodies[-1], "real wake")
        # w1 already read it and still has nothing pending.
        w1_wait = self.cli("--url", self.url, "--room", self.new, "--json", "wait", "--as", "w1", "--timeout", "0.3")
        self.assertEqual(w1_wait.stdout.strip(), "")

    def test_a_failed_archive_undoes_the_new_room_and_the_redirect(self):
        self.populate()
        with mock.patch.object(store, "archive_room", return_value={"status": "absent"}):
            status, reason = store.roll_room(self.r, self.room, self.new, 3600)
        self.assertEqual(status, "failed")
        self.assertIn("absent", reason)
        self.assertFalse(self.r.exists(store.k_moved(self.room)))
        self.assertEqual(list(self.r.scan_iter(match=f"*:{self.new}*")), [])
        self.assertTrue(self.r.exists(store.k_stream(self.room)))
        self.assertEqual(self.roll().returncode, 0, "a retry succeeds")

    def test_roll_refuses_a_name_that_was_rolled_away(self):
        self.populate()
        self.assertEqual(self.roll().returncode, 0)
        self.r.xadd(store.k_stream(self.room + "-c"), store.make_fields("x", "all", "c"))
        self.addCleanup(self.r.delete, store.k_stream(self.room + "-c"))
        back = self.cli("--url", self.url, "room", "roll", self.room + "-c", self.room)
        self.assertEqual(back.returncode, 1)
        self.assertIn("was rolled into", back.stderr)

    def test_rooms_warns_about_a_room_past_1500_posts_in_a_day(self):
        pipe = self.r.pipeline(transaction=False)
        for n in range(1501):
            pipe.xadd(store.k_stream(self.room), store.make_fields("boss", "all", f"post {n}"))
        pipe.execute()
        res = self.cli("--url", self.url, "rooms")
        self.assertIn(f"room {self.room} had more than 1,500 posts in the last 24 h", res.stderr)
        self.assertIn("thebees room roll", res.stderr)

    def test_stats_counts_posts_wakes_bytes_and_acks_per_seat(self):
        self.join("boss", "--role", "coordinator")
        self.join("w1")
        self.join("w2")
        self.send("do the thing", "--to", "w1")
        self.send("for your eyes", "--to", "w1", "--cc", "w2")
        self.send("Recorded, thanks.", "--to", "w2")
        self.send("Noted.", "--to", "w1", "--kind", "fyi")
        res = self.run_thebees("--json", "stats", "--hours", "24")
        stats = json.loads(res.stdout)
        boss, w1, w2 = (stats["seats"][a] for a in ("boss", "w1", "w2"))
        self.assertEqual((boss["posts"], boss["acks"]), (4, 2))
        self.assertEqual(boss["bytes"], sum(len(b) for b in ("do the thing", "for your eyes", "Recorded, thanks.", "Noted.")))
        self.assertEqual((w1["deliveries"], w1["wakes"], w1["held"]), (3, 1, 1))
        self.assertEqual((w2["deliveries"], w2["wakes"], w2["held"]), (2, 1, 1))
        self.assertEqual(stats["posts"], 4)
        text = self.run_thebees("stats", "--hours", "24").stdout
        self.assertIn("w1", text)
        self.assertIn("ack", text)

    def test_stats_handles_malformed_joined_and_state_at(self):
        self.join("boss", "--role", "coordinator")
        self.join("w1")
        self.join("w2")
        self.join("w3")
        self.r.hset(store.k_member(self.room, "w1"), "joined", "not-a-date")
        self.r.hset(store.k_member(self.room, "w2"), mapping={"state": "retired", "state_at": "2026-99-99"})
        self.r.hset(store.k_member(self.room, "w3"), mapping={"joined": "2026-01-01T00:00:00Z", "state": "retired"})
        self.r.hdel(store.k_member(self.room, "w3"), "state_at")
        self.send("ping w1", "--to", "w1")
        self.send("ping w2", "--to", "w2")
        self.send("ping w3", "--to", "w3")
        res = self.run_thebees("--json", "stats", "--hours", "24")
        self.assertEqual(res.returncode, 0, res.stderr)
        stats = json.loads(res.stdout)
        self.assertEqual(stats["seats"]["w1"]["wakes"], 1)
        self.assertEqual(stats["seats"]["w2"]["wakes"], 1)
        self.assertEqual(stats["seats"]["w3"]["wakes"], 1)
        for bad in ("nan", "inf", "-1"):
            bad_res = self.cli("--url", self.url, "--room", self.room, "stats", "--hours", bad)
            self.assertEqual(bad_res.returncode, 2, bad)
        huge = self.run_thebees("--json", "stats", "--hours", "87600")
        self.assertEqual(huge.returncode, 0, huge.stderr)

    def test_roll_drops_stale_floors_and_non_roster_cursors(self):
        self.populate()
        self.r.hset(store.k_member(self.room, "w1"), mapping={"replay_floor": "9999999999999-0", "backlog_floor": "9999999999999-0"})
        self.r.set(store.k_cursor(self.room, "lurker"), "1-0")
        self.assertEqual(self.roll().returncode, 0)
        new_w1 = self.r.hgetall(store.k_member(self.new, "w1"))
        self.assertNotIn("replay_floor", new_w1)
        self.assertNotIn("backlog_floor", new_w1)
        self.assertFalse(self.r.exists(store.k_cursor(self.room, "lurker")))


@unittest.skipUnless(test_token_savings.redis_up(), "local Redis not reachable")
class WorkerFollowsRollE2E(test_token_savings.TokenSavingsE2EBase, unittest.TestCase):
    def test_a_running_worker_moves_to_the_new_room_without_rejoining(self):
        new = self.room + "-2"
        self.addCleanup(lambda: [self.r.delete(k) for k in self.r.scan_iter(match=f"*{self.room}*")])
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        self.start_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.thebees("send", "--from", "coord", "--to", "w1", "--topic", "brief", "brief text")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")
        rolled = self.thebees("room", "roll", self.room, new)
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        self.thebees("send", "--from", "coord", "--to", "w1", "--room", new, "after-roll")
        self.wait_for(lambda: len(self.seat_calls()) >= 2, timeout=20)
        self.assertIn(f"room {new}", self.seat_calls()[1]["prompt"])
        self.assertIn("after-roll", self.seat_calls()[1]["prompt"])
        self.wait_for(lambda: self.r.hget(store.k_member(new, "w1"), "turns") == "2")

    def test_worker_migrates_state_dir_lock_and_honors_stop_file_in_new_room(self):
        import os
        new = self.room + "-2"
        self.addCleanup(lambda: [self.r.delete(k) for k in self.r.scan_iter(match=f"*{self.room}*")])
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        proc = self.start_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.thebees("send", "--from", "coord", "--to", "w1", "turn one")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")
        old_pid = os.path.join(self.state, self.room, "w1.pid")
        new_pid = os.path.join(self.state, new, "w1.pid")
        old_sess = os.path.join(self.state, self.room, "w1.cmd.session")
        new_sess = os.path.join(self.state, new, "w1.cmd.session")
        self.assertTrue(os.path.exists(old_pid))
        self.assertTrue(os.path.exists(old_sess))
        # Seed a dot-prefixed sibling agent's files in old_dir to verify w1 never steals them.
        sibling_pid = os.path.join(self.state, self.room, "w1.v2.pid")
        sibling_sess = os.path.join(self.state, self.room, "w1.v2.cmd.session")
        with open(sibling_pid, "w", encoding="utf-8") as f:
            f.write("999999")
        with open(sibling_sess, "w", encoding="utf-8") as f:
            f.write("sib-sess")
        rolled = self.thebees("room", "roll", self.room, new)
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        self.wait_for(lambda: os.path.exists(new_pid) and not os.path.exists(old_pid), timeout=10)
        self.assertTrue(os.path.exists(new_sess), "session file should move with the worker")
        self.assertTrue(os.path.exists(sibling_pid), "dot-prefixed sibling pid must stay untouched")
        self.assertTrue(os.path.exists(sibling_sess), "dot-prefixed sibling session must stay untouched")
        self.assertFalse(os.path.exists(os.path.join(self.state, new, "w1.v2.pid")))
        # Write ONLY the stop file in the new room's state dir (no __SHUTDOWN__ post) to prove follow_move updated state_dir.
        with open(os.path.join(self.state, new, "stop-w1"), "w", encoding="utf-8") as f:
            f.write("stop via new dir\n")
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertEqual(self.r.hget(store.k_member(new, "w1"), "state"), "retired")
        self.assertIn("stop via new dir", self.r.hget(store.k_member(new, "w1"), "doing") or "")
        self.assertFalse(os.path.exists(new_pid), "worker should unlock its new pid file on exit")

    def test_worker_mid_roll_auto_post_and_commit_never_recreate_old_stream(self):
        import os, textwrap
        new = self.room + "-2"
        self.addCleanup(lambda: [self.r.delete(k) for k in self.r.scan_iter(match=f"*{self.room}*")])
        started = os.path.join(self.tmp, "turn.started")
        release = os.path.join(self.tmp, "turn.release")
        slow_seat = os.path.join(self.tmp, "slow_seat.py")
        with open(slow_seat, "w", encoding="utf-8") as f:
            f.write(textwrap.dedent(f"""\
                import json, os, sys, time
                prompt = sys.stdin.read()
                with open(os.environ["FAKE_LOG"], "a") as lf:
                    lf.write(json.dumps({{"prompt": prompt}}) + "\\n")
                if not os.path.exists({started!r}):
                    open({started!r}, "w").close()
                    deadline = time.time() + 15
                    while not os.path.exists({release!r}) and time.time() < deadline:
                        time.sleep(0.05)
                print(json.dumps({{"type": "result", "result": "auto reply body", "session_id": "s1",
                                   "usage": {{"input_tokens": 5, "output_tokens": 5}}}}))
            """))
        self.env["THEBEES_SEAT_CMD"] = f"{test_token_savings.sys.executable} {slow_seat}"
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        self.start_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        # Seed a prior unread post from w1 to w2 so roll_room carries a from=w1 entry into `new`
        # during w1's turn; carried posts must not suppress w1's auto-reply.
        self.thebees("join", "--as", "w2")
        self.thebees("send", "--from", "w1", "--to", "w2", "earlier from w1")
        self.thebees("send", "--from", "coord", "--to", "w1", "before roll")
        self.wait_for(lambda: os.path.exists(started), timeout=10)
        # Roll while the worker is mid-turn on the old room.
        rolled = self.thebees("room", "roll", self.room, new)
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        open(release, "w").close()
        self.wait_for(
            lambda: any(
                f.get("body") == "auto reply body" for _, f in self.r.xrange(store.k_stream(new))
            ),
            timeout=15,
        )
        self.wait_for(lambda: self.r.hget(store.k_member(new, "w1"), "state") == "waiting", timeout=10)
        self.assertFalse(self.r.exists(store.k_stream(self.room)), "mid-roll auto-post must not recreate stream:old")
        self.assertFalse(self.r.exists(store.k_cursor(self.room, "w1")), "mid-roll commit must not recreate cursor:old")
        self.assertFalse(self.r.exists(store.k_member(self.room, "w1")), "mid-roll state/usage must not recreate member:old")
        # Worker must NOT re-execute "before roll" after following the move, and continues accepting new work in `new`.
        time.sleep(1.0)
        self.assertEqual(len(self.seat_calls()), 1, "completed in-flight post must not execute twice after roll")
        self.thebees("send", "--from", "coord", "--to", "w1", "--room", new, "follow-up in new")
        self.wait_for(lambda: len(self.seat_calls()) == 2, timeout=15)
        self.assertIn("follow-up in new", self.seat_calls()[1]["prompt"])


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class RoomRollNarrowWindowTests(unittest.TestCase):
    """Deterministic tests for the narrow-window room-roll races tracked in #57."""

    def setUp(self):
        self.r = fakeredis.FakeStrictRedis(server=fakeredis.FakeServer(), decode_responses=True)
        self.room = "race-old"
        self.new = "race-new"
        self.r.hset(store.k_meta(self.room), "title", "Race Room")
        self.r.xadd(store.k_stream(self.room), store.make_fields("boss", "all", "hello"))
        store.join_member(self.r, self.room, "boss", role="coordinator")
        store.join_member(self.r, self.room, "w1", role="worker")

    def _wait_args(self, room, agent="w1", timeout=2.0):
        return SimpleNamespace(
            room=room, as_agent=agent, timeout=timeout, topic=None, reply_to=None,
            kind=(), wake_kinds=(), json=True,
        )

    def _run_wait(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.cmd_wait(self.r, args)
        msgs = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return rc, msgs, err.getvalue()

    def test_wait_mid_roll_waking_commit_refusal_follows_move_without_duplicate(self):
        self.r.xadd(store.k_stream(self.room), store.make_fields("boss", "boss,w1", "held-cc", cc="w1"))
        self.r.xadd(store.k_stream(self.room), store.make_fields("boss", "w1", "wake-race"))
        real_commit = store.commit_cursor
        rolled = []

        def roll_before_commit(r, room, agent, cursor, prefix=None):
            if room == self.room and not rolled:
                rolled.append(store.roll_room(r, self.room, self.new, 3600))
            return real_commit(r, room, agent, cursor, prefix=prefix)

        args = self._wait_args(self.room)
        with mock.patch.object(store, "commit_cursor", side_effect=roll_before_commit):
            rc, msgs, err = self._run_wait(args)

        self.assertEqual(rolled[0][0], "ok")
        self.assertEqual(rc, 0)
        self.assertEqual(args.room, self.new)
        self.assertIn(f"moved to {self.new}", err)
        bodies = [m["body"] for m in msgs]
        self.assertIn("held-cc", bodies)
        self.assertEqual(bodies[-1], "wake-race")
        self.assertTrue(any(m.get("topic") == "pinned" for m in msgs))

        rc2, msgs2, _ = self._run_wait(self._wait_args(self.new, timeout=0.05))
        self.assertEqual(rc2, store.RC_NONE)
        self.assertEqual(msgs2, [], "carried batch must not be delivered a second time")

    def test_wait_re_reads_after_failed_roll_rollback_on_commit_refusal(self):
        self.r.xadd(store.k_stream(self.room), store.make_fields("boss", "w1", "wake-after-rollback"))
        real_commit = store.commit_cursor
        calls = [0]

        def fail_once(r, room, agent, cursor, prefix=None):
            calls[0] += 1
            if calls[0] == 1:
                return False
            return real_commit(r, room, agent, cursor, prefix=prefix)

        args = self._wait_args(self.room)
        with mock.patch.object(store, "commit_cursor", side_effect=fail_once):
            rc, msgs, _ = self._run_wait(args)

        self.assertEqual(calls[0], 2)
        self.assertEqual(rc, 0)
        self.assertEqual([m["body"] for m in msgs], ["wake-after-rollback"])
        rc2, msgs2, _ = self._run_wait(self._wait_args(self.room, timeout=0.05))
        self.assertEqual((rc2, msgs2), (store.RC_NONE, []))

    def test_wait_non_waking_empty_held_commit_refusal_follows_move(self):
        self.r.xadd(store.k_stream(self.room), store.make_fields("boss", "other", "not-for-w1"))
        real_commit = store.commit_cursor
        rolled = []

        def roll_on_empty_commit(r, room, agent, cursor, prefix=None):
            if room == self.room and not rolled:
                rolled.append(store.roll_room(r, self.room, self.new, 3600))
                r.xadd(store.k_stream(self.new), store.make_fields("boss", "w1", "wake-in-new"))
            return real_commit(r, room, agent, cursor, prefix=prefix)

        args = self._wait_args(self.room)
        with mock.patch.object(store, "commit_cursor", side_effect=roll_on_empty_commit):
            rc, msgs, err = self._run_wait(args)

        self.assertEqual(rolled[0][0], "ok")
        self.assertEqual(rc, 0)
        self.assertEqual(args.room, self.new)
        self.assertIn(f"moved to {self.new}", err)
        self.assertEqual([m["body"] for m in msgs][-1], "wake-in-new")

    def test_roll_recovers_archive_summary_and_pending_posts_on_post_rename_redis_error(self):
        # Seed a pre-existing archive for this room, a sibling room archive, and a malformed key.
        old_aid = f"{self.room}:1000"
        self.r.xadd(store.archive_stream(old_aid), store.make_fields("boss", "w1", "ancient-post"))
        self.r.xadd(store.archive_stream(f"{self.room}-2:9999"), store.make_fields("boss", "w1", "sibling-post"))
        self.r.set(f"{store.archive_prefix()}{self.room}:bad:123:{store.k_stream(self.room)}", "noise")
        self.r.set(f"{store.archive_prefix()}{self.room}:notanumber:{store.k_stream(self.room)}", "noise")
        self.assertEqual(store._room_archive_ids(self.r, self.room, store.key_prefix()), {old_aid})

        self.r.xadd(store.k_stream(self.room), store.make_fields("boss", "w1", "unread-before-roll"))
        real_archive = store.archive_room
        captured = {}

        def archive_then_drop_reply(r, room, retain_seconds, force=False, idle_ms=None, prefix=None):
            r.xadd(store.k_stream(self.room), store.make_fields("boss", "w1", "in-roll-window"))
            res = real_archive(r, room, retain_seconds, force=force, idle_ms=idle_ms, prefix=prefix)
            captured["aid"] = res["archive_id"]
            raise redis.ConnectionError("reply lost after rename")

        with mock.patch.object(store, "archive_room", side_effect=archive_then_drop_reply):
            status, aid = store.roll_room(self.r, self.room, self.new, 3600)

        self.assertEqual(status, "ok")
        self.assertEqual(aid, captured["aid"])
        self.assertNotEqual(aid, old_aid)
        entries = [fields for _, fields in self.r.xrange(store.k_stream(self.new))]
        pinned = [f for f in entries if f.get("topic") == "pinned"]
        self.assertEqual(len(pinned), 1)
        self.assertIn(captured["aid"], pinned[0]["body"])
        bodies = [f["body"] for f in entries]
        self.assertIn("unread-before-roll", bodies)
        self.assertIn("in-roll-window", bodies)
        self.assertNotIn("ancient-post", bodies)
        self.assertFalse(self.r.exists(store.k_cursor(self.room, "w1")))

    def test_roll_without_new_archive_after_stream_vanishes_does_not_replay_prior_archive(self):
        old_aid = f"{self.room}:1000"
        self.r.xadd(store.archive_stream(old_aid), store.make_fields("boss", "w1", "ancient-post"))

        def clear_and_raise(r, room, *args, **kwargs):
            store.clear_room(r, room, force=True)
            raise redis.ConnectionError("vanished")

        with mock.patch.object(store, "archive_room", side_effect=clear_and_raise):
            status, aid = store.roll_room(self.r, self.room, self.new, 3600)

        self.assertEqual((status, aid), ("ok", "?"))
        self.assertFalse(self.r.exists(store.k_cursor(self.room, "w1")))
        bodies = [f["body"] for _, f in self.r.xrange(store.k_stream(self.new))]
        self.assertNotIn("ancient-post", bodies)

    def test_roll_error_before_archiving_rolls_back_even_if_old_stream_vanishes(self):
        real_open = store._open_successor

        def open_then_vanish(r, old, new, roster, p, snapshot_head=None):
            real_open(r, old, new, roster, p, snapshot_head)
            r.delete(store.k_stream(old, p))
            raise redis.ConnectionError("failed during open")

        with mock.patch.object(store, "_open_successor", side_effect=open_then_vanish):
            status, reason = store.roll_room(self.r, self.room, self.new, 3600)

        self.assertEqual(status, "failed")
        self.assertIn("failed during open", reason)
        self.assertFalse(self.r.exists(store.k_moved(self.room)))
        self.assertFalse(self.r.exists(store.k_stream(self.new)))


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (RoomRollE2E, WorkerFollowsRollE2E, RoomRollNarrowWindowTests):
        suite.addTests(case(n) for n in loader.getTestCaseNames(case) if n in vars(case))
    return suite
