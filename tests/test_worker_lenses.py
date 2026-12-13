"""Tests for worker-side verifier lenses, failover seam, Claude lockdown, agy budget, and verdict promotion."""
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

import fakeredis

from thebees import config as thebees_config
from thebees import spawn, store, worker


def _fake_worker(
    r=None,
    *,
    agent="v1",
    room="room",
    coordinator="coord",
    seat=None,
    cfg=None,
    state_dir=None,
    workspace="/tmp/ws",
    claude_flags=None,
    model="sonnet",
    effort=None,
):
    w = worker.Worker.__new__(worker.Worker)
    w.r = r
    w.agent = agent
    w.room = room
    w.coordinator = coordinator
    w.seat = seat or {"kind": "claude"}
    w.cfg = cfg if cfg is not None else {}
    w.workspace = workspace
    w.claude_flags = list(claude_flags) if claude_flags is not None else list(thebees_config.DEFAULT_CLAUDE_FLAGS)
    w.model = model
    w.effort = effort
    w.url = "redis://localhost:6379/0"
    w.harness = w.seat.get("kind", "claude")
    w.key = "seat"
    w.turn_started_at = None
    w.block_keys = ()
    w.block_cleared_before = 0.0
    w.resumed_session = False
    w.compact_tokens = 0
    w.idle_compact_tokens = 0
    w.idle_compact_seconds = 0
    w.failover_tried = None
    w.wake_omitted = None
    if state_dir is not None:
        w.state_dir = state_dir
    return w


class LensPromptAndMigrationTest(unittest.TestCase):
    def test_system_prompt_appends_lens_after_template_expansion_and_ignores_redis_lens(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="claude", model="sonnet")
        secret_file = os.path.join(tmp, "secret.txt")
        with open(secret_file, "w", encoding="utf-8") as f:
            f.write("DO NOT READ THIS")
        # Even if Redis `lens` looks like a path, system_prompt must NEVER open it.
        r.hset(store.k_member("room", "v1"), "lens", secret_file)

        state_dir = os.path.join(tmp, "state", "room")
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, "v1.lens"), "w", encoding="utf-8") as f:
            f.write("Check {REPLY} and {BODY_GUIDE} literally.")

        w = _fake_worker(r, state_dir=state_dir)
        prompt = w.system_prompt()
        self.assertIn("Check {REPLY} and {BODY_GUIDE} literally.", prompt)
        self.assertNotIn("DO NOT READ THIS", prompt)

    def test_system_prompt_without_state_dir_works_for_worker_new(self):
        w = _fake_worker(r=None, state_dir=None)
        w.role = "worker"
        prompt = w.system_prompt()
        self.assertIn("Pass the body on stdin.", prompt)

    def test_stdout_system_prompt_and_render_omit_thebees_send(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")
        w = _fake_worker(r, seat={"kind": "agy", "writes": False})
        sys_prompt = w.system_prompt()
        self.assertNotIn("thebees send", sys_prompt)
        self.assertNotIn("Pass the body on stdin", sys_prompt)
        self.assertIn("VERDICT: PASS <sha-or-plan-id>", sys_prompt)
        self.assertIn("NO_REPLY", sys_prompt)
        rendered = w.render([{"id": "1-0", "from": "coord", "to": "v1", "kind": "msg", "topic": "", "body": "hi"}])
        self.assertNotIn("Reply on the board:", rendered)

    def test_own_state_names_and_migrate_state_dir_moves_lens(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        old_dir = os.path.join(tmp, "room1")
        os.makedirs(old_dir, exist_ok=True)
        with open(os.path.join(old_dir, "v1.lens"), "w", encoding="utf-8") as f:
            f.write("pentester lens")

        w = _fake_worker(state_dir=old_dir, room="room1")
        self.assertIn("v1.lens", w._own_state_names())

        with mock.patch.object(worker.store, "state_root", return_value=tmp):
            w._migrate_state_dir("room2")

        new_lens = os.path.join(tmp, "room2", "v1.lens")
        self.assertTrue(os.path.exists(new_lens))
        self.assertFalse(os.path.exists(os.path.join(old_dir, "v1.lens")))
        with open(new_lens, encoding="utf-8") as f:
            self.assertEqual(f.read(), "pentester lens")


class FailoverLensSeamTest(unittest.TestCase):
    def test_failover_preserves_lens_needs_tools_and_no_snapshot(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="claude", model="sonnet")
        r.hset(
            store.k_member("room", "v1"),
            mapping={
                "auto_seat": "1",
                "lens": "user:custom",
                "lens_needs_tools": "1",
                "no_snapshot": "1",
            },
        )
        w = _fake_worker(r)
        captured = {}

        def fake_failover(cfg, spawn_args, redis_conn, now, harness):
            captured["args"] = spawn_args
            return None, None

        with mock.patch.object(spawn, "failover_pick_and_join", side_effect=fake_failover):
            result = w.attempt_failover([])

        self.assertFalse(result)
        args = captured["args"]
        self.assertIsNone(args.lens)
        self.assertEqual(args.lens_label, "user:custom")
        self.assertTrue(args.lens_needs_tools)
        self.assertTrue(args.no_snapshot)


class ClaudeLockdownTest(unittest.TestCase):
    def test_claude_verifier_strips_write_and_gh_tools_across_forms(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="claude", model="sonnet")
        cases = [
            (["--allowedTools", "Edit", "Write", "Read", "Bash(gh:*)", "Bash(thebees:*)", "--verbose"], ["Read", "Bash(thebees:*)"]),
            (["--allowedTools", "Edit,Write,Read,Bash(gh:*)", "--verbose"], ["Read"]),
            (["--allowedTools=Edit,Write,Read,Bash(gh:*)"], ["--allowedTools=Read"]),
            (["--allowedTools", "Edit", "Write", "Bash(gh:*)", "--verbose"], []),
            (["--allowedTools=Edit,Write,Bash(gh:*)"], []),
        ]
        for flags, expected_kept in cases:
            with self.subTest(flags=flags):
                w = _fake_worker(r, cfg={}, claude_flags=flags)
                argv, _, _ = worker.claude_seat(w, "hi", "")
                for forbidden in ("Edit", "Write", "Bash(gh:*)"):
                    # Must not appear in --allowedTools values.
                    for idx, tok in enumerate(argv):
                        if tok.startswith("--allowedTools="):
                            self.assertNotIn(forbidden, tok.split("=", 1)[1].split(","))
                        elif tok == "--allowedTools":
                            j = idx + 1
                            while j < len(argv) and not argv[j].startswith("-"):
                                self.assertNotIn(forbidden, argv[j].split(","))
                                j += 1
                if not expected_kept:
                    self.assertNotIn("--allowedTools", argv)
                    self.assertFalse(any(a.startswith("--allowedTools=") for a in argv))
                else:
                    for item in expected_kept:
                        self.assertTrue(any(item in a for a in argv), argv)
                self.assertIn("--disallowedTools", argv)
                dis_idx = argv.index("--disallowedTools")
                self.assertEqual(argv[dis_idx + 1 : dis_idx + 4], ["Edit", "Write", "Bash(gh:*)"])

    def test_claude_verifier_works_without_config_yaml_and_avoids_duplicate_disallowed(self):
        w = _fake_worker(
            r=None,
            cfg=None,
            claude_flags=["--allowedTools", "Edit", "--disallowedTools", "Edit", "Write", "Bash(gh:*)"],
        )
        w.role = "verifier-lite"
        argv, _, _ = worker.claude_seat(w, "hi", "")
        self.assertNotIn("--allowedTools", argv)
        self.assertEqual(argv.count("--disallowedTools"), 1)


class VerdictParserAndPromotionTest(unittest.TestCase):
    def test_verdict_parser_strict_rules(self):
        self.assertEqual(worker.parse_verdict_line("Looks good.\nVERDICT: PASS abc1234"), ("PASS", "abc1234"))
        self.assertEqual(worker.parse_verdict_line("Issues.\n**VERDICT: CHANGES_NEEDED plan-0123456789ab**"), ("CHANGES_NEEDED", "plan-0123456789ab"))
        self.assertEqual(worker.parse_verdict_line("Done.\n`VERDICT: PASS deadbeef`"), ("PASS", "deadbeef"))
        # Fenced blocks ignored
        fenced = "Review:\n```\nVERDICT: PASS abc1234\n```\n"
        self.assertIsNone(worker.parse_verdict_line(fenced))
        tilde_fenced = "Review:\n~~~\nVERDICT: PASS abc1234\n~~~\n"
        self.assertIsNone(worker.parse_verdict_line(tilde_fenced))
        # Trailing punctuation rejected
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234."))
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234,"))
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234)"))
        # Non-final line rejected
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234\nOne more note."))

    def _run_wake_with_reply(self, r, w, msgs, reply_text):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        w.state_dir = tmp
        w.follow_move = lambda: False
        w.any_wakes = lambda m: True
        w.render = lambda m: "prompt"
        w.stream_head = lambda: "0-0"
        w.set_state = lambda *a, **kw: None
        w.start_quota_refresh = lambda: None
        w.pause_quota_refresh = lambda: None
        w.heartbeat = lambda stop: None
        w.fatal = lambda res: None
        w.record_turn = lambda out, res, save=True: {"session": "s1", "text": reply_text}
        w.posted_since = lambda head, skip_carried=False: False
        w.clear_failover_note = lambda: None
        w.run_seat = lambda prompt, **kw: types.SimpleNamespace(returncode=0, stdout=reply_text, stderr="")
        w.wake(msgs)
        return r.xrange(store.k_stream(w.room), "-", "+")

    def test_agy_verdict_changes_needed_cc_delivery_and_ping_pong_guard(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "coord", role="coordinator")
        store.join_member(r, "room", "w1", role="worker")
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")
        store.join_member(r, "room", "v2", role="verifier", harness="claude", model="sonnet")
        store.join_member(r, "room", "bystander", role="worker")

        w = _fake_worker(r, agent="v1", coordinator="coord", seat={"kind": "agy", "writes": False})
        msgs = [
            {"id": "1-0", "from": "bystander", "to": "v1", "kind": "fyi", "body": "fyi note"},
            {"id": "2-0", "from": "bystander", "to": "coord,v1", "cc": "v1", "kind": "msg", "body": "cc note"},
            {"id": "3-0", "from": "w1", "to": "v1", "kind": "msg", "body": "check abc1234"},
            {"id": "4-0", "from": "v2", "to": "v1", "kind": "msg", "body": "peer question"},
        ]
        entries = self._run_wake_with_reply(r, w, msgs, "Found bug.\nVERDICT: CHANGES_NEEDED abc1234")
        self.assertEqual(len(entries), 1)
        _, fields = entries[0]
        self.assertEqual(fields["kind"], store.VERDICT)
        self.assertEqual(fields["status"], "CHANGES_NEEDED")
        self.assertEqual(fields["sha"], "abc1234")
        self.assertEqual(fields["auto"], "1")
        self.assertEqual(fields["to"], "w1,coord,v2")
        self.assertEqual(fields["cc"], "coord,v2")
        self.assertNotIn("bystander", fields["to"])

        # Peer verifier waking on that auto-generated verdict must NOT loop (auto_kind -> ECHO).
        w2 = _fake_worker(r, agent="v2", coordinator="coord", seat={"kind": "agy", "writes": False})
        verdict_msg = dict(fields, id=entries[0][0])
        entries2 = self._run_wake_with_reply(r, w2, [verdict_msg], "VERDICT: PASS abc1234")
        self.assertEqual(len(entries2), 2)
        _, fields2 = entries2[1]
        self.assertEqual(fields2["kind"], worker.ECHO)
        self.assertEqual(fields2["auto"], "1")

    def test_agy_verdict_pass_addresses_coordinator_and_ccs_waking_senders(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "coord", role="coordinator")
        store.join_member(r, "room", "w1", role="worker")
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")

        w = _fake_worker(r, agent="v1", coordinator="coord", seat={"kind": "agy", "writes": False})
        msgs = [{"id": "1-0", "from": "w1", "to": "v1", "kind": "msg", "body": "check abc1234"}]
        entries = self._run_wake_with_reply(r, w, msgs, "LGTM.\nVERDICT: PASS abc1234")
        _, fields = entries[0]
        self.assertEqual(fields["kind"], store.VERDICT)
        self.assertEqual(fields["status"], "PASS")
        self.assertEqual(fields["to"], "coord,w1")
        self.assertEqual(fields["cc"], "w1")

    def test_codex_sandboxed_auto_reply_promotes_verdict_and_role_guide_has_fallback(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "coord", role="coordinator")
        store.join_member(r, "room", "w1", role="worker")
        store.join_member(r, "room", "v1", role="verifier", harness="codex", model="gpt-5")

        w = _fake_worker(r, agent="v1", coordinator="coord", seat={"kind": "codex"})
        guide = w.role_guide()
        self.assertIn("sandbox restrictions", guide)
        self.assertIn("VERDICT: PASS <sha-or-plan-id>", guide)

        msgs = [{"id": "1-0", "from": "w1", "to": "v1", "kind": "msg", "body": "check plan-1234567890ab"}]
        entries = self._run_wake_with_reply(r, w, msgs, "Looks solid.\nVERDICT: PASS plan-1234567890ab")
        _, fields = entries[0]
        self.assertEqual(fields["kind"], store.VERDICT)
        self.assertEqual(fields["sha"], "plan-1234567890ab")
        self.assertEqual(fields["status"], "PASS")


class AgyBudgetAndNoSnapshotTest(unittest.TestCase):
    def test_no_snapshot_skips_workspace_snapshot_and_uses_plan_note(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")
        r.hset(store.k_member("room", "v1"), "no_snapshot", "1")
        w = _fake_worker(r, agent="v1", seat={"kind": "agy", "writes": False})
        with mock.patch.object(worker, "workspace_snapshot", side_effect=AssertionError("must not snapshot")):
            argv, _, _ = worker.agy_seat(w, "review plan", "")
        body = argv[-1][len("--print="):]
        self.assertIn(worker.AGY_PLAN_NOTE, body)
        self.assertNotIn("workspace snapshot at the end", body)

    def test_agy_budget_truncates_below_argv_limit_in_both_modes(self):
        huge = ("中" * 60_000) + ("x" * 60_000)
        for writes in (False, True):
            with self.subTest(writes=writes):
                w = _fake_worker(r=None, seat={"kind": "agy", "writes": writes}, workspace=None)
                argv, _, _ = worker.agy_seat(w, huge, "")
                arg = argv[-1]
                self.assertTrue(arg.startswith("--print="))
                self.assertLessEqual(len(arg.encode("utf-8")), worker.AGY_ARGV_LIMIT)
                self.assertIn("[truncated to fit agy argv limit]", arg)

    def test_render_budgets_riding_posts_for_agy(self):
        w = _fake_worker(r=None, seat={"kind": "agy", "writes": False})
        w.role = "verifier"
        riding = [
            {"id": f"{i}-0", "from": "other", "to": "all", "kind": "fyi", "topic": "", "body": "y" * 25_000}
            for i in range(1, 5)
        ]
        waking = [{"id": "5-0", "from": "coord", "to": "v1", "kind": "msg", "topic": "", "body": "wake-target"}]
        rendered = w.render([*riding, *waking])
        self.assertIn("wake-target", rendered)
        self.assertIn("omitted to fit agy prompt budget", rendered)
        self.assertLess(len(rendered.encode("utf-8")), worker.AGY_ARGV_LIMIT)


if __name__ == "__main__":
    unittest.main()
