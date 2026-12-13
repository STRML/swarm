#!/usr/bin/env python3
"""Drive a board with random keys, resizes, posts and member changes, and check each frame against a full redraw.

    python3 scripts/board_fuzz.py --seeds 14

A frame whose screenshot changes after every widget is refreshed was stale. Some seeds fail on resize steps even
without partial redraws, so compare the failing seeds with a run on main (`--src`) before blaming a change.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import random
import sys
import time as real_time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEYS = (
    "j k down up pageup pagedown space z escape tab shift+tab p t f l g enter h left right 1 2 3 n N ?"
).split()
NAMES = ["漢字漢字漢字漢字漢字漢字", "w-" + "long" * 10, "ｗｉｄｅ", "emoji😀dev", "w2", "w3", "w4", "w5"]
ZERO_WIDTH = ("a" + chr(0x200B) + "b" + chr(0x200D)) * 40
BODIES = [
    lambda rng: "short",
    lambda rng: "wide " * rng.randrange(10, 80),
    lambda rng: "漢字" * rng.randrange(5, 60),
    lambda rng: "\n".join(f"line {n} 😀 ｆｕｌｌ" for n in range(rng.randrange(2, 40))),
    lambda rng: "tab\there\tand\tthere " * 5,
    lambda rng: "x" * rng.randrange(100, 300),
    lambda rng: ZERO_WIDTH + chr(7) + chr(27) + "[31mred",
]
WIDTHS = (14, 20, 24, 33, 40, 57, 80, 99, 120, 150)
HEIGHTS = (12, 20, 30, 36, 50)
STATES = ("working", "waiting", "retired")


class FrozenTime:
    """The board's clock, held still so two screenshots of one frame can match."""

    def __init__(self):
        self.now = real_time.time()

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(real_time, name)


async def redraw_matches(app, pilot):
    await pilot.pause()
    shown = app.export_screenshot()
    for widget in app.screen.walk_children():
        widget.refresh(layout=True)
    await pilot.pause()
    return shown == app.export_screenshot()


async def step(case, app, pilot, rng, state):
    action = rng.choice(("key",) * 4 + ("resize", "post", "post", "member", "state", "tick", "tick"))
    if action == "key":
        detail = [rng.choice(KEYS) for _ in range(rng.choice((1, 1, 2, 3)))]
        await pilot.press(*detail)
    elif action == "resize":
        detail = (rng.choice(WIDTHS), rng.choice(HEIGHTS))
        await pilot.resize_terminal(*detail)
    elif action == "post":
        state["index"] += 1
        detail = rng.choice(["w1", "coordinator", "verifier"] + NAMES[:3])
        case.post(state["index"], detail, rng.choice(("all", "w1", "w1,verifier")), rng.choice(BODIES)(rng))
        await case.load(app, pilot)
    elif action == "member":
        detail = rng.choice(NAMES)
        case.member(detail, role="worker", model="gpt-5", state=rng.choice(STATES))
        await case.load(app, pilot)
    elif action == "state":
        detail = rng.choice(("w1", "verifier", "coordinator"))
        case.r.hset(state["store"].k_member(state["room"], detail), "state", rng.choice(STATES))
        await case.load(app, pilot)
    else:
        detail = rng.randrange(1, 5)
        case.tick(app, detail)
    return action, detail


async def run_seed(tests, seed, steps):
    rng = random.Random(seed)
    case = tests.BoardCase()
    case.setUp()
    state = {"index": 100, "store": tests.store, "room": tests.ROOM}
    app = case.make_app()
    async with app.run_test(size=(rng.choice((24, 40, 60, 80, 120)), rng.choice(HEIGHTS[1:]))) as pilot:
        await case.load(app, pilot)
        for number in range(steps):
            action = await step(case, app, pilot, rng, state)
            if not await redraw_matches(app, pilot):
                return f"step {number} {action} size {app.size.width}x{app.size.height}"
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seeds", type=int, default=6)
    parser.add_argument("--steps", type=int, default=45)
    parser.add_argument("--src", default=os.path.join(ROOT, "src"), help="board source to test (default: this repo)")
    args = parser.parse_args()
    sys.path[:0] = [os.path.abspath(args.src), os.path.join(ROOT, "tests")]
    import test_board as tests
    from thebees import board

    board.time = FrozenTime()
    failed = 0
    for seed in range(args.seeds):
        stale = asyncio.run(run_seed(tests, seed, args.steps))
        failed += bool(stale)
        print(f"seed {seed}: {'STALE at ' + stale if stale else 'ok'}", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
