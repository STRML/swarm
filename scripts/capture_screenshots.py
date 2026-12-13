#!/usr/bin/env python3
"""Render docs/assets/picker.png and animated docs/assets/board.gif from a seeded fakeredis board.

Requires optional tools on PATH: Google Chrome / Chromium (or $CHROME), ffmpeg, and ImageMagick (`magick`).
Run from anywhere:
    python3 scripts/capture_screenshots.py
"""
from __future__ import annotations

import argparse
import asyncio
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

import fakeredis  # noqa: E402
from thebees import board, store  # noqa: E402

ROOM = "thebees-parser"
NOW = time.time()
NOW_MS = int(NOW * 1000)
PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def find_chrome() -> str:
    env = os.environ.get("CHROME")
    if env:
        return env
    mac_chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if os.path.exists(mac_chrome):
        return mac_chrome
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("Google Chrome / Chromium not found; set $CHROME")


def iso_ago(secs: float) -> str:
    return datetime.fromtimestamp(NOW - secs, timezone.utc).isoformat(timespec="seconds")


def seed_board(r=None):
    r = r or fakeredis.FakeStrictRedis(decode_responses=True)
    r.hset(store.k_meta(ROOM), "title", "Parser rewrite: lexer & AST")

    members = [
        ("coordinator", {
            "role": "coordinator", "harness": "claude", "model": "claude-opus-4-6",
            "state": "waiting", "state_at": iso_ago(42), "doing": "reviewing lexer PR",
            "tokens_in": 48_200, "tokens_cached": 620_000, "tokens_out": 6_400, "turns": 5, "cost_usd": 0.42,
            "workspace": "/workspace/parser",
        }),
        ("lexer", {
            "role": "worker", "harness": "claude", "model": "claude-sonnet-4-6",
            "state": "waiting", "state_at": iso_ago(38), "doing": "commit a8f12c9 verified PASS",
            "tokens_in": 124_000, "tokens_cached": 1_840_000, "tokens_out": 18_900, "turns": 8, "cost_usd": 0.78,
            "workspace": "/workspace/parser-wt/lexer",
        }),
        ("ast-gen", {
            "role": "worker", "harness": "codex", "model": "gpt-5.4",
            "state": "working", "state_at": iso_ago(28), "doing": "fixing empty match {} arm in src/lower.py:118",
            "tokens_in": 92_500, "tokens_cached": 1_120_000, "tokens_out": 14_200, "turns": 6, "cost_usd": 0.51,
            "workspace": "/workspace/parser-wt/ast-gen",
        }),
        ("bench-ds", {
            "role": "worker", "harness": "omp", "model": "deepseek/deepseek-chat",
            "state": "working", "state_at": iso_ago(31), "doing": "running fuzz corpus (120k inputs)",
            "tokens_in": 61_000, "tokens_cached": 410_000, "tokens_out": 9_300, "turns": 4, "cost_usd": 0.09,
            "workspace": "/workspace/parser-wt/bench",
        }),
        ("docs-omp", {
            "role": "worker", "harness": "omp", "model": "glm-4.7-flash",
            "state": "waiting", "state_at": iso_ago(195), "doing": "grammar spec updated in docs/",
            "tokens_in": 28_400, "tokens_cached": 190_000, "tokens_out": 5_100, "turns": 3, "cost_usd": 0.04,
            "workspace": "/workspace/parser-wt/docs",
        }),
        ("verifier", {
            "role": "verifier", "harness": "agy", "model": "gemini-2.5-pro",
            "state": "waiting", "state_at": iso_ago(19), "doing": "waiting on @ast-gen empty-match fix",
            "tokens_in": 44_000, "tokens_cached": 210_000, "tokens_out": 4_800, "turns": 3, "cost_usd": 0.18,
            "workspace": "/workspace/parser-wt/ast-gen",
        }),
    ]
    for name, fields in members:
        r.hset(store.k_member(ROOM, name), mapping=fields)
        r.set(store.k_presence(ROOM, name), "now", ex=90)
    for w in ("lexer", "ast-gen", "bench-ds"):
        r.sadd(store.k_groups(ROOM, w), "workers")

    posts = [
        (-480, "coordinator", "@workers", "msg",
         "Briefs posted for @lexer, @ast-gen, and @bench-ds. Keep public token types stable in `src/tokens.py`.", ""),
        (-360, "lexer", "@coordinator", "msg",
         "Zero-copy lexer passing 412/412 unit tests (`1.8M tok/s`, up from `310k tok/s`). Ready for @verifier.", ""),
        (-240, "ast-gen", "@lexer", "question",
         "Does `Token.span` stay byte-offset or UTF-8 char-offset? Lowering needs byte offsets for source maps.", ""),
        (-180, "lexer", "@ast-gen", "msg",
         "Byte offsets `(start, end)` on `Token.span`. Added explicit UTF-8 multi-byte tests in `tests/test_lexer.py`.",
         f"{NOW_MS - 240_000}-0"),
        (-90, "bench-ds", "all", "msg",
         "Fuzz run clean across 120k corpus files (0 panics, 0 regressions). Flamegraph saved to `bench/lexer.svg`.", ""),
        (-35, "verifier", "@coordinator", "msg",
         "Verified @lexer commit `a8f12c9` (PASS) and audited @ast-gen `4b90e11`:\n"
         "- `src/lexer.py`: zero-copy slice bounds handle trailing BOM and unclosed strings cleanly\n"
         "- `tests/test_lexer.py`: 412/412 passed in 0.41s, byte-offset invariant holds on CJK + emoji inputs\n"
         "- One blocking note for @ast-gen: handle empty `match {}` arm list in `src/lower.py:118`", ""),
    ]
    for offset, sender, to, kind, body, reply_to in posts:
        r.xadd(
            store.k_stream(ROOM),
            {"from": sender, "to": to, "body": body, "kind": kind, "reply_to": reply_to},
            id=f"{NOW_MS + offset * 1000}-0",
        )
    return r


def seed_picker():
    r = seed_board()
    r.hset(store.k_meta("api-v2"), "title", "Auth middleware & rate limiter")
    r.hset(store.k_member("api-v2", "claude-api"), mapping={"role": "worker", "state": "working", "model": "claude-sonnet-4-6"})
    r.hset(store.k_member("api-v2", "codex-tests"), mapping={"role": "verifier", "state": "waiting", "model": "gpt-5.4"})
    r.set(store.k_presence("api-v2", "claude-api"), "now", ex=90)
    r.set(store.k_presence("api-v2", "codex-tests"), "now", ex=90)
    for i, (frm, to, body) in enumerate([
        ("claude-api", "@codex-tests", "Switched JWT leeway to 30s in `auth/jwt.py:44`."),
        ("codex-tests", "@claude-api", "Added clock-skew regression tests; 28/28 green."),
        ("claude-api", "all", "Opening PR #142 now."),
    ]):
        r.xadd(store.k_stream("api-v2"), {"from": frm, "to": to, "body": body, "kind": "msg"}, id=f"{NOW_MS - 120_000 + i * 20_000}-0")

    r.hset(store.k_meta("docs-site"), "title", "Migration guide & examples")
    r.xadd(store.k_stream("docs-site"), {"from": "writer", "to": "all", "body": "Drafted v2 upgrade guide.", "kind": "msg"}, id=f"{NOW_MS - 900_000}-0")

    for name, title, age_h, msgs in (
        ("thebees-ergonomics", "CLI ergonomics & TUI polish", 8, 16),
        ("thebees-cleanroom", "Clean-room store & CLI rewrite", 14, 9),
    ):
        stamp = NOW_MS - age_h * 3_600_000
        aid = f"{name}:{stamp}"
        r.hset(store.archive_meta(aid), "title", title)
        for i in range(msgs):
            r.xadd(store.archive_stream(aid), {"from": "coordinator", "to": "all", "body": f"update {i}", "kind": "msg"}, id=f"{stamp - 60_000 + i * 1000}-0")
        r.expire(store.archive_stream(aid), 6 * 86400)
    return r


def render_svg_with_chrome(chrome: str, svg_text: str, out_png: Path, tmp_dir: Path, scale: int = 2) -> None:
    patched = svg_text.replace(
        'font-family: "Fira Code", monospace;',
        'font-family: "Menlo", "MesloLGS NF", "SF Mono", "DejaVu Sans Mono", monospace;',
    )
    m = re.search(r'viewBox="0 0 ([0-9.]+) ([0-9.]+)"', patched)
    if not m:
        raise RuntimeError("Exported SVG missing viewBox")
    w = math.ceil(float(m.group(1)))
    h = math.ceil(float(m.group(2)))
    html_path = tmp_dir / f"{out_png.name}.html"
    profile_dir = tmp_dir / f"prof_{out_png.stem}"
    if out_png.exists():
        out_png.unlink()
    html_path.write_text(
        f"<!doctype html><html><head><style>"
        f"html,body{{margin:0;padding:0;background:transparent;overflow:hidden;width:{w}px;height:{h}px;}}"
        f"svg{{display:block;width:{w}px;height:{h}px;}}"
        f"</style></head><body>{patched}</body></html>"
    )
    proc = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--hide-scrollbars",
            f"--user-data-dir={profile_dir}",
            "--default-background-color=00000000",
            f"--force-device-scale-factor={scale}",
            f"--window-size={w},{h}",
            f"--screenshot={out_png}",
            f"file://{html_path}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20.0
    try:
        while time.monotonic() < deadline:
            if out_png.exists():
                try:
                    data = out_png.read_bytes()
                    if data.endswith(PNG_IEND):
                        break
                except OSError:
                    pass
            if proc.poll() is not None:
                break
            time.sleep(0.05)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
    if not out_png.exists() or out_png.stat().st_size == 0:
        raise RuntimeError(f"Chrome failed to render {out_png}")


async def capture_picker(chrome: str, out_dir: Path, tmp_dir: Path) -> None:
    r = seed_picker()
    app = board.RoomPicker(r, idle_hours=0, interval=0)
    async with app.run_test(size=(120, 28)) as pilot:
        app.picker.seen_counts["thebees-parser"] = 4
        app.apply(store.list_rooms(r), archived=store.list_archived(r), working=store.working_counts(r))
        await pilot.pause(0.25)
        app.picker._preview_key = ("live", ROOM)
        app.picker._apply_preview(("live", ROOM), board.fetch_preview(r, ROOM))
        await pilot.pause(0.1)
        svg = app.export_screenshot(title="thebees")
        out = out_dir / "picker.png"
        render_svg_with_chrome(chrome, svg, out, tmp_dir, scale=2)
        print(f"Rendered picker -> {out} ({out.stat().st_size / 1024:.1f} KB)")


async def capture_board(chrome: str, out_dir: Path, tmp_dir: Path) -> None:
    r = seed_board()
    app = board.ThebeesBoard(r, ROOM, interval=0)
    idx = 0

    def reload_state():
        app.apply(board.fetch(r, ROOM, app.state.last_id, len(app.state.posts)))

    async def snap(pilot, count=1, step_beam=False, step_shimmer=False):
        nonlocal idx
        for k in range(count):
            app.state.frame = (app.state.frame + 1) % 40
            if step_beam and app.state.last_beam:
                s, to, _ = app.state.last_beam
                app.state.last_beam = (s, to, time.time() - (k / max(count, 1)) * (board.BEAM_SECONDS * 0.88))
            if step_shimmer and app.state.finished_at is not None:
                app.state.finished_at = time.time() - (k / max(count, 1)) * (board.SHIMMER_SECONDS * 0.9)
            app.render_all()
            await pilot.pause()
            svg = app.export_screenshot(title="thebees --room thebees-parser")
            png = tmp_dir / f"f_{idx:02d}.png"
            render_svg_with_chrome(chrome, svg, png, tmp_dir, scale=2)
            idx += 1

    async with app.run_test(size=(124, 44)) as pilot:
        reload_state()
        app.state.focus = "posts"
        app.render_all()
        await pilot.pause()

        await snap(pilot, count=3)

        await pilot.press("3")
        await snap(pilot, count=2)
        await pilot.press("tab")
        await pilot.press("k")
        await snap(pilot, count=2)
        await pilot.press("f")

        r.hset(store.k_member(ROOM, "ast-gen"), mapping={
            "state": "waiting", "state_at": iso_ago(0),
            "doing": "empty match {} fixed in 9d3a041",
            "tokens_in": 108_400, "tokens_out": 16_800, "turns": 7, "cost_usd": 0.61,
        })
        r.hset(store.k_member(ROOM, "verifier"), mapping={
            "state": "working", "state_at": iso_ago(0),
            "doing": "re-auditing @ast-gen commit 9d3a041",
        })
        r.xadd(
            store.k_stream(ROOM),
            {
                "from": "ast-gen", "to": "@verifier,@coordinator", "kind": "msg",
                "body": (
                    "Fixed empty `match {}` arm list in `src/lower.py:118` (commit `9d3a041`):\n"
                    "- Emits `IR::NoOp` instead of indexing `arms[0]`\n"
                    "- `pytest tests/test_lower.py`: 184/184 passed (added 4 empty-match cases)"
                ),
            },
            id=f"{NOW_MS - 12_000}-0",
        )
        reload_state()
        await snap(pilot, count=6, step_beam=True)

        await pilot.press("g")
        await snap(pilot, count=4)
        await pilot.press("g")

        r.hset(store.k_member(ROOM, "bench-ds"), mapping={
            "state": "waiting", "state_at": iso_ago(0), "doing": "fuzz corpus green (0 panics)",
        })
        r.hset(store.k_member(ROOM, "verifier"), mapping={
            "state": "waiting", "state_at": iso_ago(0), "doing": "PASS on a8f12c9 + 9d3a041",
            "tokens_in": 61_200, "tokens_out": 6_900, "turns": 4, "cost_usd": 0.27,
        })
        r.xadd(
            store.k_stream(ROOM),
            {
                "from": "verifier", "to": "@coordinator", "kind": "msg",
                "body": (
                    "Track 2 verdict: **PASS** (`9d3a041`). Re-ran full suite (596/596 OK, 0 flakes).\n"
                    "- `src/lower.py:118`: empty `match {}` lowers cleanly to `IR::NoOp`\n"
                    "- Both @lexer (`a8f12c9`) and @ast-gen (`9d3a041`) ready to ship."
                ),
            },
            id=f"{NOW_MS - 5_000}-0",
        )
        reload_state()
        await snap(pilot, count=5, step_beam=True)

        for w in ("lexer", "ast-gen", "bench-ds", "docs-omp", "verifier"):
            r.hset(store.k_member(ROOM, w), mapping={
                "state": "retired",
                "doing": "Parser rewrite landed: lexer (a8f12c9) + AST lowering (9d3a041), both verified.",
            })
        r.hset(store.k_member(ROOM, "coordinator"), mapping={
            "state": "waiting", "state_at": iso_ago(0), "doing": "hive complete",
            "tokens_in": 54_100, "tokens_out": 7_100, "turns": 6, "cost_usd": 0.48,
        })
        r.xadd(
            store.k_stream(ROOM),
            {
                "from": "coordinator", "to": "all", "kind": "done",
                "body": "Parser rewrite landed: lexer (`a8f12c9`) + AST lowering (`9d3a041`), 596/596 tests verified.",
            },
            id=f"{NOW_MS}-0",
        )
        reload_state()
        await snap(pilot, count=5, step_shimmer=True)
        app.state.finished_at = time.time() - 5.0
        app.state.last_beam = None
        app.state.recent_posts.clear()
        app.state.recent_speakers.clear()
        await snap(pilot, count=1)

    palette = tmp_dir / "pal.png"
    ff_gif = tmp_dir / "ff.gif"
    gif_out = out_dir / "board.gif"
    subprocess.run(
        [
            "ffmpeg", "-y", "-framerate", "3.5",
            "-i", str(tmp_dir / "f_%02d.png"),
            "-vf", "scale=1200:-1:flags=lanczos,palettegen=max_colors=96:stats_mode=diff",
            str(palette),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-framerate", "3.5",
            "-i", str(tmp_dir / "f_%02d.png"),
            "-i", str(palette),
            "-lavfi", "scale=1200:-1:flags=lanczos[x];[x][1:v]paletteuse=dither=none:diff_mode=rectangle",
            str(ff_gif),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        [
            "magick", str(ff_gif), "-coalesce",
            "(", "-clone", "-1", "-set", "delay", "220", ")", "-delete", "-2",
            "-layers", "OptimizePlus", "-layers", "OptimizeTransparency",
            str(gif_out),
        ],
        check=True,
    )
    print(f"Rendered {idx} frames -> {gif_out} ({gif_out.stat().st_size / 1024:.1f} KB)")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Render thebees README screenshots from a seeded fakeredis board.")
    ap.add_argument("--out-dir", type=Path, default=REPO_ROOT / "docs" / "assets", help="Output directory")
    ap.add_argument("--picker-only", action="store_true", help="Render only picker.png")
    ap.add_argument("--board-only", action="store_true", help="Render only board.gif")
    return ap.parse_args()


async def run() -> None:
    args = parse_args()
    chrome = find_chrome()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="thebees-shots-") as td:
        tmp_dir = Path(td)
        if not args.board_only:
            await capture_picker(chrome, args.out_dir, tmp_dir)
        if not args.picker_only:
            await capture_board(chrome, args.out_dir, tmp_dir)


if __name__ == "__main__":
    asyncio.run(run())
