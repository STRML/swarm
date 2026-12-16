import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

import fakeredis

from thebees import board, cli, panel_cmd, spawn, store, worker


def _fake_redis():
    return fakeredis.FakeRedis(decode_responses=True)


def _sample_cfg():
    return {
        "roles": {
            "simple": {"writes": True},
            "worker": {"writes": True},
            "deep": {"writes": True},
            "verifier-lite": {"writes": False},
            "verifier": {"writes": False},
        },
        "seats": {},
        "models": [],
    }


class TestUltraMode(unittest.TestCase):
    def setUp(self):
        self._orig_env = {k: os.environ.get(k) for k in ("THEBEES_AGENT", "SWARM_AGENT")}
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)
        self.r = _fake_redis()

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_ultra_cli_toggle_json_and_worker_guard(self):
        args_show = SimpleNamespace(room="r1", mode=None, json=True)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertEqual(cli.cmd_ultra(self.r, args_show), 0)
        self.assertEqual(json.loads(buf.getvalue()), {"room": "r1", "ultra": False})

        args_on = SimpleNamespace(room="r1", mode="on", json=True)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertEqual(cli.cmd_ultra(self.r, args_on), 0)
        self.assertEqual(json.loads(buf.getvalue()), {"room": "r1", "ultra": True})
        self.assertTrue(store.is_ultra(self.r, "r1"))

        os.environ["THEBEES_AGENT"] = "w1"
        args_off = SimpleNamespace(room="r1", mode="off", json=False)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(cli.cmd_ultra(self.r, args_off), 2)
        self.assertTrue(store.is_ultra(self.r, "r1"))

        os.environ.pop("THEBEES_AGENT", None)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertEqual(cli.cmd_ultra(self.r, args_off), 0)
        self.assertIn("ultra mode off", buf.getvalue())
        self.assertFalse(store.is_ultra(self.r, "r1"))

    def test_roll_room_carries_ultra_mode(self):
        store.join_member(self.r, "old", "coordinator", role="coordinator")
        self.r.xadd(store.k_stream("old"), store.make_fields("coordinator", "all", "start"))
        store.set_ultra(self.r, "old", True)
        status, aid = store.roll_room(self.r, "old", "new", 3600)
        self.assertEqual(status, "ok")
        self.assertTrue(store.is_ultra(self.r, "new"))
        self.assertTrue(store.is_ultra(self.r, "old", archive_id=aid))

    def test_spawn_promotes_roles_in_ultra_room_and_persists_private_flag(self):
        cfg = _sample_cfg()
        store.set_ultra(self.r, "r1", True)
        for requested, expected in (
            ("simple", "worker"),
            ("worker", "deep"),
            ("deep", "deep"),
            ("verifier-lite", "verifier"),
            ("verifier", "verifier"),
        ):
            args = SimpleNamespace(
                room="r1", agent=f"a-{requested}", role=requested, lens=None,
                no_snapshot=False, ultra=False, harness=None, model=None,
            )
            with mock.patch("sys.stderr", io.StringIO()):
                err = spawn._resolve_spawn_options(cfg, args, self.r)
            self.assertIsNone(err)
            self.assertEqual(args.role, expected)
            self.assertTrue(args.ultra)

        # Persists private `ultra` flag on member hash without leaking to roster
        join_args = SimpleNamespace(
            room="r1", agent="w1", role="deep", track="t1", workspace="/tmp/w1",
            group=None, harness=None, model=None, lens_label="", lens_needs_tools=False,
            no_snapshot=False, ultra=True, base=None, frm="coordinator",
        )
        spawn.join_or_rejoin(self.r, join_args, {"harness": "claude", "model": "m1", "effort": "high"})
        self.assertEqual(self.r.hget(store.k_member("r1", "w1"), "ultra"), "1")
        roster = store.list_roster(self.r, "r1")
        self.assertEqual(len(roster), 1)
        self.assertNotIn("ultra", roster[0])

    def test_spawn_does_not_promote_across_readonly_boundary_or_missing_role(self):
        cfg = {
            "roles": {
                "worker": {"writes": True},
                "verifier-lite": {"writes": False},
                "verifier": {"writes": True},  # misconfigured writing verifier must not be promoted into
            },
            "seats": {},
            "models": [],
        }
        args_w = SimpleNamespace(
            room="r1", agent="w1", role="worker", lens=None,
            no_snapshot=False, ultra=True, harness=None, model=None,
        )
        self.assertIsNone(spawn._resolve_spawn_options(cfg, args_w, self.r))
        self.assertEqual(args_w.role, "worker")  # `deep` missing -> unchanged

        args_v = SimpleNamespace(
            room="r1", agent="v1", role="verifier-lite", lens=None,
            no_snapshot=False, ultra=True, harness=None, model=None,
        )
        self.assertIsNone(spawn._resolve_spawn_options(cfg, args_v, self.r))
        self.assertEqual(args_v.role, "verifier-lite")  # readonly mismatch -> unchanged

    def test_worker_system_prompt_injects_ultra_for_writers_and_bar_for_verifiers(self):
        cfg = _sample_cfg()
        store.set_ultra(self.r, "r1", True)
        store.join_member(self.r, "r1", "w1", role="deep")
        store.join_member(self.r, "r1", "v1", role="verifier")

        w = worker.Worker.__new__(worker.Worker)
        w.r = self.r
        w.room = "r1"
        w.agent = "w1"
        w.coordinator = "coordinator"
        w.seat = {"kind": "claude"}
        w.cfg = cfg
        w.state_dir = None
        w_prompt = w.system_prompt()
        self.assertIn("ULTRA COOK + MEGA SWARM Mode", w_prompt)
        self.assertIn("@coordinator", w_prompt)
        self.assertNotIn("ULTRA COOK Verification Bar", w_prompt)

        v = worker.Worker.__new__(worker.Worker)
        v.r = self.r
        v.room = "r1"
        v.agent = "v1"
        v.coordinator = "coordinator"
        v.seat = {"kind": "claude"}
        v.cfg = cfg
        v.state_dir = None
        v_prompt = v.system_prompt()
        self.assertIn("ULTRA COOK Verification Bar", v_prompt)
        self.assertNotIn("ULTRA COOK + MEGA SWARM Mode", v_prompt)

        store.set_ultra(self.r, "r1", False)
        self.assertNotIn("ULTRA COOK", w.system_prompt())
        self.assertNotIn("ULTRA COOK", v.system_prompt())

    def test_panel_lens_plan_adds_simplifier_in_ultra_mode(self):
        code_check = {"docs_only": False, "required_lenses": ["executor", "deslop"], "suggested_lenses": ["simplifier"]}
        docs_check = {"docs_only": True, "required_lenses": ["grounder"], "suggested_lenses": ["deslop"]}
        args = SimpleNamespace(lenses=None, include_suggested=False, stage="all")

        expected_normal, _ = panel_cmd._lens_plan(args, code_check, ultra=False)
        self.assertEqual([lbl for _, lbl in expected_normal], ["executor", "deslop"])

        expected_ultra, _ = panel_cmd._lens_plan(args, code_check, ultra=True)
        self.assertEqual([lbl for _, lbl in expected_ultra], ["executor", "deslop", "simplifier"])

        expected_docs, _ = panel_cmd._lens_plan(args, docs_check, ultra=True)
        self.assertEqual([lbl for _, lbl in expected_docs], ["grounder"])

    def test_board_fetch_and_header_show_ultra_badge(self):
        store.set_ultra(self.r, "r1", True)
        self.r.hset(store.k_meta("r1"), "title", "Big Rewrite")
        snap = board.fetch(self.r, "r1", "-", 0)
        self.assertTrue(snap.ultra)
        state = board.BoardState("r1")
        state.ingest(snap)
        self.assertIn("ULTRA COOK", board.header_text(state).plain)

        store.set_ultra(self.r, "r1", False)
        snap2 = board.fetch(self.r, "r1", "-", 0)
        self.assertFalse(snap2.ultra)
        state.ingest(snap2)
        self.assertNotIn("ULTRA COOK", board.header_text(state).plain)


if __name__ == "__main__":
    unittest.main()
