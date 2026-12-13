"""Verifier lenses, store side: verdict quorum, room-roll verdict carry, `split_cc`, the `auto` marker, hive and board."""
import unittest
from unittest import mock

try:
    import fakeredis
except ImportError:  # pragma: no cover
    fakeredis = None

from thebees import store

try:
    from thebees import board, hive
    from tests.test_hive import make_state, plain
except ImportError:  # pragma: no cover
    try:
        from test_hive import make_state, plain
        from thebees import board, hive
    except ImportError:
        board = hive = None

ROOM = "lens"
SHA_A = "a" * 40
SHA_B = "b" * 40


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.r = fakeredis.FakeStrictRedis(decode_responses=True)
        self.room = ROOM

    def member(self, name, role="verifier", *, room=None, present=True, state="working", **extra):
        room = room or self.room
        store.join_member(self.r, room, name, role=role, harness=extra.pop("harness", "claude"),
                          model=extra.pop("model", "claude-opus-5-5"), track=extra.pop("track", None))
        mapping = {"state": state, **extra}
        self.r.hset(store.k_member(room, name), mapping=mapping)
        if not present:
            self.r.delete(store.k_presence(room, name))

    def post(self, frm, sha=None, status=None, *, to="coordinator", kind="verdict", room=None, body="x", **kw):
        fields = store.make_fields(frm, to, body, kind=kind, sha=sha or "", status=status or "", **kw)
        return self.r.xadd(store.k_stream(room or self.room), fields)

    def verdicts(self, **kw):
        return store.collect_verdicts(self.r, self.room, **kw)


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class FieldsTests(StoreCase):
    def test_split_cc_merges_held_members_into_to(self):
        cases = [
            ("a", "", ("a", "")),
            ("a,b", "c,d", ("a,b,c,d", "c,d")),
            ("a,b", "b,c", ("a,b,c", "c")),
            ("a", "c,,c,", ("a,c", "c")),
            ("a", "a", ("a", "")),
        ]
        for to, cc, expected in cases:
            with self.subTest(to=to, cc=cc):
                self.assertEqual(store.split_cc(to, cc), expected)

    def test_split_cc_matches_the_cli_helper(self):
        from thebees import cli
        for to, cc in (("a", ""), ("a,b", "b,c,d"), ("@crew", "x,x")):
            self.assertEqual(store.split_cc(to, cc), cli._split_cc(to, cc))

    def test_auto_field_round_trips_and_is_absent_by_default(self):
        self.assertEqual(store.make_fields("a", "b", "hi")["body"], "hi")
        self.assertNotIn("auto", store.make_fields("a", "b", "hi"))
        fields = store.make_fields("a", "b", "hi", auto=True)
        self.assertEqual(fields["auto"], "1")
        msg = store.fields_to_msg("1-0", fields)
        self.assertEqual(msg["auto"], "1")
        self.assertNotIn("auto", store.fields_to_msg("1-0", store.make_fields("a", "b", "hi")))
        self.assertEqual(store.fields_to_msg("1-0", store.make_fields("a", "b", "hi", sha="abc", status="PASS"))["sha"], "abc")

    def test_lens_flags_are_private_and_lens_is_not(self):
        self.assertIn("lens_needs_tools", store.PRIVATE_FIELDS)
        self.assertIn("no_snapshot", store.PRIVATE_FIELDS)
        self.assertNotIn("lens", store.MEMBER_FIELDS)
        self.member("v1", lens="pentester", lens_needs_tools="1", no_snapshot="1")
        [entry] = store.list_roster(self.r, self.room)
        self.assertEqual(entry["lens"], "pentester")
        self.assertNotIn("lens_needs_tools", entry)
        self.assertNotIn("no_snapshot", entry)


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class CollectVerdictsTests(StoreCase):
    def rows(self, **kw):
        return {row["verifier"]: row["status"] for row in self.verdicts(**kw)["rows"]}

    def test_all_pass_on_sha_exits_zero(self):
        self.member("v1", lens="executor")
        self.member("v2", lens="state")
        self.post("v1", SHA_A, "PASS")
        self.post("v2", SHA_A, "PASS")
        result = self.verdicts(sha=SHA_A)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["expected"], ["v1", "v2"])
        row = result["rows"][0]
        self.assertEqual((row["lens"], row["model"], row["harness"], row["target"]), ("executor", "claude-opus-5-5", "claude", SHA_A))
        self.assertTrue(row["msg_id"])

    def test_zero_verifiers_or_zero_verdicts_never_pass(self):
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 10)
        self.member("v1")
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 10)
        self.assertEqual(self.verdicts()["exit_code"], 10)

    def test_changes_needed_exits_one_and_beats_pending(self):
        self.member("v1")
        self.member("v2")
        self.post("v1", SHA_A, "CHANGES_NEEDED")
        result = self.verdicts(sha=SHA_A)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(self.rows(sha=SHA_A), {"v1": "CHANGES_NEEDED", "v2": "PENDING"})

    def test_crashed_verifier_is_gone_and_blocks_a_pass_until_stopped(self):
        self.member("v1")
        self.member("v2", present=False)
        self.post("v1", SHA_A, "PASS")
        result = self.verdicts(sha=SHA_A)
        self.assertEqual(self.rows(sha=SHA_A), {"v1": "PASS", "v2": "GONE"})
        self.assertEqual(result["exit_code"], 10)
        self.assertEqual(self.verdicts()["exit_code"], 10)
        self.r.hset(store.k_member(self.room, "v2"), "state", "retired")
        stopped = self.verdicts(sha=SHA_A)
        self.assertEqual(stopped["expected"], ["v1"])
        self.assertEqual(stopped["exit_code"], 0)

    def test_a_gone_verifier_that_already_voted_keeps_its_verdict(self):
        self.member("v1", present=False)
        self.post("v1", SHA_A, "PASS")
        self.assertEqual(self.rows(sha=SHA_A), {"v1": "PASS"})
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 0)

    def test_non_verifiers_and_other_tracks_do_not_join_the_quorum(self):
        self.member("boss", "coordinator")
        self.member("w1", "worker")
        self.member("v1", track="T1")
        self.member("v2", track="T2")
        self.post("v1", SHA_A, "PASS")
        self.post("w1", SHA_A, "CHANGES_NEEDED")
        self.assertEqual(self.verdicts(sha=SHA_A, track="T1")["expected"], ["v1"])
        self.assertEqual(self.verdicts(sha=SHA_A, track="T1")["exit_code"], 0)
        self.assertEqual(self.verdicts(sha=SHA_A)["expected"], ["v1", "v2"])
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 10)

    def test_custom_readonly_predicate_picks_the_verifiers(self):
        self.member("a1", "auditor")
        self.member("v1")
        self.post("a1", SHA_A, "PASS")
        result = self.verdicts(sha=SHA_A, is_readonly=lambda role: role == "auditor")
        self.assertEqual((result["expected"], result["exit_code"]), (["a1"], 0))

    def test_verifier_lite_is_a_verifier_by_default(self):
        self.member("v1", "verifier-lite")
        self.assertEqual(self.verdicts()["expected"], ["v1"])

    def test_a_later_verdict_on_the_same_sha_replaces_an_earlier_one(self):
        self.member("v1")
        self.post("v1", SHA_A, "CHANGES_NEEDED")
        self.post("v1", SHA_A, "PASS")
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 0)
        self.post("v1", SHA_A, "CHANGES_NEEDED")
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 1)

    def test_short_and_full_sha_match_whichever_is_asked(self):
        self.member("v1")
        self.member("v2")
        self.post("v1", SHA_A, "PASS")
        self.post("v2", SHA_A[:7], "PASS")
        for ask in (SHA_A, SHA_A[:7], SHA_A[:12], SHA_A.upper()):
            with self.subTest(ask=ask):
                result = self.verdicts(sha=ask)
                self.assertEqual(result["exit_code"], 0, result)
                self.assertEqual(result["target"], SHA_A)

    def test_a_full_pass_supersedes_an_earlier_short_changes_needed(self):
        self.member("v1")
        self.post("v1", SHA_A[:7], "CHANGES_NEEDED")
        self.post("v1", SHA_A, "PASS")
        for ask in (SHA_A, SHA_A[:7]):
            with self.subTest(ask=ask):
                result = self.verdicts(sha=ask)
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(self.rows(sha=ask), {"v1": "PASS"})
        self.post("v1", SHA_A[:7], "CHANGES_NEEDED")
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 1)

    def test_hex_case_is_normalised(self):
        self.member("v1")
        self.post("v1", SHA_A[:7].upper(), "PASS")
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 0)

    def test_divergent_shas_sharing_a_prefix_are_ambiguous(self):
        self.member("v1")
        self.member("v2")
        x, y = "abc1234" + "0" * 33, "abc1234" + "1" * 33
        self.post("v1", x, "PASS")
        self.post("v2", y, "PASS")
        short = self.verdicts(sha="abc1234")
        self.assertEqual(short["exit_code"], 1)
        self.assertTrue(short["ambiguous_query"])
        self.assertEqual(self.verdicts(sha=x)["exit_code"], 10)
        self.assertEqual(self.rows(sha=x), {"v1": "PASS", "v2": "PENDING"})
        self.assertFalse(self.verdicts(sha=x)["ambiguous_query"])

    def test_a_short_sha_that_fits_two_commits_is_flagged(self):
        self.member("v1")
        x, y = "abc1234" + "0" * 33, "abc1234" + "1" * 33
        self.post("v1", x, "PASS")
        self.post("v1", y, "PASS")
        self.post("v1", "abc1234", "PASS")
        result = self.verdicts(sha=x)
        self.assertEqual(result["ambiguous"], ["abc1234"])
        self.assertEqual(result["exit_code"], 1)

    def test_plan_and_non_hex_targets_stay_exact(self):
        self.member("v1")
        self.member("v2")
        self.post("v1", "plan-0123456789ab", "PASS")
        self.post("v2", "plan-0123456789", "PASS")
        result = self.verdicts(sha="plan-0123456789ab")
        self.assertEqual(self.rows(sha="plan-0123456789ab"), {"v1": "PASS", "v2": "PENDING"})
        self.assertEqual(result["exit_code"], 10)
        self.post("v2", "plan-0123456789ab", "PASS")
        self.assertEqual(self.verdicts(sha="plan-0123456789ab")["exit_code"], 0)
        self.assertEqual(self.verdicts(sha="plan-0123456789AB")["exit_code"], 10)

    def test_multi_round_without_sha_judges_each_verifiers_newest_verdict(self):
        self.member("v1")
        self.member("v2")
        self.post("v1", SHA_A, "CHANGES_NEEDED")
        self.post("v2", SHA_A, "PASS")
        self.assertEqual(self.verdicts()["exit_code"], 1)
        self.post("v1", SHA_B, "PASS")
        self.assertEqual(self.verdicts()["exit_code"], 0)
        result = self.verdicts(sha=SHA_B)
        self.assertEqual(self.rows(sha=SHA_B), {"v1": "PASS", "v2": "PENDING"})
        self.assertEqual(result["exit_code"], 10)
        self.post("v2", SHA_B[:7], "PASS")
        self.assertEqual(self.verdicts(sha=SHA_B)["exit_code"], 0)
        self.assertEqual(self.verdicts(sha=SHA_A)["exit_code"], 1)

    def test_without_sha_the_table_lists_every_target_and_pending_verifiers(self):
        self.member("v1")
        self.member("v2", present=False)
        self.post("v1", SHA_A, "CHANGES_NEEDED")
        self.post("v1", SHA_B, "PASS")
        rows = [(row["target"], row["verifier"], row["status"]) for row in self.verdicts()["rows"]]
        self.assertEqual(rows, [(SHA_A, "v1", "CHANGES_NEEDED"), (SHA_B, "v1", "PASS"), ("", "v2", "GONE")])

    def test_unkeyed_verdicts_are_surfaced_and_never_counted(self):
        self.member("v1")
        self.post("v1", None, None, body="looks fine")
        self.post("v1", SHA_A, None, body="half keyed")
        self.post("v1", None, "PASS", body="half keyed")
        self.post("v1", SHA_A, "MAYBE", body="bad status")
        result = self.verdicts(sha=SHA_A)
        self.assertEqual(len(result["unkeyed"]), 4)
        self.assertEqual({u["from"] for u in result["unkeyed"]}, {"v1"})
        self.assertEqual(result["exit_code"], 10)
        self.assertEqual(self.verdicts()["exit_code"], 10)

    def test_other_kinds_with_a_sha_are_ignored(self):
        self.member("v1")
        self.post("v1", None, None, kind="msg", body="hello")
        result = self.verdicts(sha=SHA_A)
        self.assertEqual(result["unkeyed"], [])
        self.assertEqual(result["exit_code"], 10)

    def test_stream_is_read_in_bounded_pages(self):
        self.member("v1")
        for i in range(1203):
            self.post("v1", SHA_A, "CHANGES_NEEDED" if i < 1200 else "PASS", body=str(i))
        counts = []
        real = self.r.xrange

        def spy(*args, **kwargs):
            counts.append(kwargs.get("count"))
            return real(*args, **kwargs)

        with mock.patch.object(self.r, "xrange", side_effect=spy):
            result = self.verdicts(sha=SHA_A)
        self.assertEqual(result["exit_code"], 0)
        self.assertGreaterEqual(len(counts), 3)
        self.assertTrue(all(c == store.VERDICT_PAGE == 500 for c in counts), counts)

    def test_archive_keeps_retired_verifiers_and_their_verdicts(self):
        self.member("boss", "coordinator")
        self.member("v1", lens="state")
        self.member("v2", lens="executor")
        self.post("v1", SHA_A, "PASS")
        self.post("v2", SHA_A, "PASS")
        for name in ("boss", "v1", "v2"):
            self.r.hset(store.k_member(self.room, name), "state", "retired")
        self.assertEqual(self.verdicts(sha=SHA_A)["expected"], [])
        archived = store.archive_room(self.r, self.room, 3600, force=True)
        self.assertEqual(archived["status"], "ok")
        aid = archived["archive_id"]
        result = store.collect_verdicts(self.r, self.room, sha=SHA_A[:7], archive=aid)
        self.assertEqual(result["expected"], ["v1", "v2"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual({row["lens"] for row in result["rows"]}, {"state", "executor"})

    def test_latest_verdict_by_verifier_is_each_live_verifiers_newest_across_shas(self):
        self.member("v1", track="T")
        self.member("v2", track="T")
        self.member("v3", track="U")
        self.member("v4", state="retired")
        self.post("v1", SHA_A, "PASS")
        self.post("v1", SHA_B, "CHANGES_NEEDED")
        self.post("v2", SHA_A, "PASS")
        self.post("v3", SHA_A, "CHANGES_NEEDED")
        self.post("v4", SHA_A, "CHANGES_NEEDED")
        latest = store.latest_verdict_by_verifier(self.r, self.room, track="T")
        self.assertEqual({k: (v["sha"], v["status"]) for k, v in latest.items()},
                         {"v1": (SHA_B, "CHANGES_NEEDED"), "v2": (SHA_A, "PASS")})
        everyone = store.latest_verdict_by_verifier(self.r, self.room)
        self.assertEqual(sorted(everyone), ["v1", "v2", "v3"])


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class RollRoomVerdictTests(StoreCase):
    def setUp(self):
        super().setUp()
        self.new = ROOM + "-2"
        self.member("boss", "coordinator")
        self.member("v1")
        self.member("v2")

    def stream(self, room):
        return [(i, f) for i, f in self.r.xrange(store.k_stream(room))]

    def carried(self, room=None):
        return [(i, f) for i, f in self.stream(room or self.new) if f.get("kind") == "verdict"]

    def test_roll_carries_the_latest_verdict_per_sender_and_sha_in_order_held(self):
        first = self.post("v1", SHA_A, "CHANGES_NEEDED")
        second = self.post("v1", SHA_A, "PASS")
        third = self.post("v2", SHA_A[:7], "PASS")
        fourth = self.post("v1", SHA_B, "PASS")
        self.post("boss", None, None, kind="msg", to="v1", body="chatter")
        self.post("v2", None, None, body="un-keyed verdict")
        self.assertEqual(store.roll_room(self.r, self.room, self.new, 3600)[0], "ok")
        carried = self.carried()
        self.assertEqual([f["carried_from"] for _, f in carried], [second, third, fourth])
        self.assertNotIn(first, [f["carried_from"] for _, f in carried])
        for _, fields in carried:
            self.assertEqual(fields["cc"], fields["to"])
            msg = store.fields_to_msg("1-0", fields)
            self.assertEqual(store.primary_targets(msg), "")
            for agent in ("boss", "v1", "v2", "someone-new"):
                self.assertFalse(store.wakes(msg, agent), agent)
        self.assertEqual([(f["from"], f["sha"], f["status"]) for _, f in carried],
                         [("v1", SHA_A, "PASS"), ("v2", SHA_A[:7], "PASS"), ("v1", SHA_B, "PASS")])

    def test_collect_verdicts_reads_the_carried_verdicts_in_the_new_room(self):
        self.post("v1", SHA_A, "CHANGES_NEEDED")
        self.post("v1", SHA_A, "PASS")
        self.post("v2", SHA_A, "PASS")
        store.roll_room(self.r, self.room, self.new, 3600)
        result = store.collect_verdicts(self.r, self.new, sha=SHA_A)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["expected"], ["v1", "v2"])

    def read_everything(self, room, *agents):
        head = self.r.xrevrange(store.k_stream(room), count=1)[0][0]
        for agent in agents:
            self.r.set(store.k_cursor(room, agent), head)

    def test_post_roll_replay_joiners_are_not_woken_by_carried_verdicts(self):
        self.post("v1", SHA_A, "PASS", to="boss")
        self.post("v2", SHA_A, "PASS", to="boss,@crew")
        self.read_everything(self.room, "boss", "v1", "v2")
        store.roll_room(self.r, self.room, self.new, 3600)
        self.assertEqual(len(self.carried()), 2)
        store.join_member(self.r, self.new, "late", replay=True, role="worker")
        delivered, _, _ = store.read_cursor_batch(self.r, self.new, "late")
        self.assertEqual([m for m in delivered if m["kind"] == "verdict"], [])
        store.join_member(self.r, self.new, "boss2", replay=True, role="coordinator", groups=["crew"])
        delivered, _, _ = store.read_cursor_batch(self.r, self.new, "boss2")
        verdicts = [m for m in delivered if m["kind"] == "verdict"]
        self.assertEqual(len(verdicts), 1)
        self.assertFalse(store.wakes(verdicts[0], "boss2", {"crew"}))
        store.join_member(self.r, self.new, "boss", replay=True, role="coordinator")
        delivered, _, _ = store.read_cursor_batch(self.r, self.new, "boss")
        verdicts = [m for m in delivered if m["kind"] == "verdict"]
        self.assertEqual(len(verdicts), 2)
        self.assertEqual([store.wakes(m, "boss") for m in verdicts], [False, False])

    def test_a_verdict_posted_during_the_roll_window_is_carried_even_when_already_read(self):
        before = self.post("v1", SHA_A, "PASS")
        original = store._open_successor
        window = {}

        def open_then_post(*args, **kwargs):
            original(*args, **kwargs)
            window["id"] = self.post("v2", SHA_A, "PASS", to="boss")
            window["unread"] = self.post("v1", SHA_B, "PASS", to="v2")
            self.r.set(store.k_cursor(self.room, "boss"), window["id"])

        with mock.patch.object(store, "_open_successor", side_effect=open_then_post):
            self.assertEqual(store.roll_room(self.r, self.room, self.new, 3600)[0], "ok")
        carried = {f["carried_from"]: f for _, f in self.carried()}
        self.assertIn(before, carried)
        self.assertIn(window["id"], carried)
        self.assertEqual(carried[window["id"]]["cc"], "boss")
        self.assertIn(window["unread"], carried)
        for fields in (carried[before], carried[window["id"]]):
            self.assertFalse(store.wakes(store.fields_to_msg("1-0", fields), "boss"))
        self.assertEqual(store.collect_verdicts(self.r, self.new, sha=SHA_A)["exit_code"], 0)

    def test_roll_preserves_verdict_precedence_when_older_unread_verdict_replays(self):
        """Regression: stale unread verdict replayed after _open_successor must never flip quorum in either direction."""
        store.join_member(self.r, self.room, "worker1", role="worker")
        # Direction 1: older unread PASS (to boss) -> newer read CHANGES_NEEDED (to worker1)
        self.r.set(store.k_cursor(self.room, "boss"), "0-0")
        self.post("v1", SHA_A, "PASS", to="boss")
        self.post("v2", SHA_A, "PASS", to="boss")
        newer_cn = self.post("v1", SHA_A, "CHANGES_NEEDED", to="worker1")
        self.r.set(store.k_cursor(self.room, "worker1"), newer_cn)
        self.assertEqual(store.collect_verdicts(self.r, self.room, sha=SHA_A)["exit_code"], 1)
        self.assertEqual(store.roll_room(self.r, self.room, self.new, 3600)[0], "ok")
        after = store.collect_verdicts(self.r, self.new, sha=SHA_A)
        self.assertEqual(after["exit_code"], 1)
        self.assertEqual(next(r["status"] for r in after["rows"] if r["verifier"] == "v1"), "CHANGES_NEEDED")

        # Direction 2: older unread CHANGES_NEEDED (to worker1) -> newer read PASS (to boss)
        room2, new2 = "roll-rev-old", "roll-rev-new"
        store.join_member(self.r, room2, "boss", role="coordinator")
        store.join_member(self.r, room2, "worker1", role="worker")
        store.join_member(self.r, room2, "v1", role="verifier")
        self.r.set(store.k_cursor(room2, "worker1"), "0-0")
        self.r.xadd(store.k_stream(room2), store.make_fields("v1", "worker1", "fix", kind="verdict", sha=SHA_A, status="CHANGES_NEEDED"))
        newer_pass = self.r.xadd(store.k_stream(room2), store.make_fields("v1", "boss", "ok", kind="verdict", sha=SHA_A, status="PASS"))
        self.r.set(store.k_cursor(room2, "boss"), newer_pass)
        self.assertEqual(store.collect_verdicts(self.r, room2, sha=SHA_A)["exit_code"], 0)
        self.assertEqual(store.roll_room(self.r, room2, new2, 3600)[0], "ok")
        after2 = store.collect_verdicts(self.r, new2, sha=SHA_A)
        self.assertEqual(after2["exit_code"], 0)
        self.assertEqual(next(r["status"] for r in after2["rows"] if r["verifier"] == "v1"), "PASS")
        # A native verdict posted in new2 beats any carried verdict from room2.
        self.r.xadd(store.k_stream(new2), store.make_fields("v1", "worker1", "regressed", kind="verdict", sha=SHA_A, status="CHANGES_NEEDED"))
        self.assertEqual(store.collect_verdicts(self.r, new2, sha=SHA_A)["exit_code"], 1)

        # Two consecutive rolls (R1 -> R2 -> R3) with boss still unread on older PASS must stay exit 1 -> 1 -> 1
        third = "roll-third"
        self.assertEqual(store.roll_room(self.r, self.new, third, 3600)[0], "ok")
        after_two_rolls = store.collect_verdicts(self.r, third, sha=SHA_A)
        self.assertEqual(after_two_rolls["exit_code"], 1)
        self.assertEqual(next(r["status"] for r in after_two_rolls["rows"] if r["verifier"] == "v1"), "CHANGES_NEEDED")

        # And a native verdict posted in new2 (PASS) survives into a third room above older carried verdicts
        room3 = "roll-rev-third"
        self.r.xadd(store.k_stream(new2), store.make_fields("v1", "boss", "fixed again", kind="verdict", sha=SHA_A, status="PASS"))
        self.assertEqual(store.roll_room(self.r, new2, room3, 3600)[0], "ok")
        self.assertEqual(store.collect_verdicts(self.r, room3, sha=SHA_A)["exit_code"], 0)

    def test_a_member_who_had_not_read_a_verdict_is_still_woken_by_its_carried_copy(self):
        self.post("v1", SHA_A, "PASS", to="boss")
        store.roll_room(self.r, self.room, self.new, 3600)
        copies = [store.fields_to_msg(i, f) for i, f in self.carried()]
        self.assertEqual(sorted(store.wakes(m, "boss") for m in copies), [False, True])
        self.assertEqual(store.collect_verdicts(self.r, self.new, sha=SHA_A)["rows"][0]["status"], "PASS")

    def test_roll_without_verdicts_adds_none(self):
        self.post("boss", None, None, kind="msg", to="v1", body="hello")
        store.roll_room(self.r, self.room, self.new, 3600)
        self.assertEqual(self.carried(), [])

    def test_the_carried_lens_survives_the_roll(self):
        self.r.hset(store.k_member(self.room, "v1"), mapping={"lens": "pentester", "lens_needs_tools": "1"})
        self.post("v1", SHA_A, "PASS")
        store.roll_room(self.r, self.room, self.new, 3600)
        rows = store.collect_verdicts(self.r, self.new, sha=SHA_A)["rows"]
        self.assertEqual({row["verifier"]: row["lens"] for row in rows}, {"v1": "pentester", "v2": ""})


@unittest.skipIf(fakeredis is None or hive is None, "fakeredis/textual not installed")
class HiveVerifierTests(unittest.TestCase):
    def panel_state(self):
        st = make_state({"T": ("w1",)}, w1={"verified": "yes"})
        members = dict(st.members)
        for name in ("v1", "v2", "v3"):
            members[name] = {"role": "verifier", "track": "T", "state": "working", "present": True}
        members["l1"] = {"role": "verifier-lite", "track": "T", "state": "working", "present": True}
        st.members = members
        st.assign_colors()
        return st

    def test_verifiers_are_grouped_by_role_not_by_track(self):
        queen, tracks = hive.group_tracks(self.panel_state())
        self.assertEqual(queen, "boss")
        by_title = {t.title: t for t in tracks}
        self.assertEqual(by_title["T"].members, ("w1",))
        self.assertTrue(by_title["T"].counted)
        self.assertEqual(by_title["verifier"].members, ("v1", "v2", "v3"))
        self.assertFalse(by_title["verifier"].counted)
        self.assertEqual(by_title["verifier-lite"].members, ("l1",))

    def test_worker_track_counts_exclude_the_panel(self):
        st = self.panel_state()
        scene = hive.build(st, 118, 44)
        text = plain(scene, st)
        self.assertIn("1/1", text)
        self.assertNotIn("1/4", text)
        self.assertNotIn("1/5", text)

    def test_a_writerless_review_track_draws_without_dividing_by_zero(self):
        st = make_state({})
        st.members = {
            **st.members,
            **{n: {"role": "verifier", "track": "PR-42", "state": "working", "present": True} for n in ("v1", "v2", "v3")},
        }
        st.assign_colors()
        queen, tracks = hive.group_tracks(st)
        self.assertEqual([t.title for t in tracks], ["verifier"])
        self.assertFalse(any(t.counted for t in tracks))
        scene = hive.build(st, 118, 44)
        self.assertIsNotNone(scene)
        plain(scene, st)

    def test_a_retired_verified_verifier_stays_in_the_role_cell(self):
        st = self.panel_state()
        st.members = {**st.members, "v1": {**st.members["v1"], "state": "retired", "verified": "yes"}}
        _, tracks = hive.group_tracks(st)
        by_title = {t.title: t for t in tracks}
        self.assertIn("v1", by_title["verifier"].members)
        self.assertEqual(by_title["T"].members, ("w1",))


@unittest.skipIf(fakeredis is None or board is None, "fakeredis/textual not installed")
class BoardVerifierTests(unittest.TestCase):
    def test_runtime_text_shows_the_lens_and_degrades_with_width(self):
        info = {"model": "claude-opus-5-5", "harness": "claude", "lens": "pentester"}
        cases = [
            (60, "opus-5-5 · pentester (claude)"),
            (29, "opus-5-5 · pentester (claude)"),
            (28, "opus-5-5 · pentester"),
            (20, "opus-5-5 · pentester"),
            (19, "opus-5-5 (claude)"),
            (17, "opus-5-5 (claude)"),
            (16, "opus-5-5"),
            (5, "opus…"),
        ]
        for width, expected in cases:
            with self.subTest(width=width):
                self.assertEqual(board.runtime_text(info, width), expected)

    def test_runtime_text_is_unchanged_without_a_lens_and_handles_a_missing_model(self):
        self.assertEqual(board.runtime_text({"model": "claude-opus-5-5", "harness": "claude"}, 40), "opus-5-5 (claude)")
        self.assertEqual(board.runtime_text({"harness": "codex"}, 40), "codex")
        self.assertEqual(board.runtime_text({"harness": "codex", "lens": "state"}, 40), "state · codex")
        self.assertEqual(board.runtime_text({"lens": "state"}, 40), "state")
        self.assertEqual(board.runtime_text({}, 40), "-")

    def state_with(self, **info):
        st = board.BoardState("r")
        st.members = {"v1": {"role": "verifier", "state": "working", "present": True, **info}}
        st.loaded = True
        st.assign_colors()
        return st

    def test_detail_view_shows_the_lens_on_the_role_line(self):
        st = self.state_with(lens="pentester", model="claude-opus-5-5", harness="claude")
        rows = board.detail_view(st, 80, 1000.0).plain.split("\n")
        role = next(row for row in rows if row.startswith("role"))
        self.assertIn("verifier · pentester", role)
        plain_st = self.state_with()
        role = next(r for r in board.detail_view(plain_st, 80, 1000.0).plain.split("\n") if r.startswith("role"))
        self.assertTrue(role.rstrip().endswith("verifier"))

    def test_the_lens_does_not_change_the_card_or_detail_size(self):
        self.assertEqual(board.CARD_LINES, 4)
        self.assertEqual(board.DETAIL_ROWS, 11)
        st = self.state_with(lens="pentester", model="claude-opus-5-5", harness="claude", workspace="/x", conversation="c")
        shown = board.steady_detail(st, 80, 1000.0)
        self.assertLessEqual(len(shown.plain.split("\n")), board.DETAIL_ROWS)
        lines = board.card_lines(st, "v1", 40, False, 1000.0)
        self.assertEqual(len(lines), board.CARD_LINES)
        self.assertIn("pentester", "\n".join(line.plain for line in lines))

    def test_posts_keep_sha_and_status_and_verdicts_get_a_tag(self):
        fields = store.make_fields("v1", "boss", "all good", kind="verdict", sha=SHA_A, status="PASS")
        post = board.BoardState.make_post(1, "1700000000000-0", fields)
        self.assertEqual((post.kind, post.sha, post.status), ("verdict", SHA_A, "PASS"))
        plain_post = board.BoardState.make_post(2, "1700000000001-0", store.make_fields("v1", "boss", "hi"))
        self.assertEqual((plain_post.sha, plain_post.status), ("", ""))
        self.assertIn("verdict", board.KIND_TAGS)
        self.assertIn("verdict", board.kind_tag("verdict").plain)


if __name__ == "__main__":
    unittest.main()
