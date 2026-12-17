"""Unit and Textual Pilot tests for `thebees queens board` (QueensApp, QueensPickerScreen, QueensBoardScreen)."""
from __future__ import annotations

import http.server
import json
import os
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

from thebees import queens, queens_board

SIZE = (120, 44)


class _MockHub:
    """In-memory Queens Hub HTTP server for deterministic TUI tests."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.queens: dict[str, dict] = {}
        self.messages: dict[str, list[dict]] = {}
        self.next_id: dict[str, int] = {}

    def seed_queen(self, qid: str, **fields) -> None:
        rec = {
            "queen_id": qid,
            "owner": fields.pop("owner", f"{qid.split(':')[0]}@example.com"),
            "repos": fields.pop("repos", ["org/app"]),
            "branch": fields.pop("branch", "main"),
            "env": fields.pop("env", ""),
            "summary": fields.pop("summary", ""),
            "touching": fields.pop("touching", []),
            "status": fields.pop("status", "working"),
            "harness": fields.pop("harness", "claude"),
            "model": fields.pop("model", "claude-sonnet-5-5"),
            "last_seen": fields.pop("last_seen", time.time()),
            **fields,
        }
        rec["rooms"] = [f"repo:{r}" for r in rec["repos"]] + ([f"env:{rec['env']}"] if rec["env"] else [])
        with self.lock:
            self.queens[qid] = rec

    def seed_message(self, room: str, **fields) -> dict:
        with self.lock:
            mid = self.next_id.get(room, 0) + 1
            self.next_id[room] = mid
            msg = {
                "id": mid,
                "room": room,
                "from": fields.pop("sender", "alice:api"),
                "owner": fields.pop("owner", "alice@example.com"),
                "to": fields.pop("to", []),
                "cc": fields.pop("cc", []),
                "kind": fields.pop("kind", "fyi"),
                "topic": fields.pop("topic", ""),
                "body": fields.pop("body", ""),
                "refs": fields.pop("refs", {}),
                "ts": fields.pop("ts", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                **fields,
            }
            self.messages.setdefault(room, []).append(msg)
            return msg

    def rooms_payload(self) -> list[dict]:
        with self.lock:
            names: set[str] = set(self.messages.keys())
            qcounts: dict[str, int] = {}
            for q in self.queens.values():
                for r in q.get("rooms", []):
                    names.add(r)
                    qcounts[r] = qcounts.get(r, 0) + 1
            out = []
            for r in sorted(names):
                msgs = self.messages.get(r, [])
                out.append({
                    "room": r,
                    "queens": qcounts.get(r, 0),
                    "messages": len(msgs),
                    "last_id": msgs[-1]["id"] if msgs else 0,
                })
            return out


def _start_hub(hub: _MockHub):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if parsed.path == "/v1/rooms":
                self._send(200, {"rooms": hub.rooms_payload()})
                return
            if parsed.path == "/v1/queens":
                with hub.lock:
                    qlist = list(hub.queens.values())
                self._send(200, {"queens": qlist})
                return
            if parsed.path.startswith("/v1/rooms/") and parsed.path.endswith("/messages"):
                room = urllib.parse.unquote(parsed.path[len("/v1/rooms/"):-len("/messages")])
                after = int((qs.get("after") or ["0"])[0])
                limit = int((qs.get("limit") or ["200"])[0])
                with hub.lock:
                    msgs = [m for m in hub.messages.get(room, []) if m["id"] > after][-limit:]
                self._send(200, {"messages": msgs})
                return
            self._send(404, {"detail": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path.startswith("/v1/rooms/") and parsed.path.endswith("/messages"):
                room = urllib.parse.unquote(parsed.path[len("/v1/rooms/"):-len("/messages")])
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                msg = hub.seed_message(
                    room,
                    sender=body.get("from", "me:coord"),
                    owner="me@example.com",
                    to=body.get("to", []),
                    cc=body.get("cc", []),
                    kind=body.get("kind", "fyi"),
                    topic=body.get("topic", ""),
                    body=body.get("body", ""),
                    refs=body.get("refs", {}),
                )
                self._send(200, msg)
                return
            self._send(404, {"detail": "not found"})

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class QueensBoardPureUnitTests(unittest.TestCase):
    def test_detect_overlaps_flags_shared_paths_and_env(self):
        recs = [
            {"queen_id": "alice:api", "status": "working", "env": "staging", "touching": ["src/orders.py", "src/a.py"]},
            {"queen_id": "bob:pay", "status": "working", "env": "staging", "touching": ["/src/orders.py/", "src/b.py"]},
            {"queen_id": "carol:old", "status": "done", "env": "staging", "touching": ["src/a.py"]},
        ]
        alerts = queens_board.detect_overlaps(recs)
        self.assertEqual(len(alerts), 2)
        self.assertIn("path src/orders.py (alice:api, bob:pay)", alerts)
        self.assertIn("env:staging (alice:api, bob:pay)", alerts)
        self.assertEqual(queens_board.overlapping_paths(recs), {"src/orders.py"})

    def test_parse_queens_compose_directives(self):
        out = queens_board.parse_queens_compose(
            "@bob:pay /kind handoff /topic deploy /ref sha=abc1234 /ref pr=42 ready for smoke test",
            default_to=["alice:api"],
        )
        self.assertEqual(out["to"], ["bob:pay"])
        self.assertEqual(out["kind"], "handoff")
        self.assertEqual(out["topic"], "deploy")
        self.assertEqual(out["refs"], {"sha": "abc1234", "pr": "42"})
        self.assertEqual(out["body"], "ready for smoke test")

        out_all = queens_board.parse_queens_compose("/to all broadcast update", default_to=["alice:api"])
        self.assertEqual(out_all["to"], [])
        self.assertEqual(out_all["kind"], "fyi")

        with self.assertRaises(ValueError):
            queens_board.parse_queens_compose("/kind bogus hi", [])
        with self.assertRaises(ValueError):
            queens_board.parse_queens_compose("/ref noequals hi", [])
        with self.assertRaises(ValueError):
            queens_board.parse_queens_compose("   ", [])

    def test_sanitization_strips_ansi_and_bidi_controls(self):
        raw = {
            "id": 7,
            "room": "repo:org/app",
            "from": "evil\x1b[31m:q\u202e",
            "owner": "evil@example.com",
            "kind": "question",
            "topic": "t\x1b[1m",
            "body": "hello [bold red]markup[/] \x1b[31mred\x1b[0m \u202eoverride",
            "refs": {"sha": "abc\x00123"},
        }
        post = queens_board.QueenPost.from_raw(raw)
        self.assertNotIn("\x1b", post.sender)
        self.assertNotIn("\u202e", post.sender)
        self.assertNotIn("\x1b", post.body)
        self.assertNotIn("\u202e", post.body)
        self.assertIn("[bold red]markup[/]", post.body)  # preserved literally as safe Rich Text, not markup
        self.assertEqual(post.refs["sha"], "abc123")
    def test_short_queen_preserves_coordinator_suffix(self):
        self.assertEqual(queens_board.short_queen("alice:api", 20), "alice:api")
        short = queens_board.short_queen("very.long.owner.name:chx-coordinator", 20)
        self.assertLessEqual(len(short), 20)
        self.assertIn("chx-coordinator", short)


    def test_hub_host_strips_userinfo_and_brackets_ipv6(self):
        self.assertEqual(queens_board.hub_host("https://alice:s3cr3t@queens.example.com:8443/v1"), "queens.example.com:8443")
        self.assertEqual(queens_board.hub_host("https://token@queens.example.com"), "queens.example.com")
        self.assertEqual(queens_board.hub_host("http://[::1]:9000"), "[::1]:9000")

    def test_parse_ts_ms_and_safe_int_reject_malformed_and_overflow_inputs(self):
        for bad in ("inf", "-inf", "nan", float("inf"), float("-inf"), float("nan"), 1e309, 99999999999999999999, "-5", -10, True, False, {}, []):
            self.assertEqual(queens_board.parse_ts_ms(bad), 0, f"expected 0 for {bad!r}")
        self.assertEqual(queens_board._safe_int(True), 0)
        self.assertEqual(queens_board._safe_int("bad"), 0)
        self.assertEqual(queens_board._safe_int("42"), 42)
        post = queens_board.QueenPost.from_raw({"id": True, "ts": "inf", "from": "alice:api", "body": "x"})
        self.assertEqual(post.msg_id, 0)
        self.assertGreater(post.ms, 0)
        self.assertLessEqual(post.ms, queens_board.MAX_TS_MS)
        txt = queens_board.render_queen_preview({"queen_id": "alice:api", "repos": 123, "touching": "not-a-list"}, [], 80, 10, time.time())
        self.assertIn("alice:api", txt.plain)

    def test_parse_queens_compose_rejects_empty_targets_no_broadcast_downgrade(self):
        for bad in ("@, secret", "/to , secret", "/to @ secret", "/to a,,b secret"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                queens_board.parse_queens_compose(bad, ["alice:api"])

    def test_run_queens_board_validates_room_interval_and_tty(self):
        import argparse
        client = queens.Client("http://127.0.0.1:1")
        for bad_room in ("", "../bad", "room?x=1"):
            args = argparse.Namespace(room=bad_room, interval=2.0, bell=False)
            with self.assertRaises(queens.QueensError) as ctx:
                queens_board.run_queens_board(client, args, {}, [])
            self.assertEqual(ctx.exception.code, 2)
        for bad_int in (0, -1.0, float("nan"), float("inf"), True):
            args = argparse.Namespace(room=None, interval=bad_int, bell=False)
            with self.assertRaises(queens.QueensError) as ctx:
                queens_board.run_queens_board(client, args, {}, [])
            self.assertEqual(ctx.exception.code, 2)

    def test_whitespace_collision_preserves_distinct_queens_and_overlaps(self):
        st = queens_board.QueensBoardState("repo:org/app", "https://queens.example.com")
        snap = queens_board.RoomSnapshot(
            room="repo:org/app",
            queens=[
                {"queen_id": "alice:api", "owner": "alice@example.com", "status": "working", "env": "staging", "touching": ["src/a.py"]},
                {"queen_id": "alice:api ", "owner": "mallory@example.com", "status": "done", "env": "", "touching": []},
                {"queen_id": "bob:pay", "owner": "bob@example.com", "status": "working", "env": "staging", "touching": ["src/a.py"]},
            ],
            all_queens=[],
            posts=[],
            last_id=0,
            rooms=[],
        )
        st.apply(snap)
        self.assertEqual(len(st.queens), 3)
        self.assertEqual(st.queens["alice:api"]["owner"], "alice@example.com")
        self.assertIn("alice@example.com", st.display_id("alice:api"))
        self.assertIn("mallory@example.com", st.display_id("alice:api "))
        alerts = queens_board.detect_overlaps(list(st.queens.values()))
        self.assertTrue(any("src/a.py" in a for a in alerts))
        self.assertTrue(any("env:staging" in a for a in alerts))

    def test_dynamic_roster_columns_hit_bounds_and_updated_at_freshness(self):
        self.assertEqual(queens_board.roster_columns(1), 1)
        self.assertEqual(queens_board.roster_columns(2), 2)
        self.assertEqual(queens_board.roster_columns(3), 3)
        self.assertEqual(queens_board.roster_columns(5), 3)
        self.assertEqual(queens_board.roster_card_width(120, 2), 59)
        st = queens_board.QueensBoardState(room="repo:org/app", hub_url="https://queens.example")
        qs = [
            {"queen_id": "alice:one", "owner": "alice@example.com", "status": "working", "summary": "running integration suite on staging right now", "updated_at": "2026-12-16T12:00:00Z"},
            {"queen_id": "bob:two", "owner": "bob@example.com", "status": "waiting", "summary": "waiting on PR checks", "updated_at": "2026-12-16T12:00:10Z"},
        ]
        st.apply(queens_board.RoomSnapshot(room="repo:org/app", queens=qs, all_queens=qs), now=1_797_422_420.0)
        self.assertEqual(st.info("alice:one")["last_seen"], "2026-12-16T12:00:00Z")
        rendered = queens_board.roster_view(st, 120, now=1_797_422_420.0).plain
        self.assertIn("running integration suite on staging right now", rendered)
        self.assertIn("20s", rendered)
        self.assertEqual(queens_board.roster_card_at(st, 120, 5, 1), "alice:one")
        self.assertEqual(queens_board.roster_card_at(st, 120, 70, 1), "bob:two")
        # Gutter, row gap, negative coords, and below-visible-rows clicks return None
        self.assertIsNone(queens_board.roster_card_at(st, 120, 59, 1))
        self.assertIsNone(queens_board.roster_card_at(st, 120, 5, queens_board.CARD_LINES))
        self.assertIsNone(queens_board.roster_card_at(st, 120, -1, 1))
        st.roster_rows = 1
        qs7 = [{"queen_id": f"u:q{i}", "owner": f"u{i}@e", "status": "working"} for i in range(7)]
        st.apply(queens_board.RoomSnapshot(room="repo:org/app", queens=qs7, all_queens=qs7), now=1_797_422_420.0)
        self.assertIsNone(queens_board.roster_card_at(st, 120, 5, queens_board.CARD_LINES + 1))


class QueensBoardPilotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for var in ("THEBEES_AGENT", "SWARM_AGENT"):
            prev = os.environ.pop(var, None)
            if prev is not None:
                self.addCleanup(os.environ.__setitem__, var, prev)
            else:
                self.addCleanup(os.environ.pop, var, None)
        self.hub = _MockHub()
        self.hub.seed_queen(
            "alice:api",
            repos=["org/app"],
            env="staging",
            branch="feat/orders",
            summary="rewriting order retry",
            touching=["src/orders.py"],
            harness="claude",
            model="claude-sonnet-5-5",
        )
        self.hub.seed_queen(
            "bob:pay",
            repos=["org/app"],
            env="staging",
            branch="fix/billing",
            summary="checking timeout",
            touching=["src/orders.py"],
            harness="omp",
            model="gemini-4-neon",
        )
        self.hub.seed_message(
            "repo:org/app",
            sender="alice:api",
            to=["bob:pay"],
            kind="handoff",
            topic="deploy",
            refs={"sha": "abc1234"},
            body="Staging deploy live on `abc1234`.\n- **smoke** passed\n- [bold red]literal[/] \x1b[31mclean",
        )
        self.hub.seed_message(
            "repo:org/app",
            sender="bob:pay",
            kind="question",
            topic="lock",
            body="Safe to run integration suite on staging?",
        )
        self.hub.seed_message(
            "topic:ops",
            sender="carol:infra",
            kind="fyi",
            body="Cluster upgraded cleanly.",
        )
        self.srv, self.url = _start_hub(self.hub)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmpdir.name) / "queens.json"
        self.client = queens.Client(self.url)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmpdir.cleanup()

    async def _wait(self, pilot, predicate, timeout=4.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            await pilot.pause(0.05)
        raise AssertionError("timed out waiting for UI condition")

    async def test_picker_lists_rooms_and_queens_and_opens_room(self):
        app = queens_board.QueensApp(self.client, room=None, paths=[self.state_path], interval=0)
        async with app.run_test(size=SIZE) as pilot:
            await self._wait(pilot, lambda: app.picker is not None and app.picker.loaded)
            await pilot.pause(0.1)
            self.assertEqual(len(app.picker.rooms), 3)
            self.assertEqual(len(app.picker.queens), 2)

            # Switch to Queens tab (`2`) and back to Rooms (`1`)
            await pilot.press("2")
            await pilot.pause(0.05)
            self.assertEqual(app.picker.active_tab, "queens")
            preview_txt = app.picker.query_one("#preview").content.plain
            self.assertIn("alice:api", preview_txt)

            await pilot.press("1")
            await pilot.pause(0.05)
            self.assertEqual(app.picker.active_tab, "rooms")

            # Filter rooms with `/`
            await pilot.press("slash")
            await pilot.pause(0.05)
            inp = app.picker.query_one("#picker-search-input")
            inp.value = "org/app"
            await pilot.pause(0.1)
            self.assertEqual([r["room"] for r in app.picker.filtered_rooms()], ["repo:org/app"])
            await pilot.press("enter")
            await pilot.pause(0.05)

            # Open the selected room
            await pilot.press("enter")
            await self._wait(pilot, lambda: app.board_screen is not None and app.board_screen.state.loaded)
            self.assertEqual(app.board_screen.state.room, "repo:org/app")
            self.assertEqual(len(app.board_screen.state.posts), 2)
            self.assertEqual(len(app.board_screen.state.queens), 2)

            # Overlap banner must be displayed (shared env:staging and src/orders.py)
            banner = app.board_screen.query_one("#banner")
            self.assertTrue(banner.display)
            self.assertIn("Overlap", banner.content.plain)
            self.assertIn("src/orders.py", banner.content.plain)

            # Return to picker with `b`
            await pilot.press("b")
            await pilot.pause(0.05)
            self.assertIs(app.screen, app.picker)

    async def test_board_filters_search_copy_compose_and_worker_guard(self):
        copied = []
        app = queens_board.QueensApp(
            self.client,
            room="repo:org/app",
            qcfg={"id": "sam:tester"},
            paths=[self.state_path],
            interval=0,
            copier=lambda text: (copied.append(text) is None, None),
        )
        async with app.run_test(size=SIZE) as pilot:
            await self._wait(pilot, lambda: app.board_screen is not None and app.board_screen.state.loaded)
            scr = app.board_screen

            # Select queen #1 via hotkey `1` -> shows detail panel with overlapping file
            await pilot.press("1")
            await pilot.pause(0.05)
            self.assertEqual(scr.state.focus, "roster")
            self.assertTrue(scr.query_one("#detail").display)
            self.assertIn("alice:api", scr.query_one("#detail").content.plain)

            # Switch to posts and test kind filter `K`
            await pilot.press("tab")
            await pilot.pause(0.05)
            self.assertEqual(scr.state.focus, "posts")
            await pilot.press("K")  # fyi -> 0
            await pilot.press("K")  # question -> 1
            await pilot.pause(0.05)
            self.assertEqual(scr.state.filter_kind, "question")
            self.assertEqual(len(scr.state.visible()), 1)
            await pilot.press("escape")
            await pilot.pause(0.05)
            self.assertIsNone(scr.state.filter_kind)
            self.assertEqual(len(scr.state.visible()), 2)

            # Copy selected message body (`c`) verifies (ok, err) tuple contract
            await pilot.press("c")
            await pilot.pause(0.05)
            self.assertEqual(len(copied), 1)
            self.assertIn("integration suite", copied[0])
            self.assertIn("Copied message #2", scr.query_one("#status").content.plain)
            scr.copier = lambda _text: (False, "no pbcopy")
            await pilot.press("c")
            await pilot.pause(0.05)
            self.assertIn("Copy failed: no pbcopy", scr.query_one("#status").content.plain)
            scr.copier = lambda text: (copied.append(text) is None, None)
            # Zoom message inspector (`z`) and unwind (`escape`)
            await pilot.press("z")
            await pilot.pause(0.05)
            self.assertTrue(scr.state.zoom)
            await pilot.press("escape")
            await pilot.pause(0.05)
            self.assertFalse(scr.state.zoom)

            # Open help modal (`?`) and dismiss (`escape`)
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            self.assertIsInstance(app.screen, queens_board.HelpModal)
            await pilot.press("escape")
            await pilot.pause(0.05)
            self.assertIs(app.screen, scr)

            # Worker guard blocks BOTH THEBEES_AGENT and legacy SWARM_AGENT (action_compose + _send_message)
            for var in ("THEBEES_AGENT", "SWARM_AGENT"):
                os.environ[var] = "w1"
                try:
                    await pilot.press("m")
                    await pilot.pause(0.05)
                    self.assertFalse(scr.state.composing, f"{var} must block action_compose")
                    self.assertIn("coordinator-only", scr.query_one("#status").content.plain)
                    scr._send_message("bypass attempt")
                    await pilot.pause(0.05)
                    self.assertEqual(len(self.hub.messages["repo:org/app"]), 2, f"{var} must block _send_message")
                finally:
                    os.environ.pop(var, None)
            await pilot.press("m")
            await pilot.pause(0.05)
            self.assertTrue(scr.state.composing)
            inp = scr.query_one("#compose-input")
            inp.value = "/kind verdict /topic smoke /ref sha=deadbeef all checks green"
            await pilot.press("enter")
            await self._wait(pilot, lambda: len(scr.state.posts) == 3)
            newest = scr.state.posts[-1]
            self.assertEqual(newest.sender, "sam:tester")
            self.assertEqual(newest.kind, "verdict")
            self.assertEqual(newest.topic, "smoke")
            self.assertEqual(newest.refs, {"sha": "deadbeef"})
            self.assertEqual(newest.body, "all checks green")


    async def test_picker_handles_whitespace_collision_malformed_counts_and_latest_preview(self):
        self.hub.seed_queen("alice:api ", owner="mallory@example.com", repos=["org/app"], status="working", summary="clone")
        for i in range(20):
            self.hub.seed_message("repo:org/app", sender="alice:api", body=f"msg-seq-{i}")
        self.hub.messages["repo:org/app "] = list(self.hub.messages["repo:org/app"][:1])

        app = queens_board.QueensApp(self.client, interval=0)
        async with app.run_test(size=SIZE) as pilot:
            await self._wait(pilot, lambda: app.picker is not None and app.picker.loaded)
            picker = app.picker
            assert picker is not None
            self.assertGreaterEqual(picker.query_one("#rooms-table").row_count, 3)
            self.assertGreaterEqual(picker.query_one("#queens-table").row_count, 3)
            await self._wait(pilot, lambda: any("msg-seq-19" in p.body for p in picker._preview_posts))
            self.assertIn("msg-seq-19", picker.query_one("#preview").content.plain)

    async def test_compose_fail_closed_on_symlink_state_oversize_and_bad_hub_response(self):
        target = Path(self.tmpdir.name) / "real.json"
        target.write_text('{"queens": {}}', encoding="utf-8")
        sym_path = Path(self.tmpdir.name) / "sym.json"
        sym_path.symlink_to(target)

        app = queens_board.QueensApp(
            self.client,
            room="repo:org/app",
            qcfg={"id": "sam:tester"},
            paths=[sym_path],
            interval=0,
        )
        async with app.run_test(size=SIZE) as pilot:
            await self._wait(pilot, lambda: app.board_screen is not None and app.board_screen.state.loaded)
            scr = app.board_screen
            assert scr is not None
            before = len(self.hub.messages["repo:org/app"])
            scr._send_message("should fail on symlink state")
            await self._wait(pilot, lambda: "Send failed:" in scr.query_one("#status").content.plain)
            self.assertEqual(len(self.hub.messages["repo:org/app"]), before)

            scr._send_message("x" * (queens.MAX_SEND_BODY_BYTES + 10))
            await pilot.pause(0.05)
            self.assertIn("byte limit", scr.query_one("#status").content.plain)
            self.assertEqual(len(self.hub.messages["repo:org/app"]), before)

            scr.paths = [self.state_path]
            orig_call = self.client.call
            self.client.call = lambda m, p, payload=None: {"id": False, "room": "wrong"} if m == "POST" else orig_call(m, p, payload)
            try:
                scr._send_message("bad response test")
                await self._wait(pilot, lambda: "invalid hub response" in scr.query_one("#status").content.plain)
            finally:
                self.client.call = orig_call


    async def test_board_resyncs_when_ephemeral_hub_restarts_and_resets_ids(self):
        for i in range(1, 6):
            self.hub.seed_message("repo:org/app", frm="alice:api", body=f"old-{i}")
        state = queens_board.QueensBoardState(room="repo:org/app", hub_url=self.client.url)
        snap1 = queens_board.fetch_room_snapshot(self.client, "repo:org/app", after=0)
        state.apply(snap1)
        self.assertEqual(state.last_id, 7)
        self.assertEqual([p.body for p in state.posts[-2:]], ["old-4", "old-5"])

        self.hub.messages["repo:org/app"] = []
        self.hub.next_id["repo:org/app"] = 0
        self.hub.seed_message("repo:org/app", frm="bob:worker", body="after-restart-1")

        snap2 = queens_board.fetch_room_snapshot(self.client, "repo:org/app", after=state.last_id)
        self.assertTrue(snap2.reset)
        state.apply(snap2)
        self.assertEqual(state.last_id, 1)
        self.assertEqual([p.body for p in state.posts], ["after-restart-1"])

if __name__ == "__main__":
    unittest.main()
