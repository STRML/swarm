"""Personalities: stable traits, distinct looks, and rare actions that come from the clock alone."""
import colorsys
import itertools
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

try:
    import fakeredis
except ImportError:  # pragma: no cover
    fakeredis = None

from rich.cells import cell_len

from thebees import board, hive, personality
try:
    from tests.test_board import ROOM, SIZE, BoardCase
    from tests.test_hive import make_state, widths
except ModuleNotFoundError:
    from test_board import ROOM, SIZE, BoardCase
    from test_hive import make_state, widths

NAMES = [f"member-{i}" for i in range(60)]
VENDORS = (
    ("claude", "claude-sonnet-5-5"), ("codex", "gpt-6.2-sol"), ("omp", "glm-5.3-flash"),
    ("agy", "gemini-4-neon-high"), ("omp", "deepseek/deepseek-flash"),
)


def crowd(count, status="working", vendors=VENDORS, track=None):
    st = board.BoardState("hour")
    st.members = {"boss": {"role": "coordinator", "state": "working", "present": True, "model": "claude-opus-5-5"}}
    for i in range(count):
        harness, model = vendors[i % len(vendors)]
        st.members[f"m{i:02}"] = {
            "role": "worker", "harness": harness, "model": model, "state": status, "present": status != "gone",
            **({"track": track(i)} if track else {}),
        }
    st.loaded = True
    st.assign_colors()
    return st


def contrast(color):
    def light(value):
        value /= 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = (light(int(color[i:i + 2], 16)) for i in (1, 3, 5))
    background = (0.2126 * light(0x0B) + 0.7152 * light(0x0E) + 0.0722 * light(0x14))
    own = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return (own + 0.05) / (background + 0.05)


class TraitTests(unittest.TestCase):
    def test_traits_are_the_same_in_another_process_with_another_hash_seed(self):
        probe = (
            "import json, sys; from thebees import personality as p; "
            "print(json.dumps([p.person('r', n) for n in ('a', 'bee', 'zoë', '')]))"
        )
        src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        runs = [
            json.loads(subprocess.run(
                [sys.executable, "-c", probe], capture_output=True, text=True, check=True,
                env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": src},
            ).stdout)
            for seed in ("1", "2")
        ]
        here = json.loads(json.dumps([personality.person("r", n) for n in ("a", "bee", "zoë", "")]))
        self.assertEqual(runs[0], runs[1])
        self.assertEqual(runs[0], here)

    def test_a_room_and_a_name_each_change_the_traits(self):
        self.assertEqual(personality.person("r", "a"), personality.person("r", "a"))
        self.assertNotEqual(personality.person("r", "a").seed, personality.person("s", "a").seed)
        self.assertNotEqual(personality.person("r", "a").seed, personality.person("r", "b").seed)

    def test_every_trait_value_turns_up_among_a_crowd(self):
        crowd_ = [personality.person("r", f"n{i}") for i in range(400)]
        for field, values in (
            ("temper", range(len(personality.TEMPERS))), ("pace", personality.PACES), ("posture", range(3)),
            ("blink", personality.BLINKS), ("faces", (0, 1)), ("mark", range(len(personality.MARKS))),
            ("accent", range(len(personality.ACCENTS))), ("dress", range(len(personality.ACCESSORIES))),
        ):
            self.assertEqual({getattr(who, field) for who in crowd_}, set(values), field)

    def test_the_coordinator_keeps_its_crown_alone(self):
        who = personality.person("r", "boss")
        self.assertEqual(personality.accessory(who, None, 14, coordinator=True), 0)
        st = crowd(3)
        self.assertEqual(st.accessory("boss"), 0)
        queen = hive.dressed(False, False, 0, 0, False)
        self.assertEqual(queen, hive.BEE)

    def test_members_that_share_a_tint_never_share_an_accessory(self):
        for span in (8, 14):
            looks = [(slot % span, personality.accessory(personality.person("r", "x"), slot, span)) for slot in range(span * 8)]
            self.assertEqual(len(set(looks)), len(looks), span)

    def test_a_dozen_members_of_one_vendor_all_look_different_on_cards_and_in_the_hive(self):
        for vendors in ((VENDORS[0],), (VENDORS[1],), (VENDORS[3],), VENDORS):
            st = crowd(12, vendors=vendors)
            names = st.active()[1:]
            spec = board.AVATARS[board.vendor_of(st.info(names[0]))]
            cards = [(board.avatar_color(st, n, spec), st.accessory(n, len(spec["colors"]))) for n in names]
            tints = {n: (st.color(n), st.accessory(n)) for n in names}
            if len(vendors) == 1:
                self.assertEqual(len(set(cards)), 12, vendors)
            self.assertEqual(len(set(tints.values())), 12, vendors)

    def test_vendor_tints_stay_in_their_family_apart_from_each_other_and_readable(self):
        for vendor, spec in board.AVATARS.items():
            tints = spec["colors"]
            self.assertEqual(len(set(tints)), len(tints), vendor)
            for tint in tints:
                self.assertGreaterEqual(contrast(tint), 4.5, (vendor, tint))
            hues = [colorsys.rgb_to_hls(*(int(t[i:i + 2], 16) / 255 for i in (1, 3, 5)))[0] for t in tints]
            if hues:
                span = max(abs((h - hues[0] + 0.5) % 1 - 0.5) for h in hues)
                self.assertLess(span, 0.09, vendor)
        self.assertEqual(len(set(board.PALETTE)), len(board.PALETTE))
        for color in (*board.PALETTE, *personality.ACCENTS, *(a.color for a in personality.ACTIONS.values())):
            self.assertGreaterEqual(contrast(color), 4.5, color)

    def test_an_accent_never_blends_into_the_body(self):
        for body in board.PALETTE:
            for pick in range(len(personality.ACCENTS)):
                accent = personality.accent_for(body, pick)
                hue = colorsys.rgb_to_hls(*(int(body[i:i + 2], 16) / 255 for i in (1, 3, 5)))
                other = colorsys.rgb_to_hls(*(int(accent[i:i + 2], 16) / 255 for i in (1, 3, 5)))
                self.assertTrue(other[2] < 0.2 or hue[2] < 0.2 or abs((hue[0] - other[0] + 0.5) % 1 - 0.5) > 0.08, (body, accent))

    def test_pace_never_stalls_a_four_frame_loop(self):
        for who in {personality.person("r", f"n{i}") for i in range(80)}:
            self.assertGreaterEqual(len({personality.beat(who, f) % 4 for f in range(4)}), 3)


class RareActionTests(unittest.TestCase):
    def hour(self, status, names=NAMES, step=0.2):
        """{name: [(second, action)]} for the actions a member starts in a simulated hour."""
        started = {}
        for name in names:
            who = personality.person("hour", name)
            previous, found = None, []
            for i in range(int(3600 / step)):
                now = 1_700_000_000 + i * step
                moment = personality.moment(who, status, now)
                action = moment.action if moment else None
                if action and action is not previous:
                    found.append((now, action))
                previous = action
            started[name] = found
        return started

    def test_working_and_waiting_members_act_every_few_minutes_and_rarely_do_the_rare_things(self):
        for status, common, rare in (("working", "hum", "twirl"), ("waiting", "stir", "shine")):
            found = self.hour(status)
            counts = [len(acts) for acts in found.values()]
            mean = sum(counts) / len(counts)
            self.assertTrue(9 <= mean <= 18, (status, mean))
            self.assertGreater(min(counts), 0, status)
            by_name = {}
            for acts in found.values():
                for _, action in acts:
                    by_name[action.emote] = by_name.get(action.emote, 0) + 1
            total = sum(by_name.values())
            self.assertGreater(by_name[personality.ACTIONS[common].emote], 0.25 * total, status)
            self.assertLess(by_name.get(personality.ACTIONS[rare].emote, 0), 0.08 * total, status)
            self.assertLess(by_name.get(personality.ACTIONS["shine"].emote, 0), 0.08 * total, status)
            gaps = [b - a for acts in found.values() for (a, _), (b, _) in zip(acts, acts[1:])]
            self.assertGreaterEqual(min(gaps), personality.STEP * 4)
            self.assertTrue(120 <= sum(gaps) / len(gaps) <= 480, status)

    def test_each_state_has_its_own_actions(self):
        working = {a.emote for acts in self.hour("working", NAMES[:20]).values() for _, a in acts}
        waiting = {a.emote for acts in self.hour("waiting", NAMES[:20]).values() for _, a in acts}
        self.assertTrue(working - waiting)
        self.assertTrue(waiting - working)
        self.assertNotIn("♪", waiting)
        self.assertNotIn("♥", working)

    def test_gone_and_retired_members_never_act(self):
        for status in ("blocked", "gone", "retired", "unknown"):
            for name in NAMES[:10]:
                who = personality.person("hour", name)
                self.assertFalse(any(personality.moment(who, status, 1_700_000_000 + i * 1.7) for i in range(2000)))

    def test_the_same_time_always_gives_the_same_moment_in_any_order(self):
        who = personality.person("hour", "member-3")
        times = [1_700_000_000 + i * 0.37 for i in range(3000)]
        forward = [personality.moment(who, "working", t) for t in times]
        personality.plan.cache_clear()
        backward = [personality.moment(who, "working", t) for t in reversed(times)][::-1]
        self.assertEqual(forward, backward)
        self.assertTrue(any(forward))

    def test_members_are_staggered(self):
        starts = set()
        busy = []
        for i in range(2000):
            now = 1_700_000_000 + i * 0.5
            busy.append(sum(bool(personality.moment(personality.person("hour", n), "working", now)) for n in NAMES))
        for n in NAMES:
            who = personality.person("hour", n)
            for bucket in range(40):
                found = personality.plan(who.seed, who.temper, 0, 4_000_000 + bucket)
                if found:
                    starts.add(round(found[1], 1))
        self.assertLess(max(busy), 0.4 * len(NAMES))
        self.assertGreater(len(starts), 20)

    def test_a_pose_is_a_small_step_and_an_action_fits_its_bucket(self):
        for name, action in personality.ACTIONS.items():
            self.assertLess(len(action.steps) * personality.STEP, personality.BUCKET / 4, name)
            self.assertEqual(cell_len(action.emote), 1, name)
            for pose in action.steps:
                self.assertIsInstance(pose.up, bool)


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class DrawingTests(unittest.TestCase):
    def active_times(self, who, status, count=6):
        """Times in the first buckets when this member is mid action, and times when it is not."""
        busy, still = [], []
        for i in range(int(2400 / 0.35)):
            now = 1_700_000_000 + i * 0.35
            (busy if personality.moment(who, status, now) else still).append(now)
        return busy[:count], still[:count]

    def test_every_hive_frame_has_its_exact_size_while_members_act(self):
        for count, cols, rows in ((12, 118, 44), (30, 170, 50), (30, 60, 12), (0, 118, 18), (1, 40, 12)):
            st = crowd(count, track=lambda i: f"Track {i % 5}")
            scene = hive.build(st, cols, rows)
            if scene is None:
                continue
            for start in range(0, 600, 7):
                st.frame = start % board.AVATAR_LOOP
                frame = scene.frame(st, 1_700_000_000 + start * 0.9)
                self.assertEqual([sum(s.cell_length for s in row) for row in frame], [cols] * rows, (count, cols, rows))

    def test_a_hive_frame_is_a_function_of_the_state_and_the_time(self):
        st = crowd(12, track=lambda i: f"Track {i % 3}")
        scene = hive.build(st, 118, 44)
        for now in (1_700_000_000.0, 1_700_000_031.4, 1_700_000_222.2):
            self.assertEqual(scene.frame(st, now), scene.frame(st, now))

    def test_a_rare_action_changes_the_hive_and_the_card_only_while_it_lasts(self):
        st = crowd(1, track=lambda i: "T")
        name = "m00"
        for status in ("working", "waiting"):
            st.members[name]["state"] = status
            st.members["boss"]["state"] = "gone"
            st.members["boss"]["present"] = False
            who = st.person(name)
            busy, still = self.active_times(who, status)
            self.assertTrue(busy and still)
            scene = hive.build(st, 118, 44)
            plain = {now: scene.frame(st, now) for now in still[:1]}
            for now in busy:
                moved = scene.frame(st, now)
                self.assertNotEqual(moved, plain[still[0]], status)
            cards = {tuple(t.plain for t in board.avatar_lines(st, name, 0, now=now)) for now in busy}
            calm = tuple(t.plain for t in board.avatar_lines(st, name, 0, now=still[0]))
            self.assertTrue(any(card != calm for card in cards), status)

    def test_gone_and_retired_members_stand_still_whatever_the_time(self):
        for state in ("gone", "retired"):
            st = crowd(6, status=state, track=lambda i: "T")
            st.members["boss"].update(state="gone", present=False)
            for name in st.members:
                st.members[name]["verified"] = "x"
            scene = hive.build(st, 118, 44)
            frames = {tuple(tuple(row) for row in scene.frame(st, 1_700_000_000 + i * 1.9)) for i in range(300)}
            self.assertEqual(len(frames), 1, state)
            cards = {
                tuple((t.plain, tuple(t.spans)) for t in board.avatar_lines(st, "m00", 5, now=1_700_000_000 + i * 1.9))
                for i in range(300)
            }
            self.assertEqual(len(cards), 1, state)

    def test_cards_stay_four_lines_of_five_cells_in_every_state_and_pose(self):
        for status in ("working", "waiting", "blocked", "gone", "retired"):
            st = crowd(16, status=status)
            for name in st.active():
                for i in range(120):
                    lines = board.avatar_lines(st, name, i % board.AVATAR_LOOP, now=1_700_000_000 + i * 0.7)
                    self.assertEqual(len(lines), board.CARD_LINES)
                    self.assertEqual({cell_len(line.plain) for line in lines}, {board.AVATAR_WIDTH}, (name, status))

    def test_blocked_sprite_is_warm_and_ignores_post_glow_in_cards_and_hive(self):
        now = 1_700_000_000.0
        st = crowd(8, status="blocked", track=lambda i: "T")
        st.members["boss"].update(state="gone", present=False)
        scene = hive.build(st, 118, 44)

        def card(name, frame):
            return [line.plain + str(line.spans) + str(line.style) for line in board.avatar_lines(st, name, frame, now)]

        unlit_card = card("m00", 0)
        unlit_hive = scene.frame(st, now)
        st.recent_speakers["m00"] = now - 0.1
        st.frame = 3
        self.assertEqual(card("m00", 3), unlit_card)
        self.assertEqual(scene.frame(st, now), unlit_hive)
        self.assertIn(hive.BLOCKED_HEX, "".join(unlit_card))

        for state in ("waiting", "gone"):
            st.members["m00"]["state"] = state
            self.assertNotEqual(card("m00", 0), unlit_card)

    def test_an_accessory_shows_on_the_card_and_in_the_hive(self):
        st = crowd(8, track=lambda i: "T")
        glyphs = {
            name: "".join(t.plain for t in board.avatar_lines(st, name, 0))
            for name in st.active()[1:]
        }
        worn = {name: st.accessory(name, len(board.AVATARS[board.vendor_of(st.info(name))]["colors"]) or None) for name in glyphs}
        for name, index in worn.items():
            if index:
                self.assertIn(personality.CARD_GLYPHS[index], glyphs[name], name)
        looks = {hive.dressed(False, False, st.person(n).mark, st.accessory(n), False) for n in st.active()[1:]}
        self.assertGreaterEqual(len(looks), 7)
        for rows in looks:
            self.assertEqual({len(row) for row in rows}, {15})
            self.assertEqual(len(rows), 11)
        for mini in (hive.dressed(True, False, m, a, f) for m in range(5) for a in range(8) for f in (False, True)):
            self.assertEqual({len(row) for row in mini}, {9})
            self.assertEqual(len(mini), 6)


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class QuietBoardTests(BoardCase):
    async def repaints(self, view, states, ticks=60):
        for name, state in states.items():
            self.member(name, role="worker", model="claude-sonnet-5-5", state=state)
        app = board.ThebeesBoard(self.r, ROOM, interval=0, settings=board.Settings(view=view))
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            with mock.patch.object(app.board, "draw_roster") as draw:
                self.tick(app, ticks)
            return draw.call_count

    async def test_a_board_with_nobody_active_never_repaints_and_a_waiting_one_repaints_as_before(self):
        for view in ("cards", "hive"):
            retired = {name: "retired" for name in ("coordinator", "w1", "verifier")}
            self.assertEqual(await self.repaints(view, retired), 0, view)
            blocked = {name: "blocked" for name in ("coordinator", "w1", "verifier")}
            self.assertEqual(await self.repaints(view, blocked), 0, view)
            waiting = {name: "waiting" for name in ("coordinator", "w1", "verifier")}
            self.assertEqual(await self.repaints(view, waiting), 20, view)


if __name__ == "__main__":
    unittest.main()
