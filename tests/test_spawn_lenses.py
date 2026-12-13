"""Tests for Milestone 2 Track 5: spawn --lens, headroom --pick --lens, and CLI verdicts/lenses/panel-check."""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import tempfile
import types
import unittest
from unittest import mock

try:
    import fakeredis
except ImportError:  # pragma: no cover
    fakeredis = None

from thebees import cli, headroom, local, spawn, store
from thebees import config as thebees_config

SHA_1 = "a" * 40
SHA_2 = "b" * 40


def _base_cfg(*, with_agy=True, with_local_toolless=False):
    seats = {
        "claude-a": {"kind": "claude", "pool": "acct-a"},
        "codex": {"kind": "codex", "pool": "codex"},
    }
    models = [
        {"model": "claude-opus-5-5", "index": 58, "seats": ["claude-a"]},
        {"model": "gpt-6-astra", "index": 58, "seats": ["codex"]},
    ]
    if with_agy:
        seats["agy"] = {"kind": "agy", "pool": "agy"}
        models.append({"model": "gemini-4-neon-high", "index": 58, "seats": ["agy"]})
    if with_local_toolless:
        seats["local-notools"] = {
            "kind": "omp",
            "local": True,
            "profile": "local",
            "pool": "local-nt",
            "capacity": 2,
            "tools": False,
        }
        seats["local-tools"] = {
            "kind": "omp",
            "local": True,
            "profile": "local",
            "pool": "local-t",
            "capacity": 2,
            "tools": True,
        }
        models.append({"model": "local/model-a", "index": 58, "seats": ["local-notools", "local-tools"]})
    return {
        "seats": seats,
        "models": models,
        "roles": {
            "worker": {"min": 41, "max": 58},
            "verifier-lite": {"min": 56, "max": 58, "writes": False},
            "verifier": {"min": 56, "max": 58, "writes": False},
        },
        "picker": None,
        "headroom": None,
        "unknown_score": 0.0,
        "spread_penalty": 10.0,
        "vendor_penalty": 5.0,
        "verifier_vendor_penalty": 40.0,
        "panel_vendor_penalty": 40.0,
        "pareto_weight": 0.0,
        "pareto_margin": 5.0,
        "local": {"roles": [], "hours": [], "days": frozenset(), "below": None},
    }


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class SpawnLensesTest(unittest.TestCase):
    def setUp(self):
        self.r = fakeredis.FakeStrictRedis(decode_responses=True)
        self.room = "lens-room"
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        for var in ("THEBEES_AGENT", "SWARM_AGENT"):
            prev_agent = os.environ.pop(var, None)
            if prev_agent is not None:
                self.addCleanup(os.environ.__setitem__, var, prev_agent)

    def _run_cli(self, argv, cfg=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        patches = [
            mock.patch.object(store, "connect", return_value=self.r),
            mock.patch.object(store, "state_root", return_value=self.tmpdir.name),
            mock.patch.object(spawn, "sandboxed", return_value=False),
            mock.patch.object(spawn, "start_worker", return_value=(4242, "/tmp/w.log")),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ]
        if cfg is not None:
            patches.append(mock.patch.object(thebees_config, "load", return_value=cfg))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_panel_vendor_spread_across_three_verifiers(self):
        cfg = _base_cfg(with_agy=True)
        scores = {"claude-a": 90.0, "codex": 80.0, "agy": 70.0}

        # Track writer is on claude-a (anthropic); coordinator and agy writer must not pollute panel_vendors.
        store.join_member(self.r, self.room, "coordinator", role="coordinator", harness="claude-a", model="claude-opus-5-5")
        store.join_member(self.r, self.room, "w1", role="worker", track="T1", harness="claude-a", model="claude-opus-5-5")
        self.r.hset(store.k_member(self.room, "w1"), "state", "working")
        store.join_member(self.r, self.room, "w2", role="worker", track="T1", harness="agy", model="gemini-4-neon-high")
        self.r.hset(store.k_member(self.room, "w2"), "state", "working")

        # v1 (tool-less lens) picks codex or agy because anthropic is docked by track_vendors.
        args1 = types.SimpleNamespace(
            room=self.room, agent="v1", role="verifier", track="T1",
            harness=None, model=None, effort=None, lens_needs_tools=False,
        )
        pick1 = spawn.pick_auto(cfg, args1, self.r, datetime.datetime.now(), None, scores)
        self.assertEqual(pick1["harness"], "codex")

        store.join_member(self.r, self.room, "v1", role="verifier", track="T1", harness="codex", model="gpt-6-astra")

        # v2 sees codex in panel_vendors and anthropic in track_vendors -> picks agy.
        args2 = types.SimpleNamespace(
            room=self.room, agent="v2", role="verifier", track="T1",
            harness=None, model=None, effort=None, lens_needs_tools=False,
        )
        pick2 = spawn.pick_auto(cfg, args2, self.r, datetime.datetime.now(), None, scores)
        self.assertEqual(pick2["harness"], "agy")

        store.join_member(self.r, self.room, "v2", role="verifier", track="T1", harness="agy", model="gemini-4-neon-high")

        # Check room_load.panel_vendors excludes coordinator and w2 (worker on agy), includes v1 and v2.
        load = spawn.room_load(self.r, cfg, self.room, "v3", track="T1")
        self.assertEqual(load.panel_vendors, {"openai": {"codex": 1}, "google": {"agy": 1}})
        self.assertEqual(load.track_vendors, {"anthropic"})

        # Different track does not see T1's panel_vendors.
        load_other = spawn.room_load(self.r, cfg, self.room, "v3", track="T2")
        self.assertEqual(load_other.panel_vendors, {})

    def test_spawn_lens_without_explicit_role_defaults_to_verifier_and_rejects_writer_role(self):
        # Even with no config.yaml (empty roles), --lens pentester --harness codex picks verifier.
        empty_cfg = {
            "seats": {"codex": {"kind": "codex", "pool": "codex"}},
            "models": [{"model": "gpt-6-astra", "index": 58, "seats": ["codex"]}],
            "roles": {},
            "picker": None,
            "headroom": None,
            "local": {"roles": [], "hours": [], "days": frozenset(), "below": None},
        }
        code, out, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v1", "--lens", "pentester", "--harness", "codex"],
            cfg=empty_cfg,
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["lens"], "pentester")
        member = self.r.hgetall(store.k_member(self.room, "v1"))
        self.assertEqual(member["role"], "verifier")
        self.assertEqual(member["lens"], "pentester")
        self.assertEqual(member["lens_needs_tools"], "1")

        # --role worker --lens grounder exits 2
        cfg = _base_cfg()
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v2", "--role", "worker", "--lens", "grounder", "--harness", "codex"],
            cfg=cfg,
        )
        self.assertEqual(code, 2)
        self.assertIn("writing role", err)

        # --role verifier-lite --lens pentester promotes to verifier with stderr notice
        code, out, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v3", "--role", "verifier-lite", "--lens", "pentester", "--harness", "codex"],
            cfg=cfg,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("promoted from 'verifier-lite'", err)
        self.assertEqual(self.r.hget(store.k_member(self.room, "v3"), "role"), "verifier")

        # --lens chaos promotes verifier-lite to verifier and requires tools; --lens deslop defaults to verifier-lite and requires tools
        code, out, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v-chaos", "--role", "verifier-lite", "--lens", "chaos", "--harness", "codex"],
            cfg=cfg,
        )
        self.assertEqual(code, 0, err)
        self.assertIn("promoted from 'verifier-lite'", err)
        self.assertEqual(self.r.hget(store.k_member(self.room, "v-chaos"), "role"), "verifier")
        self.assertEqual(self.r.hget(store.k_member(self.room, "v-chaos"), "lens_needs_tools"), "1")

        code, out, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v-deslop", "--lens", "deslop", "--harness", "codex"],
            cfg=cfg,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(self.r.hget(store.k_member(self.room, "v-deslop"), "role"), "verifier-lite")
        self.assertEqual(self.r.hget(store.k_member(self.room, "v-deslop"), "lens_needs_tools"), "1")

        for tool_lens in ("deslop", "chaos"):
            code, _, err = self._run_cli(
                ["--room", self.room, "spawn", "--as", f"bad-{tool_lens}", "--lens", tool_lens, "--harness", "agy"],
                cfg=cfg,
            )
            self.assertEqual(code, 2)
            self.assertIn("no filesystem/shell tools", err)

        # Invalid lens exits 2
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v4", "--lens", "pentester.md", "--harness", "codex"],
            cfg=cfg,
        )
        self.assertEqual(code, 2)
        self.assertIn("pentester.md", err)

    def test_manual_respawn_preserves_verifier_role_lens_and_needs_tools(self):
        cfg = _base_cfg()
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v1", "--lens", "pentester", "--no-snapshot", "--harness", "codex"],
            cfg=cfg,
        )
        self.assertEqual(code, 0, err)
        lens_file = os.path.join(self.tmpdir.name, self.room, "v1.lens")
        self.assertTrue(os.path.isfile(lens_file))
        with open(lens_file, encoding="utf-8") as handle:
            original_lens_content = handle.read()

        # Respawn without --role/--lens/--no-snapshot preserves all three and keeps .lens intact.
        code, out, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v1", "--harness", "claude-a"],
            cfg=cfg,
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["lens"], "pentester")
        member = self.r.hgetall(store.k_member(self.room, "v1"))
        self.assertEqual(member["role"], "verifier")
        self.assertEqual(member["lens"], "pentester")
        self.assertEqual(member["lens_needs_tools"], "1")
        self.assertEqual(member["no_snapshot"], "1")
        with open(lens_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), original_lens_content)

        # Respawn with --role worker on an existing lensed member exits 2 and does not clobber .lens.
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v1", "--role", "worker", "--harness", "claude-a"],
            cfg=cfg,
        )
        self.assertEqual(code, 2)
        with open(lens_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), original_lens_content)

        # Failed spawn (explicit tool-less agy with inherited needs_tools=True) exits 2 and does not clobber .lens.
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v1", "--harness", "agy"],
            cfg=cfg,
        )
        self.assertEqual(code, 2)
        with open(lens_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), original_lens_content)

        # Switching to a needs_tools=False lens clears stale lens_needs_tools="1" in Redis.
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v1", "--lens", "simplifier", "--harness", "agy"],
            cfg=cfg,
        )
        self.assertEqual(code, 0, err)
        member = self.r.hgetall(store.k_member(self.room, "v1"))
        self.assertEqual(member["lens"], "simplifier")
        self.assertNotIn("lens_needs_tools", member)

    def test_needs_tools_excludes_toolless_agy_and_rejects_explicit_pin(self):
        cfg = _base_cfg(with_agy=True)
        # headroom.seats_in_band skips agy when needs_tools=True
        self.assertNotIn("agy", headroom.seats_in_band(cfg, "verifier", needs_tools=True))
        self.assertIn("agy", headroom.seats_in_band(cfg, "verifier", needs_tools=False))

        # pick_auto skips agy even when agy has highest score
        scores = {"agy": 99.0, "codex": 50.0, "claude-a": 40.0}
        args = types.SimpleNamespace(
            room=self.room, agent="v1", role="verifier", track=None,
            harness=None, model=None, effort=None, lens_needs_tools=True,
        )
        chosen = spawn.pick_auto(cfg, args, self.r, datetime.datetime.now(), None, scores)
        self.assertNotEqual(chosen["harness"], "agy")

        # Explicit --harness agy with --lens grounder exits 2
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v2", "--lens", "grounder", "--harness", "agy"],
            cfg=cfg,
        )
        self.assertEqual(code, 2)
        self.assertIn("no filesystem/shell tools", err)

        # agy with tools: true IS allowed
        cfg["seats"]["agy"]["tools"] = True
        code, _, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v2", "--lens", "grounder", "--harness", "agy"],
            cfg=cfg,
        )
        self.assertEqual(code, 0, err)

    def test_needs_tools_local_only_and_failover_pre_resolved_lens(self):
        cfg = _base_cfg(with_agy=True, with_local_toolless=True)
        local.set_mode(self.r, self.room, "only")
        rows = [
            {"seat": "local-notools", "pool": "local-nt", "capacity": 2, "used": 0, "free": 2,
             "up": True, "reason": "", "score": 100.0, "models": ["local/model-a"]},
            {"seat": "local-tools", "pool": "local-t", "capacity": 2, "used": 0, "free": 2,
             "up": True, "reason": "", "score": 50.0, "models": ["local/model-a"]},
        ]
        args_only = types.SimpleNamespace(
            room=self.room, agent="v1", role="verifier", track=None,
            harness=None, model=None, effort=None, lens_needs_tools=True,
        )
        with mock.patch.object(local, "status", return_value=rows):
            picked = spawn.pick_seat(cfg, args_only, self.r, mode="only")
        self.assertEqual(picked["harness"], "local-tools")

        # Failover preserves pre-resolved display label "user:custom", needs_tools, and no_snapshot
        # without ever calling lenses.resolve_lens().
        local.set_mode(self.r, self.room, "off")
        store.join_member(self.r, self.room, "v-fo", role="verifier", harness="claude-a", model="claude-opus-5-5")
        self.r.hset(
            store.k_member(self.room, "v-fo"),
            mapping={"lens": "user:custom", "lens_needs_tools": "1", "no_snapshot": "1"},
        )
        fo_args = types.SimpleNamespace(
            room=self.room, agent="v-fo", role="verifier", track=None,
            harness=None, model=None, effort=None, group=None, workspace=".",
            lens=None, lens_label="user:custom", lens_needs_tools=True, no_snapshot=True,
        )
        with mock.patch.object(spawn, "headroom", return_value={"agy": 99.0, "codex": 60.0, "claude-a": 10.0}):
            with mock.patch("thebees.lenses.resolve_lens", side_effect=AssertionError("must not resolve display labels")):
                new_seat, _ = spawn.failover_pick_and_join(cfg, fo_args, self.r, datetime.datetime.now(), "claude-a")
        self.assertIsNotNone(new_seat)
        self.assertEqual(new_seat["harness"], "codex")
        member = self.r.hgetall(store.k_member(self.room, "v-fo"))
        self.assertEqual(member["lens"], "user:custom")
        self.assertEqual(member["lens_needs_tools"], "1")
        self.assertEqual(member["no_snapshot"], "1")


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class VerdictsAndHeadroomCliTest(unittest.TestCase):
    def setUp(self):
        self.r = fakeredis.FakeStrictRedis(decode_responses=True)
        self.room = "v-room"
        for var in ("THEBEES_AGENT", "SWARM_AGENT"):
            prev_agent = os.environ.pop(var, None)
            if prev_agent is not None:
                self.addCleanup(os.environ.__setitem__, var, prev_agent)

    def _run_cli(self, argv, *, cfg=None, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        patches = [
            mock.patch.object(store, "connect", return_value=self.r),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ]
        if cfg is not None:
            patches.append(mock.patch.object(thebees_config, "load", return_value=cfg))
        if env is not None:
            patches.append(mock.patch.dict(os.environ, env, clear=False))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_crashed_gone_verifier_keeps_verdicts_pending(self):
        cfg = _base_cfg()
        store.join_member(self.r, self.room, "v1", role="verifier", harness="claude-a", model="claude-opus-5-5")
        self.r.hset(store.k_member(self.room, "v1"), "lens", "executor")
        store.join_member(self.r, self.room, "v2", role="verifier", harness="codex", model="gpt-6-astra")
        self.r.hset(store.k_member(self.room, "v2"), "lens", "pentester")
        self.r.xadd(
            store.k_stream(self.room),
            store.make_fields("v1", "coordinator", "ok", kind="verdict", sha=SHA_1, status="PASS"),
        )
        # Unkeyed verdict post should appear in WARNINGS
        self.r.xadd(
            store.k_stream(self.room),
            store.make_fields("v1", "coordinator", "loose verdict", kind="verdict"),
        )
        # Expire v2's presence -> GONE, exit 10
        self.r.delete(store.k_presence(self.room, "v2"))
        code, out, err = self._run_cli(["--room", self.room, "verdicts", "--sha", SHA_1], cfg=cfg)
        self.assertEqual(code, 10)
        self.assertIn("GONE", out)
        self.assertIn("WARNINGS:", err)

        # Retiring v2 removes it from quorum -> exit 0
        self.r.hset(store.k_member(self.room, "v2"), "state", "retired")
        code, out, err = self._run_cli(["--room", self.room, "verdicts", "--sha", SHA_1], cfg=cfg)
        self.assertEqual(code, 0)

        # Archive still shows retired verifiers' verdicts
        aid = f"{self.room}:12345"
        self.r.rename(store.k_stream(self.room), store.archive_stream(aid))
        self.r.hset(
            store.archive_member(aid, "v1"),
            mapping={"role": "verifier", "lens": "executor", "state": "retired"},
        )
        self.r.hset(
            store.archive_member(aid, "v2"),
            mapping={"role": "verifier", "lens": "pentester", "state": "retired"},
        )
        code, out, _ = self._run_cli(["verdicts", "--archive", aid, "--sha", SHA_1, "--json"], cfg=cfg)
        self.assertEqual(code, 10)
        data = json.loads(out)
        self.assertEqual(len(data["rows"]), 2)

    def test_verdicts_multi_round_sha1_to_sha2_and_bidirectional_prefix_match(self):
        cfg = _base_cfg()
        store.join_member(self.r, self.room, "v1", role="verifier", harness="claude-a", model="claude-opus-5-5")
        store.join_member(self.r, self.room, "v2", role="verifier", harness="codex", model="gpt-6-astra")
        self.r.xadd(
            store.k_stream(self.room),
            store.make_fields("v1", "coordinator", "fix", kind="verdict", sha=SHA_1[:7], status="CHANGES_NEEDED"),
        )
        self.r.xadd(
            store.k_stream(self.room),
            store.make_fields("v1", "coordinator", "ok", kind="verdict", sha=SHA_2[:7], status="PASS"),
        )
        self.r.xadd(
            store.k_stream(self.room),
            store.make_fields("v2", "coordinator", "ok", kind="verdict", sha=SHA_2, status="PASS"),
        )
        code_sha, _, _ = self._run_cli(["--room", self.room, "verdicts", "--sha", SHA_2[:10]], cfg=cfg)
        self.assertEqual(code_sha, 0)
        code_all, _, _ = self._run_cli(["--room", self.room, "verdicts"], cfg=cfg)
        self.assertEqual(code_all, 0)

    def test_verify_warns_only_on_newest_changes_needed(self):
        cfg = _base_cfg()
        store.join_member(self.r, self.room, "w1", role="worker", track="T1")
        store.join_member(self.r, self.room, "v1", role="verifier", track="T1")
        self.r.xadd(
            store.k_stream(self.room),
            store.make_fields("v1", "w1", "bad", kind="verdict", sha=SHA_1[:7], status="CHANGES_NEEDED"),
        )
        code, _, err = self._run_cli(["--room", self.room, "verify", "w1"], cfg=cfg)
        self.assertEqual(code, 0)
        self.assertIn("CHANGES_NEEDED", err)

        # Superseded by PASS on sha2 -> no warning
        self.r.xadd(
            store.k_stream(self.room),
            store.make_fields("v1", "w1", "good", kind="verdict", sha=SHA_2[:7], status="PASS"),
        )
        code, _, err = self._run_cli(["--room", self.room, "verify", "w1"], cfg=cfg)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_redis_free_lenses_and_panel_check_dispatch(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            plan_path = os.path.join(tmpdir, "plan.md")
            with open(plan_path, "w", encoding="utf-8") as handle:
                handle.write("# Plan\nUpdate `src/thebees/cli.py`.\n")
            with mock.patch.object(store, "connect", side_effect=AssertionError("must not connect to Redis")):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code_lenses = cli.main(["lenses", "--json"])
                self.assertEqual(code_lenses, 0, stderr.getvalue())
                self.assertTrue(any(r["name"] == "pentester" for r in json.loads(stdout.getvalue())))

                stdout2, stderr2 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout2), contextlib.redirect_stderr(stderr2):
                    code_panel = cli.main(["panel-check", "--plan", plan_path, "--workspace", tmpdir, "--json"])
                self.assertEqual(code_panel, 0, stderr2.getvalue())
                panel_data = json.loads(stdout2.getvalue())
                self.assertTrue(panel_data["target"].startswith("plan-"))

    def test_headroom_pick_lens_with_and_without_redis(self):
        cfg = _base_cfg(with_agy=True)

        # Offline with implicit $THEBEES_ROOM degraded gracefully
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(thebees_config, "load", return_value=cfg), \
             mock.patch.object(store, "connect", side_effect=ConnectionError("redis down")), \
             mock.patch.object(spawn, "headroom", return_value={"agy": 99.0, "codex": 50.0, "claude-a": 40.0}), \
             mock.patch.dict(os.environ, {"THEBEES_ROOM": "implicit-room"}, clear=False), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(["headroom", "--pick", "verifier-lite", "--lens", "pentester"])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("promoted from 'verifier-lite'", stderr.getvalue())
        self.assertNotEqual(json.loads(stdout.getvalue())["harness"], "agy")

        # Explicit --room with unreachable Redis exits 3
        stderr_explicit = io.StringIO()
        with mock.patch.object(thebees_config, "load", return_value=cfg), \
             mock.patch.object(store, "connect", side_effect=ConnectionError("redis down")), \
             contextlib.redirect_stderr(stderr_explicit):
            code = cli.main(["--room", self.room, "headroom", "--pick", "verifier", "--lens", "simplifier"])
        self.assertEqual(code, 3)

        # Writing role with --lens exits 2
        stderr_writer = io.StringIO()
        with mock.patch.object(thebees_config, "load", return_value=cfg), \
             contextlib.redirect_stderr(stderr_writer):
            code = cli.main(["headroom", "--pick", "worker", "--lens", "grounder"])
        self.assertEqual(code, 2)

        # Follows store.moved_to() when --room is rolled
        new_room = f"{self.room}-2"
        self.r.set(store.k_moved(self.room), new_room)
        store.join_member(self.r, new_room, "v1", role="verifier", track="T1", harness="codex", model="gpt-6-astra")
        with mock.patch.object(spawn, "headroom", return_value={"agy": 70.0, "codex": 90.0, "claude-a": 60.0}):
            code, out, err = self._run_cli(
                ["--room", self.room, "headroom", "--pick", "verifier", "--track", "T1", "--lens", "simplifier"],
                cfg=cfg,
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["harness"], "agy")

    def test_lens_promotion_rejects_verifier_configured_as_writing_role(self):
        cfg = _base_cfg(with_agy=True)
        cfg["roles"]["verifier"] = {"min": 56, "max": 62, "writes": True}
        # spawn --role verifier-lite --lens pentester must NOT promote to writing 'verifier'
        code, _out, err = self._run_cli(
            ["--room", self.room, "spawn", "--as", "v-bad", "--role", "verifier-lite", "--lens", "pentester"],
            cfg=cfg,
        )
        self.assertEqual(code, 2)
        self.assertIn("writing role", err)

        # headroom --pick verifier-lite --lens pentester must also reject writing 'verifier'
        stderr = io.StringIO()
        with mock.patch.object(thebees_config, "load", return_value=cfg), \
             contextlib.redirect_stderr(stderr):
            hcode = cli.main(["headroom", "--pick", "verifier-lite", "--lens", "pentester"])
        self.assertEqual(hcode, 2)
        self.assertIn("writing role", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
