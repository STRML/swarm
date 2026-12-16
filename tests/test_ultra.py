import io
import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import fakeredis

from thebees import board, cli, headroom, hive, panel_cmd, spawn, store, worker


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


def _make_worker(r, room, agent, cfg, *, coordinator="coordinator", harness="claude", workspace="/tmp/w"):
    w = worker.Worker.__new__(worker.Worker)
    w.r = r
    w.room = room
    w.agent = agent
    w.coordinator = coordinator
    w.seat = {"kind": "claude"}
    w.harness = harness
    w.url = "redis://127.0.0.1:6379/15"
    w.workspace = workspace
    w.cfg = cfg
    w.state_dir = None
    return w


class TestUltraMode(unittest.TestCase):
    def setUp(self):
        self._state_tmp = tempfile.TemporaryDirectory()
        self._orig_env = {k: os.environ.get(k) for k in ("THEBEES_AGENT", "SWARM_AGENT", "THEBEES_STATE_DIR")}
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)
        os.environ["THEBEES_STATE_DIR"] = self._state_tmp.name
        self.r = _fake_redis()

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._state_tmp.cleanup()

    def test_ultra_cli_toggle_requires_room_json_and_worker_guard(self):
        args_no_room = SimpleNamespace(room="main", room_given=False, mode="on", json=False)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(cli.cmd_ultra(self.r, args_no_room), 2)
        self.assertIn("--room is required", err.getvalue())
        self.assertFalse(store.is_ultra(self.r, "main"))

        args_show = SimpleNamespace(room="r1", room_given=True, mode=None, json=True)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertEqual(cli.cmd_ultra(self.r, args_show), 0)
        self.assertEqual(json.loads(buf.getvalue()), {"room": "r1", "ultra": False})

        args_on = SimpleNamespace(room="r1", room_given=True, mode="on", json=True)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertEqual(cli.cmd_ultra(self.r, args_on), 0)
        self.assertEqual(json.loads(buf.getvalue()), {"room": "r1", "ultra": True})
        self.assertTrue(store.is_ultra(self.r, "r1"))

        os.environ["THEBEES_AGENT"] = "w1"
        args_off = SimpleNamespace(room="r1", room_given=True, mode="off", json=False)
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

    def test_spawn_promotes_all_bands_once_obeys_ultra_off_and_preserves_explicit_ultra(self):
        cfg = _sample_cfg()
        store.set_ultra(self.r, "r1", True)

        for requested, expected in (
            ("simple", "worker"),
            ("worker", "deep"),
            ("deep", "deep"),
            ("verifier-lite", "verifier"),
            ("verifier", "verifier"),
        ):
            check_args = SimpleNamespace(
                room="r1", agent=f"probe-{requested}", role=requested, lens=None,
                no_snapshot=False, ultra=False, harness=None, model=None,
            )
            with mock.patch("sys.stderr", io.StringIO()):
                self.assertIsNone(spawn._resolve_spawn_options(cfg, check_args, self.r))
            self.assertEqual(check_args.role, expected)
            self.assertFalse(check_args.ultra)

        a1 = SimpleNamespace(
            room="r1", agent="w1", role="simple", lens=None,
            no_snapshot=False, ultra=False, harness=None, model=None,
            track="t1", workspace="/tmp/w1", group=None, base=None, frm="coordinator",
        )
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertIsNone(spawn._resolve_spawn_options(cfg, a1, self.r))
        self.assertEqual(a1.role, "worker")
        self.assertFalse(a1.ultra)
        spawn.join_or_rejoin(self.r, a1, {"harness": "claude", "model": "m1", "effort": "high"})
        self.assertIsNone(self.r.hget(store.k_member("r1", "w1"), "ultra"))

        a1_respawn = SimpleNamespace(
            room="r1", agent="w1", role=None, lens=None,
            no_snapshot=False, ultra=False, harness=None, model=None,
        )
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertIsNone(spawn._resolve_spawn_options(cfg, a1_respawn, self.r))
        self.assertEqual(a1_respawn.role, "worker")

        w1 = _make_worker(self.r, "r1", "w1", cfg)
        self.assertIn("ULTRA COOK + MEGA SWARM Mode", w1.system_prompt())
        store.set_ultra(self.r, "r1", False)
        self.assertNotIn("ULTRA COOK", w1.system_prompt())

        a2 = SimpleNamespace(
            room="r1", agent="w2", role="worker", lens=None,
            no_snapshot=False, ultra=True, harness=None, model=None,
            track="t2", workspace="/tmp/w2", group=None, base=None, frm="coordinator",
        )
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertIsNone(spawn._resolve_spawn_options(cfg, a2, self.r))
        self.assertEqual(a2.role, "deep")
        self.assertTrue(a2.ultra)
        spawn.join_or_rejoin(self.r, a2, {"harness": "claude", "model": "m1", "effort": "high"})
        self.assertEqual(self.r.hget(store.k_member("r1", "w2"), "ultra"), "1")
        roster = store.list_roster(self.r, "r1")
        self.assertNotIn("ultra", next(m for m in roster if m["agent"] == "w2"))

        w2 = _make_worker(self.r, "r1", "w2", cfg)
        self.assertIn("ULTRA COOK + MEGA SWARM Mode", w2.system_prompt())

        a2_re = SimpleNamespace(
            room="r1", agent="w2", role=None, lens=None,
            no_snapshot=False, ultra=False, harness=None, model=None,
            track="t2", workspace="/tmp/w2", group=None, base=None, frm="coordinator",
        )
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertIsNone(spawn._resolve_spawn_options(cfg, a2_re, self.r))
        self.assertTrue(a2_re.ultra)
        self.assertEqual(a2_re.role, "deep")
        self.r.hdel(store.k_member("r1", "w2"), "ultra")
        spawn.join_or_rejoin(self.r, a2_re, {"harness": "claude", "model": "m1", "effort": "high"})
        self.assertEqual(self.r.hget(store.k_member("r1", "w2"), "ultra"), "1")

        a2_clear = SimpleNamespace(**{**vars(a2_re), "ultra": False})
        spawn.join_or_rejoin(self.r, a2_clear, {"harness": "claude", "model": "m1", "effort": "high"})
        self.assertIsNone(self.r.hget(store.k_member("r1", "w2"), "ultra"))
        self.assertNotIn("ULTRA COOK", w2.system_prompt())

    def test_failover_and_restart_preserve_member_ultra_flag(self):
        cfg = _sample_cfg()
        a = SimpleNamespace(
            room="r1", agent="w-fo", role="deep", track="t1", workspace="/tmp/w",
            group=None, harness=None, model=None, lens_label="", lens_needs_tools=False,
            no_snapshot=False, ultra=True, base=None, frm="coordinator",
        )
        spawn.join_or_rejoin(self.r, a, {"harness": "claude", "model": "m1", "effort": "high"})
        self.assertEqual(self.r.hget(store.k_member("r1", "w-fo"), "ultra"), "1")

        w = _make_worker(self.r, "r1", "w-fo", cfg, harness="claude")
        seen_args = []

        def fake_failover(c, sa, r, now, cur):
            seen_args.append(sa)
            spawn.join_or_rejoin(r, sa, {"harness": "codex", "model": "m2", "effort": "high"}, preserve_stop=True)
            return None, None

        with mock.patch.object(spawn, "failover_pick_and_join", side_effect=fake_failover):
            w.attempt_failover(["rate_limit"])
        self.assertEqual(len(seen_args), 1)
        self.assertTrue(seen_args[0].ultra)
        self.assertEqual(self.r.hget(store.k_member("r1", "w-fo"), "ultra"), "1")

        restart_args = SimpleNamespace(
            url="redis://127.0.0.1:6379/15", room="r1", agent="w-fo",
            force=True, timeout=1.0, confirm_timeout=1.0, json=True,
        )
        seen_restart = []

        def fake_launch(sa, seat, *, extra_env=None):
            seen_restart.append(sa)
            return SimpleNamespace(pid=42424), "/tmp/w-fo.log"

        with mock.patch.object(spawn, "refuse_if_sandboxed"), mock.patch.object(
            store, "connect", return_value=self.r
        ), mock.patch.object(
            spawn.thebees_config, "load", return_value={
                **cfg, "seats": {"claude": {"kind": "claude"}, "codex": {"kind": "codex"}},
            }
        ), mock.patch.object(
            spawn, "_read_pid_file", return_value=(99999, "", None)
        ), mock.patch.object(
            spawn, "_pid_alive", return_value=False
        ), mock.patch.object(
            spawn, "launch_worker", side_effect=fake_launch
        ), mock.patch.object(
            spawn, "_wait_for_restart_confirm", return_value=(True, "waiting", None)
        ), mock.patch("sys.stdout", io.StringIO()):
            rc = spawn.run_restart(restart_args)
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_restart), 1)
        self.assertTrue(seen_restart[0].ultra)
        self.assertEqual(self.r.hget(store.k_member("r1", "w-fo"), "ultra"), "1")

    def test_spawn_does_not_promote_across_readonly_boundary_or_missing_or_empty_role(self):
        cfg = {
            "roles": {
                "worker": {"writes": True},
                "deep": None,
                "verifier-lite": {"writes": False},
                "verifier": {"writes": True},
            },
            "seats": {},
            "models": [],
        }
        args_w = SimpleNamespace(
            room="r1", agent="w1", role="worker", lens=None,
            no_snapshot=False, ultra=True, harness=None, model=None,
        )
        self.assertIsNone(spawn._resolve_spawn_options(cfg, args_w, self.r))
        self.assertEqual(args_w.role, "worker")

        args_v = SimpleNamespace(
            room="r1", agent="v1", role="verifier-lite", lens=None,
            no_snapshot=False, ultra=True, harness=None, model=None,
        )
        self.assertIsNone(spawn._resolve_spawn_options(cfg, args_v, self.r))
        self.assertEqual(args_v.role, "verifier-lite")

    def test_worker_system_prompt_substitutes_coordinator_and_separates_verifier_bar(self):
        cfg = _sample_cfg()
        store.set_ultra(self.r, "r1", True)
        store.join_member(self.r, "r1", "w1", role="deep")
        store.join_member(self.r, "r1", "v1", role="verifier")

        w = _make_worker(self.r, "r1", "w1", cfg, coordinator="queen-bee")
        w_prompt = w.system_prompt()
        self.assertIn("ULTRA COOK + MEGA SWARM Mode", w_prompt)
        self.assertIn("--to @queen-bee", w_prompt)
        self.assertNotIn("{COORDINATOR}", w_prompt)
        self.assertNotIn("ULTRA COOK Verification Bar", w_prompt)

        v = _make_worker(self.r, "r1", "v1", cfg, coordinator="queen-bee")
        v_prompt = v.system_prompt()
        self.assertIn("ULTRA COOK Verification Bar", v_prompt)
        self.assertNotIn("ULTRA COOK + MEGA SWARM Mode", v_prompt)

        store.set_ultra(self.r, "r1", False)
        self.assertNotIn("ULTRA COOK", w.system_prompt())
        self.assertNotIn("ULTRA COOK", v.system_prompt())

    def test_panel_spawn_wiring_adds_simplifier_and_separates_room_vs_explicit_ultra(self):
        code_check = {"docs_only": False, "required_lenses": ["executor", "deslop"], "suggested_lenses": ["simplifier"]}
        docs_check = {"docs_only": True, "required_lenses": ["grounder"], "suggested_lenses": ["deslop"]}
        args = SimpleNamespace(lenses=None, include_suggested=False, stage="all")

        expected_normal, _ = panel_cmd._lens_plan(args, code_check, ultra=False)
        self.assertEqual([lbl for _, lbl in expected_normal], ["executor", "deslop"])

        expected_ultra, _ = panel_cmd._lens_plan(args, code_check, ultra=True)
        self.assertEqual([lbl for _, lbl in expected_ultra], ["executor", "deslop", "simplifier"])

        expected_docs, _ = panel_cmd._lens_plan(args, docs_check, ultra=True)
        self.assertEqual([lbl for _, lbl in expected_docs], ["grounder"])

        with tempfile.TemporaryDirectory() as tmp:
            def git(*cmd):
                subprocess.run(["git", "-C", tmp, *cmd], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            git("init", "-b", "main")
            git("config", "user.email", "t@example.com")
            git("config", "user.name", "t")
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as fh:
                fh.write("x = 1\n")
            git("add", "a.py")
            git("commit", "-m", "base")
            base_sha = subprocess.check_output(["git", "-C", tmp, "rev-parse", "HEAD"], text=True).strip()
            with open(os.path.join(tmp, "a.py"), "w", encoding="utf-8") as fh:
                fh.write("x = 2\n")
            git("add", "a.py")
            git("commit", "-m", "change")

            # Room-level ultra: includes simplifier, spawns verifiers with explicit ultra=False so `ultra off` reaches them
            store.set_ultra(self.r, "r-panel-room", True)
            room_seen = []

            def fake_run_spawn_room(sa):
                room_seen.append(sa)
                return 0

            sp_room = SimpleNamespace(
                url="redis://127.0.0.1:6379/15", room="r-panel-room", repo=tmp, workspace=tmp,
                base=base_sha, track="tr", dry_run=False, json=True, ultra=False,
            )
            buf = io.StringIO()
            with mock.patch.object(spawn, "refuse_if_sandboxed"), mock.patch.object(
                panel_cmd.thebees_config, "load", return_value=_sample_cfg()
            ), mock.patch.object(spawn, "run_spawn", side_effect=fake_run_spawn_room), mock.patch("sys.stdout", buf):
                rc = panel_cmd._cmd_spawn(sp_room, self.r)
            self.assertEqual(rc, 0)
            out_room = json.loads(buf.getvalue())
            self.assertIn("simplifier", out_room["expected_lenses"])
            self.assertTrue(room_seen)
            self.assertTrue(all(sa.ultra is False for sa in room_seen))

            # Explicit --ultra in a non-ultra room: includes simplifier and forwards ultra=True
            explicit_seen = []

            def fake_run_spawn_explicit(sa):
                explicit_seen.append(sa)
                return 0

            sp_explicit = SimpleNamespace(
                url="redis://127.0.0.1:6379/15", room="r-panel-exp", repo=tmp, workspace=tmp,
                base=base_sha, track="tr", dry_run=False, json=True, ultra=True,
            )
            buf2 = io.StringIO()
            with mock.patch.object(spawn, "refuse_if_sandboxed"), mock.patch.object(
                panel_cmd.thebees_config, "load", return_value=_sample_cfg()
            ), mock.patch.object(spawn, "run_spawn", side_effect=fake_run_spawn_explicit), mock.patch("sys.stdout", buf2):
                rc2 = panel_cmd._cmd_spawn(sp_explicit, self.r)
            self.assertEqual(rc2, 0)
            out_exp = json.loads(buf2.getvalue())
            self.assertIn("simplifier", out_exp["expected_lenses"])
            self.assertTrue(explicit_seen)
            self.assertTrue(all(sa.ultra is True for sa in explicit_seen))

    def test_headroom_pick_promotes_only_in_ultra_room(self):
        cfg = _sample_cfg()
        seen_roles = []

        def fake_pick(c, role, r, **kw):
            seen_roles.append(role)
            return {"harness": "claude", "model": "m1", "effort": "high"}

        for enabled, expected in ((False, "worker"), (True, "deep")):
            store.set_ultra(self.r, "r-hr", enabled)
            seen_roles.clear()
            args = SimpleNamespace(
                action=None, pick="worker", lens=None, room="r-hr", room_given=True,
                track=None, url="redis://127.0.0.1:6379/15", json=True,
                scores=False, cloud_only=False, refresh=False,
            )
            with mock.patch.object(headroom.thebees_config, "load", return_value=cfg), mock.patch.object(
                store, "connect", return_value=self.r
            ), mock.patch.object(headroom, "pick", side_effect=fake_pick), mock.patch("sys.stdout", io.StringIO()):
                rc = headroom.run(args)
            self.assertEqual(rc, 0)
            self.assertEqual(seen_roles, [expected])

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

    def test_ultra_board_overdrive_views_hive_and_picker(self):
        store.set_ultra(self.r, "r-hot", True)
        self.r.hset(store.k_meta("r-hot"), "title", "10x Engine")
        store.join_member(self.r, "r-hot", "coordinator", role="coordinator", harness="claude", model="opus")
        store.join_member(self.r, "r-hot", "w1", role="deep", track="Core", harness="codex", model="gpt-5")
        self.r.hset(store.k_member("r-hot", "coordinator"), "state", "working")
        self.r.hset(store.k_member("r-hot", "w1"), "state", "working")
        self.r.xadd(store.k_stream("r-hot"), store.make_fields("coordinator", "@w1", "full send"))

        rooms = store.list_rooms(self.r)
        hot = next(row for row in rooms if row["room"] == "r-hot")
        self.assertTrue(hot["ultra"])
        cells = board.room_cells(hot, 1000.0, working=2, radar_frame=0)
        self.assertIn("ULTRA", cells[0].plain)
        self.assertIn("2/2", cells[-1].plain)

        state = board.BoardState("r-hot")
        state.ingest(board.fetch(self.r, "r-hot", "-", 0))
        self.assertTrue(state.ultra)
        self.assertIn("COOKING", board.status_text(state, "w1", 1000.0).plain)
        self.assertIn("ULTRA ROSTER", board.roster_label(state).plain)
        self.assertIn("ULTRA POSTS", board.posts_label(state).plain)

        # Full and compact overdrive banner across wide and narrow terminal widths
        wide_banner = board.ultra_banner(state, 120, now=1000.0, compact=False)
        self.assertEqual(len(wide_banner.plain.splitlines()), 2)
        self.assertIn("U L T R A", wide_banner.plain)
        self.assertIn("HEAT", wide_banner.plain)
        self.assertIn("COOKING", wide_banner.plain)
        narrow_banner = board.ultra_banner(state, 36, now=1000.0, compact=True)
        self.assertEqual(len(narrow_banner.plain.splitlines()), 1)
        self.assertIn("ULTRA COOK", narrow_banner.plain)

        # Comms bus renders without error in both beam and idle overdrive modes
        self.assertEqual(board.comms_bus_view(state, 80, 1000.0).cell_len, 80)
        state.last_beam = ("coordinator", "@w1", 999.6)
        self.assertEqual(board.comms_bus_view(state, 80, 1000.0).cell_len, 80)

        # Hive canvas preserves exact (cols, rows) geometry when ultra=True and rebuilds on toggle
        for cols, rows in ((70, 14), (118, 22), (140, 32)):
            scene = hive.build(state, cols, rows)
            self.assertIsNotNone(scene)
            self.assertTrue(scene.ultra)
            frame_rows = scene.frame(state, 1000.0)
            self.assertEqual([sum(seg.cell_length for seg in row) for row in frame_rows], [cols] * rows)
        state.ultra = False
        calm = hive.build(state, 118, 22)
        self.assertFalse(calm.ultra)

        # Ascended mission banner when finished in ultra mode
        state.ultra = True
        self.assertIn("SWARM ASCENDED", board.mission_banner(state, now=1000.0).plain)
        state.ultra = False
        self.assertIn("MISSION COMPLETE", board.mission_banner(state, now=1000.0).plain)

    def test_ultra_board_screen_applies_class_and_live_banner(self):
        import asyncio

        store.set_ultra(self.r, "r-tui", True)
        store.join_member(self.r, "r-tui", "coordinator", role="coordinator")
        self.r.hset(store.k_member("r-tui", "coordinator"), "state", "working")
        self.r.xadd(store.k_stream("r-tui"), store.make_fields("coordinator", "all", "cooking"))

        async def check():
            app = board.ThebeesBoard(self.r, "r-tui", interval=0)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause(0.1)
                self.assertTrue(app.board.has_class("ultra-cook"))
                self.assertTrue(app.board.query_one("#banner").display)
                store.set_ultra(self.r, "r-tui", False)
                app.apply(board.fetch(self.r, "r-tui", app.state.last_id, len(app.state.posts)))
                await pilot.pause(0.05)
                self.assertFalse(app.board.has_class("ultra-cook"))
                self.assertFalse(app.board.query_one("#banner").display)

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
