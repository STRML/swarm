"""End-to-end: `swarm room roll` carries a room's people into a fresh one; `swarm stats`; the busy-room warning."""
import json
import time
import unittest
from unittest import mock

from swarm import store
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
        self.run_swarm("title", "Build 52")
        self.join("boss", "--role", "coordinator")
        self.join("w1", "--role", "worker", "--group", "crew")
        self.run_swarm("state", "--as", "w1", "working", "--doing", "fixing the lock")
        self.run_swarm("notes", "--as", "w1", "branch kevin/lock at abc1234; next: rerun tests")
        self.send("old brief", "--to", "w1", "--topic", "brief")
        self.send("Your brief: own the lock code.", "--to", "w1", "--topic", "brief")
        self.send("chatter", "--to", "w1")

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
        self.assertIn("swarm room roll", res.stderr)

    def test_stats_counts_posts_wakes_bytes_and_acks_per_seat(self):
        self.join("boss", "--role", "coordinator")
        self.join("w1")
        self.join("w2")
        self.send("do the thing", "--to", "w1")
        self.send("for your eyes", "--to", "w1", "--cc", "w2")
        self.send("Recorded, thanks.", "--to", "w2")
        self.send("Noted.", "--to", "w1", "--kind", "fyi")
        res = self.run_swarm("--json", "stats", "--hours", "24")
        stats = json.loads(res.stdout)
        boss, w1, w2 = (stats["seats"][a] for a in ("boss", "w1", "w2"))
        self.assertEqual((boss["posts"], boss["acks"]), (4, 2))
        self.assertEqual(boss["bytes"], sum(len(b) for b in ("do the thing", "for your eyes", "Recorded, thanks.", "Noted.")))
        self.assertEqual((w1["deliveries"], w1["wakes"], w1["held"]), (3, 1, 1))
        self.assertEqual((w2["deliveries"], w2["wakes"], w2["held"]), (2, 1, 1))
        self.assertEqual(stats["posts"], 4)
        text = self.run_swarm("stats", "--hours", "24").stdout
        self.assertIn("w1", text)
        self.assertIn("ack", text)


class WorkerFollowsRollE2E(test_token_savings.TokenSavingsE2E):
    def test_a_running_worker_moves_to_the_new_room_without_rejoining(self):
        new = self.room + "-2"
        self.addCleanup(lambda: [self.r.delete(k) for k in self.r.scan_iter(match=f"*{self.room}*")])
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        self.start_worker()
        self.wait_for(lambda: self.member().get("state") == "waiting")
        self.swarm("send", "--from", "coord", "--to", "w1", "--topic", "brief", "brief text")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")
        rolled = self.swarm("room", "roll", self.room, new)
        self.assertEqual(rolled.returncode, 0, rolled.stderr)
        self.swarm("send", "--from", "coord", "--to", "w1", "--room", new, "after-roll")
        self.wait_for(lambda: len(self.seat_calls()) >= 2, timeout=20)
        self.assertIn(f"room {new}", self.seat_calls()[1]["prompt"])
        self.assertIn("after-roll", self.seat_calls()[1]["prompt"])
        self.wait_for(lambda: self.r.hget(store.k_member(new, "w1"), "turns") == "2")


def load_tests(loader, tests, pattern):
    suite = unittest.TestSuite()
    for case in (RoomRollE2E, WorkerFollowsRollE2E):
        suite.addTests(case(n) for n in loader.getTestCaseNames(case) if n in vars(case))
    return suite
