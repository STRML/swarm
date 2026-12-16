"""Pilot tests for `thebees board` room picker and its hand-off with ThebeesBoard."""
import time
import unittest
import uuid
from unittest import mock
from urllib.parse import urlparse

try:
    import fakeredis
    import redis
    import textual  # noqa: F401
except ImportError:  # pragma: no cover
    fakeredis = None

from thebees import board, store
try:
    from tests.e2e_isolation import isolate_redis_keys
    from tests.fast_textual import install as _install_fast_textual
    from tests.test_board import ROOM, SIZE
    from tests.test_worker_e2e import URL, redis_up
except ModuleNotFoundError:
    from e2e_isolation import isolate_redis_keys
    from fast_textual import install as _install_fast_textual
    from test_board import ROOM, SIZE
    from test_worker_e2e import URL, redis_up

_install_fast_textual()

HOUR_MS = 3_600_000


def seed(r, room, age_ms=0, count=2, title=None, present=0):
    base = int(time.time() * 1000) - age_ms
    for i in range(count):
        r.xadd(store.k_stream(room), {"from": "a", "to": "all", "body": f"m{i}", "kind": "msg"}, id=f"{base + i}-0")
    if title:
        r.hset(store.k_meta(room), "title", title)
    for i in range(present):
        r.set(store.k_presence(room, f"w{i}"), "now", ex=90)


def cell_text(app):
    table = app.active_table()
    return [[cell.plain for cell in table.get_row_at(i)] for i in range(table.row_count)]


async def settle(pilot, predicate, timeout=5):
    deadline = time.time() + timeout
    spins = 0
    while time.time() < deadline:
        if predicate():
            return
        await pilot.pause(None if spins < 3 else 0.003)
        spins += 1
    raise AssertionError("timed out waiting")


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class HiddenPickerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.r = fakeredis.FakeStrictRedis(decode_responses=True)
        seed(self.r, "thebees-new", age_ms=60_000, count=3, title="Epic 62", present=1)
        self.r.hset(store.k_member("thebees-new", "w0"), mapping={"role": "worker", "state": "working"})

    async def test_picker_under_a_board_does_no_work_and_wakes_on_return(self):
        app = board.ThebeesApp(self.r, room="thebees-new", picker_interval=0.05, board_interval=0)
        with mock.patch.object(store, "list_rooms", wraps=store.list_rooms) as listed:
            async with app.run_test(size=SIZE) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and app.screen.state.loaded)
                await pilot.pause(0.2)
                picker = app.screen_stack[0]
                await settle(pilot, lambda: not picker.polling)
                calls, frame = listed.call_count, picker.radar_frame
                await pilot.pause(0.25)
                self.assertEqual((listed.call_count, picker.radar_frame), (calls, frame))
                app.show_picker()
                await settle(pilot, lambda: listed.call_count > calls and picker.radar_frame != frame)
                self.assertEqual(picker.active_table().row_count, 1)


    async def test_picker_that_never_loaded_fills_as_soon_as_it_shows(self):
        app = board.ThebeesApp(self.r, room="thebees-new", picker_interval=60, board_interval=0)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen))
            await pilot.pause(0.05)
            app.show_picker()
            await settle(pilot, lambda: app.screen_stack[0].active_table().row_count == 1, timeout=1)


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class PickerDisplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.r = fakeredis.FakeStrictRedis(decode_responses=True)
        seed(self.r, "thebees-old", age_ms=30 * HOUR_MS, count=5, title="Epic 61")
        seed(self.r, "thebees-new", age_ms=60_000, count=3, title="Epic 62", present=2)

    def make_app(self):
        return board.RoomPicker(self.r, idle_hours=0, interval=0)

    async def load(self, app, pilot):
        app.apply(store.list_rooms(self.r))
        await pilot.pause()

    async def test_lists_rooms_newest_first(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertEqual(
                cell_text(app),
                [["thebees-new", "Epic 62", "3", "1m ago", "2"], ["thebees-old", "Epic 61", "5", "1d ago", "0"]],
            )

    async def test_a_refresh_keeps_the_hovered_row_and_the_scroll_position(self):
        for i in range(80):
            seed(self.r, f"thebees-{i:02}", age_ms=(i + 2) * HOUR_MS)
        app = self.make_app()
        async with app.run_test(size=(100, 30)) as pilot:
            await self.load(app, pilot)
            table = app.active_table()
            table.scroll_to(y=20, animate=False)
            await pilot.pause()
            await pilot.hover(table, offset=(5, 6))
            hovered, scroll, selected = table.hover_row, table.scroll_y, app.selected_name()
            self.assertGreater(hovered, 20)

            async def refresh(change):
                seed(self.r, *change[:1], **change[1])
                await self.load(app, pilot)
                await pilot.pause()
                self.assertEqual((table.hover_row, table.scroll_y, app.selected_name()), (hovered, scroll, selected))
                self.assertTrue(table._show_hover_cursor)

            rows = cell_text(app)
            self.r.set(store.k_presence("thebees-new", "late"), "now", ex=90)
            await self.load(app, pilot)
            self.assertEqual(cell_text(app), [[*rows[0][:4], "3"], *rows[1:]])
            self.assertEqual((table.hover_row, table.scroll_y), (hovered, scroll))
            await refresh(("thebees-40", {"age_ms": 0}))
            self.assertEqual(cell_text(app)[0][0], "thebees-40")
            await refresh(("thebees-brand-new", {"age_ms": 0}))
            self.assertEqual(table.row_count, 83)

    async def test_enter_opens_selected_room(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("down", "enter")
        self.assertEqual(app.return_value, "thebees-old")

    async def test_x_confirm_prompt_cancels_on_other_keys(self):
        app = self.make_app()
        with mock.patch.object(store, "clear_room") as clear:
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                await pilot.press("x", "enter")
                await pilot.pause()
                self.assertTrue(app.is_running)
                self.assertIsNone(app.pending)
                self.assertEqual(app.query_one("#status").content.plain, "cancelled")
        clear.assert_not_called()

    async def test_board_b_goes_back_to_picker(self):
        app = board.ThebeesBoard(self.r, ROOM, interval=0)
        async with app.run_test(size=SIZE) as pilot:
            await pilot.press("r", "left_square_bracket", "right_square_bracket")
            self.assertIs(app.screen, app.board)
            await pilot.press("b")
        self.assertEqual(app.return_value, board.PICKER)

    async def test_thebees_app_navigates_picker_and_board_without_restarting_app(self):
        aid = self.seed_archived()
        app = board.ThebeesApp(self.r, picker_interval=0, board_interval=0)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: isinstance(app.screen, board.PickerScreen) and len(app.screen.rooms) == 2)
            picker = app.screen
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and len(app.screen.state.posts) == 3)
            self.assertEqual(app.screen.state.room, "thebees-new")
            await pilot.press("escape")
            await pilot.pause()
            self.assertIs(app.screen, picker)
            await pilot.press("2")
            await pilot.pause()
            await pilot.press("enter")
            await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and app.screen.state.archived)
            self.assertEqual(app.screen.state.archive_id, aid)
            await pilot.press("escape")
            await pilot.pause()
            self.assertIs(app.screen, picker)
            self.assertTrue(picker.show_archived)

    async def test_the_tab_title_follows_the_room_on_screen(self):
        aid = self.seed_archived()
        app = board.ThebeesApp(self.r, picker_interval=0, board_interval=0)
        with mock.patch.object(app, "write_terminal") as written:
            async with app.run_test(size=SIZE) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, board.PickerScreen) and len(app.screen.rooms) == 2)
                await pilot.press("enter")
                await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen))
                await pilot.press("escape")
                await pilot.pause()
                app.open_room(archive_id=aid)
                await pilot.pause()
        self.assertEqual(
            [call.args[0] for call in written.call_args_list],
            [f"\x1b]2;🐝 {name}\x07" for name in
             ("thebees", "thebees-new", "thebees", f"{store.archive_room_name(aid)} (archived)")],
        )

    async def test_thebees_app_started_on_room_switches_to_picker_on_escape(self):
        app = board.ThebeesApp(self.r, room="thebees-new", picker_interval=0, board_interval=0)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and len(app.screen.state.posts) == 3)
            await pilot.press("escape")
            await settle(pilot, lambda: isinstance(app.screen, board.PickerScreen) and len(app.screen.rooms) == 2)
            self.assertTrue(app.is_running)

    async def test_room_keys_keep_board_view_and_switch_to_filtered_live_rooms(self):
        aid = self.seed_archived()
        app = board.ThebeesApp(self.r, room="thebees-new", picker_interval=0, board_interval=0)
        with mock.patch.object(app, "set_tab_title") as title:
            async with app.run_test(size=SIZE) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and app.screen.state.loaded)
                await pilot.press("m", "r", "left_square_bracket", "right_square_bracket")
                self.assertEqual(app.screen.query_one("#compose-input").value, "r[]")
                await pilot.press("escape")
                await pilot.press("v", "1", "z")
                self.assertTrue(app.screen.state.hive_full)
                await pilot.press("right_square_bracket")
                await settle(pilot, lambda: app.screen.state.room == "thebees-old" and app.screen.state.loaded)
                self.assertIn("thebees-old", app.screen.query_one("#header").content.plain)
                self.assertEqual((app.screen.state.view, app.screen.state.hive_full, app.screen.state.focus),
                                 ("hive", True, "roster"))
                self.assertEqual(len(app.screen_stack), 2)
                title.assert_called_with("thebees-old")
                await pilot.press("left_square_bracket")
                await settle(pilot, lambda: app.screen.state.room == "thebees-new" and app.screen.state.loaded)
                await pilot.press("v", "tab", "k", "z")
                self.assertTrue(app.screen.state.zoom)
                self.assertFalse(app.screen.state.follow)
                self.r.xadd(store.k_stream("thebees-old"), {"from": "a", "to": "all", "body": "new unread"})
                await pilot.press("r")
                table = app.screen.query_one("#switch-rooms")
                await settle(pilot, lambda: table.row_count == 2)
                cells = [[cell.plain for cell in table.get_row_at(i)] for i in range(table.row_count)]
                self.assertIn("thebees-new", next(row[0] for row in cells if row[0].startswith("●")))
                self.assertIn("+1", next(row[2] for row in cells if "thebees-old" in row[0]))
                await pilot.press("6", "1")
                self.assertEqual(table.row_count, 1)
                await pilot.press("enter")
                await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen)
                             and app.screen.state.room == "thebees-old" and app.screen.state.loaded)
                self.assertFalse(app.screen.state.zoom)
                self.assertTrue(app.screen.state.follow)
                self.assertEqual(app.screen.state.selected_post().body, "new unread")

                await pilot.press("b")
                await settle(pilot, lambda: isinstance(app.screen, board.PickerScreen))
                app.open_room(archive_id=aid)
                await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and app.screen.state.archive_id == aid)
                archived = app.screen
                await pilot.press("left_square_bracket", "right_square_bracket")
                self.assertIs(app.screen, archived)
                await pilot.press("r")
                await settle(pilot, lambda: bool(app.screen.query("#switch-rooms")))
                await pilot.press("escape")
                await settle(pilot, lambda: app.screen is archived)
                await pilot.press("r")
                await settle(pilot, lambda: bool(app.screen.query("#switch-rooms"))
                             and app.screen.query_one("#switch-rooms").row_count == 2)
                await pilot.press("down", "enter")
                await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and app.screen.state.room == "thebees-new")

    async def test_switching_through_fifty_rooms_only_polls_the_current_board(self):
        for index in range(48):
            seed(self.r, f"room-{index}", age_ms=(index + 1) * 61_000, count=1)
        app = board.ThebeesApp(self.r, room="thebees-new", picker_interval=0, board_interval=0.02)
        order = [row["room"] for row in store.list_rooms(self.r)]
        with mock.patch.object(board, "fetch", wraps=board.fetch) as fetch:
            async with app.run_test(size=(80, 28)) as pilot:
                await settle(pilot, lambda: isinstance(app.screen, board.BoardScreen) and app.screen.state.loaded)
                for name in order[1:]:
                    old = app.screen
                    await pilot.press("right_square_bracket")
                    await settle(pilot, lambda: app.screen.state.room == name and not old.is_attached)
                self.assertEqual(len(app.screen_stack), 2)
                start = fetch.call_count
                await settle(pilot, lambda: fetch.call_count >= start + 4)
                self.assertEqual({call.args[1] for call in fetch.call_args_list[start:]}, {order[-1]})

    async def test_force_hint_uses_thebees_cli(self):
        app = board.RoomPicker(self.r, idle_hours=0, interval=0, url="redis://h:6379/3")
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            app.finish("thebees-new", {"status": "present", "present": 2}, "clear")
            self.assertIn("thebees --url redis://h:6379/3 clear --room thebees-new --force",
                          app.query_one("#status").content.plain)

    async def test_a_twice_force_archives_when_members_present(self):
        app = self.make_app()
        responses = [
            {"status": "present", "present": 2},
            {"status": "ok", "archive_id": "thebees-new:123", "keys": 3, "room": "thebees-new"},
        ]
        with mock.patch.object(store, "archive_room", side_effect=responses) as arch:
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                await pilot.press("a")
                await pilot.pause()
                self.assertEqual(arch.call_count, 1)
                self.assertFalse(arch.call_args.kwargs.get("force", False))
                self.assertEqual(app.pending_archive, "thebees-new")
                self.assertIsNone(app.pending)
                self.assertEqual(
                    app.query_one("#status").content.plain,
                    'Force archive "thebees-new" (2 members present)? press a again to confirm, esc cancels',
                )
                # Prompt survives background refreshes and row reordering while thebees-new stays selected.
                await self.load(app, pilot)
                self.assertEqual(app.pending_archive, "thebees-new")
                seed(self.r, "thebees-old", age_ms=0, count=1)
                await self.load(app, pilot)
                self.assertEqual(app.selected_name(), "thebees-new")
                self.assertEqual(app.pending_archive, "thebees-new")
                await pilot.press("a")
                await pilot.pause()
                self.assertEqual(arch.call_count, 2)
                self.assertTrue(arch.call_args.kwargs.get("force"))
                self.assertIsNone(app.pending_archive)
                self.assertIn("archived thebees-new", app.query_one("#status").content.plain)

    async def test_force_archive_prompt_cancels_on_other_keys_and_cursor_move(self):
        app = self.make_app()
        with (
            mock.patch.object(store, "archive_room", return_value={"status": "present", "present": 2}) as arch,
            mock.patch.object(store, "clear_room") as clear,
        ):
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                for key in ("escape", "y", "x", "enter", "z"):
                    await pilot.press("a", key)
                    await pilot.pause()
                    self.assertTrue(app.is_running)
                    self.assertIsNone(app.pending_archive)
                    self.assertIsNone(app.pending)
                    self.assertEqual(app.query_one("#status").content.plain, "cancelled")
                clear.assert_not_called()
                self.assertTrue(all(not call.kwargs.get("force", False) for call in arch.call_args_list))

                # Arrow keys at list boundaries still cancel pending_archive; pressing a again starts unforced.
                await pilot.press("a")
                await pilot.pause()
                self.assertEqual(app.pending_archive, "thebees-new")
                await pilot.press("up")
                await pilot.pause()
                self.assertIsNone(app.pending_archive)
                self.assertEqual(app.selected_name(), "thebees-new")
                self.assertEqual(app.query_one("#status").content.plain, "cancelled")
                await pilot.press("a")
                await pilot.pause()
                self.assertEqual(arch.call_args.args[1], "thebees-new")
                self.assertFalse(arch.call_args.kwargs.get("force", False))

                # Moving cursor to another room cancels pending_archive; pressing a there starts unforced.
                await pilot.press("down")
                await pilot.pause()
                self.assertIsNone(app.pending_archive)
                self.assertEqual(app.selected_name(), "thebees-old")
                self.assertEqual(app.query_one("#status").content.plain, "cancelled")
                await pilot.press("a")
                await pilot.pause()
                self.assertEqual(arch.call_args.args[1], "thebees-old")
                self.assertFalse(arch.call_args.kwargs.get("force", False))

                # Down arrow at the bottom boundary also cancels pending_archive and clear prompts.
                await pilot.press("down")
                await pilot.pause()
                self.assertIsNone(app.pending_archive)
                self.assertEqual(app.query_one("#status").content.plain, "cancelled")
                await pilot.press("x", "down")
                await pilot.pause()
                self.assertIsNone(app.pending)
                self.assertEqual(app.query_one("#status").content.plain, "cancelled")

                # Pressing a while clear prompt is active cancels clear without archiving.
                before_calls = arch.call_count
                await pilot.press("x", "a")
                await pilot.pause()
                self.assertIsNone(app.pending)
                self.assertIsNone(app.pending_archive)
                self.assertEqual(app.query_one("#status").content.plain, "cancelled")
                self.assertEqual(arch.call_count, before_calls)

    def seed_archived(self, room="thebees-past", title="Past run", messages=4):
        stamp = int(time.time() * 1000) - 3600_000
        aid = f"{room}:{stamp}"
        for i in range(messages):
            self.r.xadd(
                store.archive_stream(aid),
                {"from": "a", "to": "all", "body": f"m{i}", "kind": "msg"},
                id=f"{stamp - 10_000 + i}-0",
            )
        self.r.hset(store.archive_meta(aid), "title", title)
        self.r.expire(store.archive_stream(aid), 3 * 86400)
        return aid

    async def test_tabs_switch_between_live_and_archived_and_enter_opens_archive(self):
        aid = self.seed_archived()
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: len(app.rooms) == 2 and len(app.archived) == 1)
            tabs = app.query_one("#tabs", board.TabbedContent)
            self.assertEqual(tabs.get_tab("live").label.plain, "Live (2)")
            self.assertEqual(tabs.get_tab("archived").label.plain, "Archived (1)")
            self.assertIn("1 archived", app.query_one("#header").content.plain)
            # Keybind slots stay in the exact same predictable positions across tabs
            live_parts = board.PICKER_HINTS.split(" · ")
            arch_parts = board.ARCHIVE_PICKER_HINTS.split(" · ")
            self.assertEqual(len(live_parts), len(arch_parts))
            self.assertEqual(live_parts[:2], arch_parts[:2])
            self.assertEqual(live_parts[-3:], arch_parts[-3:])
            await pilot.press("2")
            await pilot.pause()
            self.assertTrue(app.show_archived)
            self.assertEqual(app.focused.id, "rooms-archived")
            self.assertIn("u restore", app.query_one("#hints").content.plain)
            rows = cell_text(app)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][:3], ["thebees-past", "Past run", "4"])
            await pilot.press("1")
            await pilot.pause()
            self.assertFalse(app.show_archived)
            self.assertEqual(app.focused.id, "rooms-live")
            await pilot.press("tab")
            await pilot.pause()
            self.assertTrue(app.show_archived)
            await pilot.press("enter")
        self.assertEqual(app.return_value, ("archive", aid))

    async def test_question_mark_opens_help_and_survives_poll_and_cancels_clear(self):
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("x", "?")
            await pilot.pause()
            self.assertIsNone(app.pending)
            self.assertNotIsInstance(app.screen, board.HelpModal)
            await pilot.press("?")
            await pilot.pause()
            self.assertIsInstance(app.screen, board.HelpModal)
            self.assertIn("thebees rooms · help", app.screen.query_one("#help-box").content.plain)
            # Background poll arriving while HelpModal is open must not raise NoMatches
            app.apply(store.list_rooms(self.r), archived=[])
            await pilot.press("escape")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, board.HelpModal)

    async def test_loading_indicator_zero_live_wording_and_auto_archive_tab(self):
        self.r.flushall()
        aid = self.seed_archived()
        app = self.make_app()
        with mock.patch.object(app, "poll"):
            async with app.run_test(size=SIZE) as pilot:
                await pilot.pause()
                self.assertIn("loading...", app.query_one("#header").content.plain)
                self.assertEqual(app.query_one("#status").content.plain, "Loading rooms...")
                app.apply([], archived=store.list_archived(self.r))
                await pilot.pause()
                header = app.query_one("#header").content.plain
                self.assertIn("0 live", header)
                self.assertNotIn("0 lives", header)
                self.assertIn("1 archived", header)
                self.assertTrue(app.show_archived)
                self.assertEqual(app.selected_name(), aid)

    async def test_picker_preview_slash_filter_unread_and_working_pill(self):
        self.r.hset(store.k_member("thebees-new", "w0"), mapping={"role": "worker", "state": "working"})
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: len(app.rooms) == 2)
            # Active working pill in Present column
            self.assertIn("● 1/2", cell_text(app)[0][4])
            # Preview pane shows selected room's messages and sits above the footer on screen
            await settle(pilot, lambda: "thebees-new" in app.query_one("#preview").content.plain)
            self.assertIn("m0", app.query_one("#preview").content.plain)
            self.assertLessEqual(app.query_one("#preview-sec").region.bottom, app.query_one("#bottom").region.y)
            # Incoming post shows unread +1 badge
            self.r.xadd(store.k_stream("thebees-new"), {"from": "w0", "to": "all", "body": "fresh", "kind": "msg"})
            app.apply(store.list_rooms(self.r), archived=[], working=store.working_counts(self.r))
            await pilot.pause()
            self.assertIn("+1", cell_text(app)[0][2])
            # `/` live filter narrows table
            await pilot.press("/")
            await pilot.pause()
            await pilot.press("6", "1")
            await pilot.pause()
            self.assertEqual([row[0] for row in cell_text(app)], ["thebees-old"])
            await pilot.press("enter")
            await pilot.pause()
            self.assertFalse(app.query_one("#picker-search").display)
            self.assertEqual([row[0] for row in cell_text(app)], ["thebees-old"])
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(len(cell_text(app)), 2)

    async def test_preview_grows_and_tails_wrapped_posts_with_a_compact_roster(self):
        room = "thebees-new"
        for name, state, present in (("lead", "working", True), ("worker", "waiting", True),
                                     ("gone", "working", False), ("retired", "retired", False)):
            self.r.hset(store.k_member(room, name), mapping={"state": state})
            if present:
                self.r.set(store.k_presence(room, name), "now", ex=90)
        for i in range(30):
            self.r.xadd(store.k_stream(room), {
                "from": "lead", "to": "all", "body": f"**headline {i}**\nsecond\nthird\nextra", "kind": "msg",
            })
        app = self.make_app()
        async with app.run_test(size=(80, 24)) as pilot:
            preview = app.query_one("#preview")
            await settle(pilot, lambda: "headline 29" in preview.content.plain)
            for height in (24, 55, 80):
                await pilot.resize_terminal(80, height)
                await settle(
                    pilot,
                    lambda h=height: abs(app.query_one("#preview-sec").size.height - h * 0.4) <= 1
                    and len(preview.content.plain.splitlines()) == preview.content_size.height,
                )
                rows = preview.content.plain.splitlines()
                self.assertEqual(rows[-3:], ["headline 29", "second", "third"])
                headline = preview.content.plain.index("headline 29")
                self.assertTrue(any(span.start == headline and span.style == "bold" for span in preview.content.spans))
                self.assertNotIn("extra", preview.content.plain)
                self.assertIn("● lead", rows[1])
                self.assertIn("◐ worker", rows[1])
                self.assertIn("✕ gone", rows[1])
                self.assertIn("1 retired", rows[1])
                self.assertGreaterEqual(app.active_table().size.height, 7)
                self.assertAlmostEqual(app.query_one("#preview-sec").size.height, height * 0.4, delta=1)
            await pilot.resize_terminal(80, 22)
            await pilot.press("/")
            await pilot.pause()
            self.assertGreaterEqual(app.active_table().size.height, 7)  # six room rows plus column headers
            await pilot.resize_terminal(80, 21)
            await pilot.pause()
            self.assertFalse(app.query_one("#preview-sec").display)


@unittest.skipUnless(fakeredis is not None and redis_up(), "needs textual and a local Redis")
class PickerWritesE2E(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prefix = isolate_redis_keys(self)
        self.r = redis.Redis.from_url(URL, decode_responses=True)
        self.sweep_r = redis.Redis.from_url(urlparse(URL)._replace(path="/14").geturl(), decode_responses=True)
        self.tag = "swt-" + uuid.uuid4().hex[:8]
        self.rooms = {name: f"{self.tag}-{name}" for name in ("idle", "busy", "fresh")}

    def tearDown(self):
        for client in (self.r, self.sweep_r):
            for key in client.scan_iter(match=f"{self.prefix}:*:{self.tag}*"):
                client.delete(key)

    def make_app(self, idle_hours=0, r=None):
        return board.RoomPicker(r or self.r, idle_hours=idle_hours, interval=0)

    async def select(self, app, pilot, room):
        app.apply(store.list_rooms(self.r))
        await pilot.pause()
        app.active_table().move_cursor(row=[row["room"] for row in app.rooms].index(room))
        await pilot.pause()

    async def test_a_archives_selected_room(self):
        room = self.rooms["fresh"]
        seed(self.r, room)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.select(app, pilot, room)
            await pilot.press("a")
            await settle(pilot, lambda: room not in [row["room"] for row in app.rooms])
            self.assertIn("archived", app.query_one("#status").content.plain)
        self.assertEqual(self.r.exists(store.k_stream(room)), 0)

    async def test_a_twice_force_archives_room_with_present_members(self):
        room = self.rooms["busy"]
        seed(self.r, room, present=2)
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.select(app, pilot, room)
            await pilot.press("a")
            await settle(pilot, lambda: app.pending_archive == room and app.pending is None and not app.picker.polling)
            self.assertEqual(self.r.exists(store.k_stream(room)), 1)
            self.assertEqual(app.pending_archive, room)
            self.assertIn("press a again", app.query_one("#status").content.plain)
            await pilot.press("a")
            await settle(pilot, lambda: room not in [row["room"] for row in app.rooms])
            self.assertIn("archived", app.query_one("#status").content.plain)
        self.assertEqual(self.r.exists(store.k_stream(room)), 0)
        self.assertEqual(list(self.r.scan_iter(match=store.k_presence(room, "*"))), [])
        self.assertIn(room, [store.archive_room_name(row["archive_id"]) for row in store.list_archived(self.r)])

    async def test_x_then_y_clears_selected_room(self):
        room = self.rooms["fresh"]
        seed(self.r, room, title="t")
        self.r.set(store.k_cursor(room, "w1"), "0-0")
        app = self.make_app()
        async with app.run_test(size=SIZE) as pilot:
            await self.select(app, pilot, room)
            await pilot.press("x", "y")
            await settle(pilot, lambda: room not in [row["room"] for row in app.rooms])
        prefix = store.key_prefix()
        self.assertEqual(list(self.r.scan_iter(match=f"{prefix}:*:{room}*")), [])

    async def test_u_restores_and_x_y_deletes_archived_room(self):
        room1, room2 = self.rooms["fresh"], self.rooms["idle"]
        seed(self.r, room1, title="Restore me")
        seed(self.r, room2, title="Delete me")
        aid1 = store.archive_room(self.r, room1, 3600)["archive_id"]
        aid2 = store.archive_room(self.r, room2, 3600)["archive_id"]
        app = board.RoomPicker(self.r, idle_hours=0, interval=0, show_archived=True)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: {row["archive_id"] for row in app.archived} >= {aid1, aid2})
            table = app.active_table()
            table.move_cursor(row=[row["archive_id"] for row in app.archived].index(aid1))
            await pilot.press("u")
            await settle(pilot, lambda: aid1 not in [row["archive_id"] for row in app.archived])
            self.assertEqual(self.r.exists(store.k_stream(room1)), 1)
            self.assertIn("restored", app.query_one("#status").content.plain)
            table.move_cursor(row=[row["archive_id"] for row in app.archived].index(aid2))
            await pilot.press("x", "y")
            await settle(pilot, lambda: aid2 not in [row["archive_id"] for row in app.archived])
            self.assertEqual(self.r.exists(store.archive_stream(aid2)), 0)
            self.assertEqual(self.r.exists(store.k_stream(room2)), 0)

    async def test_opening_picker_sweeps_idle_rooms_without_touching_present(self):
        if self.sweep_r.dbsize():
            self.skipTest("db 14 is not empty")
        seed(self.sweep_r, self.rooms["idle"], age_ms=8 * HOUR_MS)
        seed(self.sweep_r, self.rooms["busy"], age_ms=8 * HOUR_MS, present=1)
        seed(self.sweep_r, self.rooms["fresh"])
        app = self.make_app(idle_hours=6, r=self.sweep_r)
        async with app.run_test(size=SIZE) as pilot:
            await settle(pilot, lambda: self.rooms["idle"] in app.notes)
            names = [row["room"] for row in app.rooms]
            self.assertNotIn(self.rooms["idle"], names)
            self.assertIn(self.rooms["busy"], names)
            self.assertIn(self.rooms["fresh"], names)


if __name__ == "__main__":
    unittest.main()
