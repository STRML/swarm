"""The hive: a roster drawn as honeycomb cells, one per track, with a bee for each member.

Everything is half-block pixels: a terminal cell holds two stacked pixels, or one character of text. The still parts
(cells, titles, counts) are drawn once per layout, and each frame adds bees and message arcs on top.
"""
import colorsys
import functools
import math
from typing import NamedTuple

from rich.cells import cell_len, set_cell_size
from rich.color import Color
from rich.segment import Segment
from rich.style import Style

from thebees import personality

S3 = math.sqrt(3)
BG, CELL, EDGE = (11, 14, 20), (18, 23, 33), (42, 50, 64)
HONEY, PICKED = (58, 42, 14), (31, 51, 77)
TITLE, MUTED, GOLD, RED, GREEN = (230, 237, 243), (139, 148, 158), (242, 204, 96), (248, 81, 73), (126, 231, 135)
GHOST = (89, 96, 106)
BLOCKED_GLYPH = "⊘"
BLOCKED_HEX = "#f0883e"
MIN_RADIUS = 10
LOOP = 40  # frames until the colors repeat; matches the board's AVATAR_LOOP
BEAM_SECONDS = 1.4
MAX_BEAMS = 12
BEE = (
    "........WW.....",
    ".a.a...WwwW....",
    "..a.a..WwwW....",
    "...bbbsWwwd....",
    "..bhhbsbwsdd...",
    ".bhhbbsbbsddd..",
    ".bhebbsbbsdddtt",
    ".bbebbsbbsddd..",
    "..pbbdsddsdd...",
    "...dddsddsd....",
    "....aaaaaa.....",
)
BEE_FLAP = (
    "...............",
    ".a.a...........",
    "..a.a.....WWWW.",
    "...bbbsbWwwwW..",
    *BEE[4:],
)
MINI = (
    "....Ww...",
    "....ww...",
    ".bhbsbd..",
    "bhebsbsdt",
    "bbbbsbsd.",
    ".dddsds..",
)
MINI_FLAP = (
    ".........",
    "....wwWw.",
    *MINI[2:],
)
CROWN = ("y.y.y", "yyryy")
# Art stamped on a bee: (x, y, rows). `.` leaves the pixel alone; g and G are accent colors, m the marking color.
GEAR = {
    "halo": (1, 0, ("yyyy",)),
    "specs": (2, 5, ("ggg", "g.g", "g.g", "ggg")),
    "beanie": (2, 2, (".y..", ".ggg", "gggg")),
    "bobbles": (1, 0, ("g.g", "g.g")),
    "scarf": (3, 8, ("gggg", "gG")),
    "bow": (1, 2, ("gGg",)),
    "flag": (12, 3, ("gga", "..a", "..a")),
}
MINI_GEAR = {
    "halo": (0, 1, ("yyy",)),
    "specs": (1, 3, ("g.g",)),
    "beanie": (1, 1, (".y.", "ggg")),
    "bobbles": (1, 1, ("g.g",)),
    "scarf": (1, 5, ("ggg",)),
    "bow": (0, 1, ("gG",)),
    "flag": (7, 0, ("gg", ".h")),
}
MARKINGS = {
    "saddle": ((7, 5), (8, 5), (7, 6), (8, 6)),
    "freckles": ((4, 5), (5, 7), (11, 5), (12, 7), (10, 9)),
    "belly": ((7, 8), (8, 8), (7, 9), (8, 9), (10, 8), (11, 8)),
}
MINI_MARKINGS = {"saddle": ((5, 3), (5, 4)), "freckles": ((1, 4), (5, 2)), "belly": ((5, 5), (1, 5))}
STILL = personality.pose("")
READONLY_ROLES = ("verifier", "verifier-lite")
STATUS_ORDER = {"working": 0, "blocked": 1, "waiting": 2, "gone": 3, "retired": 4}


class Track(NamedTuple):
    title: str
    members: tuple
    counted: bool  # a real track with a done count, rather than members grouped by role


class Spot(NamedTuple):
    """Where one member's bee stands, in pixels, and the terminal cells that select it."""
    name: str
    x: int
    y: int
    mini: bool


def mix(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def rgb(color):
    value = color.lstrip("#")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


@functools.lru_cache(maxsize=512)
def palette(color, mood, accent="#ffd866"):
    """Sprite colors for a member color, accent, and current mood."""
    body = rgb(color)
    trim = rgb(accent)
    if mood in ("gone", "retired"):
        body = mix(BG, GHOST, 0.9)
        trim = mix(trim, GHOST, 0.8)
    if mood == "blocked":
        body = rgb(BLOCKED_HEX)
        trim = mix(BG, body, 0.6)
    if mood == "waiting":
        body = mix(body, BG, 0.4)
    if mood == "posted":
        body = mix(body, (255, 255, 255), 0.35)
    hue, light, sat = colorsys.rgb_to_hls(*(v / 255 for v in body))
    shade = tuple(round(v * 255) for v in colorsys.hls_to_rgb((hue - 0.06) % 1, light * 0.62, sat))
    wing = mix(BG, (200, 212, 236), 0.35 if mood in ("gone", "retired") else 1)
    return {
        "b": body, "h": mix(body, (255, 255, 255), 0.45), "d": shade, "s": (24, 18, 28), "e": (10, 8, 14),
        "a": mix(shade, BG, 0.55), "t": mix(shade, BG, 0.35), "p": mix(body, (255, 120, 150), 0.5),
        "w": mix(wing, BG, 0.35), "W": wing, "y": (255, 226, 130), "r": (236, 84, 96),
        "g": trim, "G": trim if mood == "blocked" else mix(trim, (255, 255, 255), 0.4), "m": mix(trim, body, 0.2),
    }


@functools.lru_cache(maxsize=1024)
def dressed(mini, flap, mark, accessory, mirror):
    """The bee rows with a marking and an accessory stamped on, mirrored when it faces right."""
    rows = (MINI_FLAP if flap else MINI) if mini else (BEE_FLAP if flap else BEE)
    grid = [list(row) for row in rows]
    kind = personality.MARKS[mark]
    if kind == "banded":
        points = [(x, y) for y, row in enumerate(rows) for x, key in enumerate(row) if key == "s"]
    else:
        points = (MINI_MARKINGS if mini else MARKINGS).get(kind, ())
    for x, y in points:
        if grid[y][x] in "bhds":
            grid[y][x] = "m"
    left, top, art = (MINI_GEAR if mini else GEAR).get(personality.ACCESSORIES[accessory], (0, 0, ()))
    for dy, line in enumerate(art):
        for dx, key in enumerate(line):
            if key != ".":
                grid[top + dy][left + dx] = key
    return tuple("".join(row)[::-1] if mirror else "".join(row) for row in grid)


# ---- canvas ----------------------------------------------------------------

@functools.lru_cache(maxsize=8192)
def style(fg, bg, bold=False):
    return Style(color=fg and Color.from_rgb(*fg), bgcolor=Color.from_rgb(*bg), bold=bold)


class Canvas:
    def __init__(self, cols, rows):
        self.cols, self.rows = cols, rows
        self.width, self.height = cols, rows * 2
        self.px = [BG] * (self.width * self.height)
        self.text = {}
        self.touched = set()

    def copy(self):
        twin = Canvas.__new__(Canvas)
        twin.__dict__.update(self.__dict__, px=self.px[:], text=dict(self.text), touched=set())
        return twin

    def blend(self, x, y, color, amount=1.0):
        if 0 <= x < self.width and 0 <= y < self.height and amount > 0:
            at = y * self.width + x
            self.touched.add(y // 2)
            self.px[at] = color if amount >= 1 else mix(self.px[at], color, amount)

    def sprite(self, rows, colors, x, y, sheen=None):
        for dy, row in enumerate(rows):
            for dx, key in enumerate(row):
                if key == ".":
                    continue
                color = colors[key]
                if sheen is not None and key in "bhd":
                    wave = math.sin(sheen - 0.5 * dx - 0.35 * dy)
                    color = mix(color, (255, 236, 170), 0.32 * wave) if wave > 0 else mix(color, BG, -0.28 * wave)
                self.blend(x + dx, y + dy, color)

    def label(self, center, row, words, color, bold=False):
        x = round(center - cell_len(words) / 2)
        if not 0 <= row < self.rows:
            return
        self.touched.add(row)
        for ch in words:
            size = cell_len(ch)
            if size and 0 <= x and x + size <= self.cols:
                self.text[(x, row)] = (ch, color, bold)
                if size == 2:
                    self.text[(x + 1, row)] = ("", color, bold)
            x += size

    def row(self, row):
        """One terminal row as a tuple of segments."""
        out, run, held = [], [], None
        top, below = 2 * row * self.width, (2 * row + 1) * self.width
        for x in range(self.cols):
            upper, lower = self.px[top + x], self.px[below + x]
            mark = self.text.get((x, row))
            if mark:
                ch, key = mark[0], (mark[1], lower if lower == upper else mix(upper, lower, 0.5), mark[2])
            elif upper == lower:
                ch, key = " ", (None, lower, False)
            else:
                ch, key = "▀", (upper, lower, False)
            if key != held:
                if run:
                    out.append(Segment("".join(run), style(*held)))
                run, held = [], key
            run.append(ch)
        out.append(Segment("".join(run), style(*held)))
        return tuple(out)


# ---- layout ----------------------------------------------------------------

def hex_distance(dx, dy, radius):
    """Signed distance to a flat-top hexagon, negative inside."""
    return max(abs(dy), abs(dx) * S3 / 2 + abs(dy) / 2) - radius * S3 / 2


def arrangements(count):
    """Candidate honeycombs of count cells in units of the radius, the first cell being the queen's."""
    if count == 4:
        yield [(0, 0), (0, -S3), (-1.5, S3 / 2), (1.5, S3 / 2)]
    for cols in range(1, count + 1):
        for high in range(1, 5):
            if not count <= cols * high < count + cols + high:
                continue
            grid = [(1.5 * c, S3 * (r + (c % 2) / 2)) for c in range(cols) for r in range(high)]
            mid = [sum(axis) / len(grid) for axis in zip(*grid)]
            near = sorted(grid, key=lambda p: (round(math.hypot(p[0] - mid[0], p[1] - mid[1]), 6), p))[:count]
            yield [near[0], *sorted(near[1:])]


@functools.lru_cache(maxsize=1024)
def layout(count, width, height):
    """The radius and cell centers, in pixels, of the arrangement with the largest cells."""
    best = (0, ())
    for spots in arrangements(count):
        xs, ys = zip(*spots)
        radius = min((width - 1) / (max(xs) - min(xs) + 2), (height - 1) / (max(ys) - min(ys) + S3))
        if radius > best[0] + 1e-6:
            ox = width / 2 - radius * (max(xs) + min(xs)) / 2
            oy = height / 2 - radius * (max(ys) + min(ys)) / 2
            best = (radius, tuple((ox + x * radius, oy + y * radius) for x, y in spots))
    return best


def fit_tracks(tracks, width, height):
    """The tracks to draw, with the last ones merged when cells would get too small, or None when nothing fits."""
    for shown in range(len(tracks), 0, -1):
        if layout(shown + 1, width, height)[0] < MIN_RADIUS:
            continue
        if shown == len(tracks):
            return tracks
        rest = tracks[shown - 1:]
        members = tuple(name for track in rest for name in track.members)
        return [*tracks[:shown - 1], Track(f"{len(rest)} more", members, False)]
    return tracks if not tracks and layout(1, width, height)[0] >= MIN_RADIUS else None


def group_tracks(state):
    """(queen, tracks): members by track, then those without one by role. A retired member stays once verified.

    A read-only verifier is grouped by role whatever its track, so a panel never inflates a track's done count and a
    review-only track with no writer never becomes an empty counted cell.
    """
    names = [*state.active(), *(n for n in state.retired() if state.verified(n))]
    queen = next((n for n in names if state.is_coordinator(n)), None)
    tracked, roles = {}, {}
    for name in names:
        if name == queen:
            continue
        info = state.info(name)
        if info.get("track") and info.get("role") not in READONLY_ROLES:
            tracked.setdefault(info["track"], []).append(name)
        else:
            roles.setdefault(info.get("role") or "guests", []).append(name)
    return queen, [
        *(Track(title, tuple(members), True) for title, members in sorted(tracked.items())),
        *(Track(title, tuple(members), False) for title, members in sorted(roles.items())),
    ]



def step(state, dx, dy):
    """The member reached from the selected one: sideways goes member by member, up and down track by track."""
    queen, tracks = group_tracks(state)
    groups = [(queen,)] if queen else []
    groups += [track.members for track in tracks]
    if not groups:
        return None
    current = state.member_name()
    here = next((i for i, names in enumerate(groups) if current in names), 0)
    if dy:
        return groups[min(max(here + dy, 0), len(groups) - 1)][0]
    names = [name for group in groups for name in group]
    at = names.index(current) if current in names else 0
    return names[min(max(at + dx, 0), len(names) - 1)]


def clip(words, width):
    if cell_len(words) <= width:
        return words
    return set_cell_size(words, max(width - 1, 0)).rstrip() + "…" if width > 0 else ""


def title_lines(words, width, count):
    lines = [""]
    for word in words.split():
        longer = f"{lines[-1]} {word}".strip()
        if cell_len(longer) <= width or not lines[-1]:
            lines[-1] = longer
        else:
            lines.append(word)
    if len(lines) > count:
        lines = [*lines[:count - 1], " ".join(lines[count - 1:])]
    return [clip(line, width) for line in lines]


# ---- scene -----------------------------------------------------------------

class Hive:
    """One laid out hive. Rebuilt when the members, counts, selection or size change."""

    def __init__(self, state, tracks, queen, cols, rows, done, total):
        self.queen = queen
        self.spots = []
        self.canvas = Canvas(cols, rows)
        self.radius, centers = layout(len(tracks) + 1, self.canvas.width, self.canvas.height)
        self.selected = state.member_name()
        self.order = {name: i + 1 for i, name in enumerate(state.active())}
        self.hub = centers[0]
        for track, center in zip(tracks, centers[1:]):
            finished = sum(state.verified(name) for name in track.members)
            self.draw_track(state, track, center, finished)
        self.draw_queen(done, total, sum(len(t.members) for t in tracks))
        self.spot_of = {spot.name: spot for spot in self.spots}
        self.still = [self.canvas.row(row) for row in range(rows)]

    def draw_cell(self, cx, cy, fill, picked=False):
        radius, apothem, canvas = self.radius, self.radius * S3 / 2, self.canvas
        edge = mix(EDGE, (88, 166, 255), 0.6) if picked else EDGE
        for y in range(int(cy - radius) - 1, int(cy + radius) + 2):
            for x in range(int(cx - radius) - 1, int(cx + radius) + 2):
                away = hex_distance(x + 0.5 - cx, y + 0.5 - cy, radius - 0.9)
                if away >= 1:
                    continue
                honey = (cy + apothem - y) / (2 * apothem) < fill
                canvas.blend(x, y, HONEY if honey else CELL, min(1, 0.5 - away))
                canvas.blend(x, y, edge, 1 - abs(away + 0.3))

    def width_at(self, cy, row):
        """Text columns available inside a cell on a terminal row."""
        depth = max(abs(2 * row + 1 - cy), 0)
        return max(int(2 * (self.radius - depth / S3)) - 3, 0)

    def draw_track(self, state, track, center, finished):
        cx, cy = center
        self.draw_cell(cx, cy, finished / len(track.members) if track.counted else 0, self.selected in track.members)
        top = math.ceil((cy - self.radius * S3 / 2 + 1) / 2)
        bottom = math.floor((cy + self.radius * S3 / 2 - 1) / 2)
        roomy = bottom - top >= 13
        lines = title_lines(track.title, self.width_at(cy, top), 2 if roomy else 1)
        for i, line in enumerate(lines):
            self.canvas.label(cx, top + i, line, TITLE, True)
        row = top + len(lines)
        hidden = self.place_bees(state, track, cx, cy, row + 1, bottom)
        tally = f"{finished}/{len(track.members)}" if track.counted else str(len(track.members))
        self.canvas.label(cx, row, tally + (f" +{hidden} hidden" if hidden else ""), MUTED)

    def place_bees(self, state, track, cx, cy, first, bottom):
        """Stand bees in rows below the title, using the small sprite when the large one cannot show everyone."""
        names = sorted(track.members, key=lambda n: (STATUS_ORDER.get(state.status(n), 9), n))
        large = self.seat_rows(cy, first, bottom, len(names), 16, 7)
        mini = sum(size for _, size in large) < len(names)
        lines = self.seat_rows(cy, first, bottom, len(names), 10, 4) if mini else large
        shown = names[:sum(size for _, size in lines)]
        hidden = len(names) - len(shown)
        if shown and self.selected in names[len(shown):]:
            shown[-1] = self.selected
        step = 10 if mini else 16
        for row, size in lines:
            line, shown = shown[:size], shown[size:]
            for i, name in enumerate(line):
                x = cx + (i - (len(line) - 1) / 2) * step
                self.spots.append(Spot(name, round(x), 2 * row, mini))
                if not mini:
                    self.name_bee(state, name, x, row + 6, step)
        return hidden

    def seat_rows(self, cy, first, bottom, count, step, tall):
        """[(terminal row, bees)]: the fewest lines that hold everyone, nearest the cell's wide middle."""
        options = []
        for start in range(first, max(bottom - tall + 2, first)):
            lines, left = [], count
            for row in range(start, bottom - tall + 2, tall):
                size = min((min(self.width_at(cy, row), self.width_at(cy, row + tall - 1)) + 2) // step, left)
                if size > 0:
                    lines.append((row, size))
                    left -= size
            middle = start + tall * len(lines) / 2
            options.append((left, len(lines), abs(middle - cy / 2), lines))
        return min(options, key=lambda option: option[:3])[3] if options else []

    def name_bee(self, state, name, x, row, step):
        slot = self.order.get(name)
        words = f"{slot} {name}" if slot and slot <= 9 else name
        picked = name == self.selected
        self.canvas.label(x, row, clip(words, step - 1), TITLE if picked else MUTED, picked)

    def draw_queen(self, done, total, members):
        cx, cy = self.hub
        self.draw_cell(cx, cy, done / total if total else 0, self.selected == self.queen)
        row = math.floor(cy / 2) + 3
        tally = f"{done} of {total} done" if total else f"{members} member{'' if members == 1 else 's'}"
        if total and cell_len(tally) > self.width_at(cy, row + 1):
            tally = f"{done}/{total}"
        self.canvas.label(cx, row, clip(self.queen or "no coordinator", self.width_at(cy, row)), TITLE, True)
        self.canvas.label(cx, row + 1, clip(tally, self.width_at(cy, row + 1)), MUTED)
        if self.queen:
            self.spots.append(Spot(self.queen, round(cx), math.floor(cy / 2) * 2 - 7, False))

    def member_at(self, x, y):
        for spot in self.spots:
            half, tall = (5, 3) if spot.mini else (8, 7)
            if abs(x - spot.x) <= half and 0 <= y - spot.y // 2 < tall:
                return spot.name
        return None

    def frame(self, state, now):
        """The rows to show now. Rows that no bee or arc touches are the same objects every time."""
        canvas = self.canvas.copy()
        for source, target, color, age in beams(state, now, self.spot_of):
            draw_beam(canvas, self.middle(source), self.middle(target), self.hub, color, age / BEAM_SECONDS)
        for spot in self.spots:
            self.draw_bee(canvas, state, spot, now)
        return [canvas.row(row) if row in canvas.touched else self.still[row] for row in range(canvas.rows)]

    def middle(self, name):
        spot = self.spot_of[name]
        return spot.x, spot.y + (3 if spot.mini else 6)

    def draw_bee(self, canvas, state, spot, now):
        name = spot.name
        status = state.status(name)
        who = state.person(name)
        act = personality.moment(who, status, now)
        step = act.pose if act else STILL
        shown = "working" if status == "waiting" and step.awake else status
        glow = status != "blocked" and (now - state.recent_speakers.get(name, 0) < 0.7 or step.glow)
        color = state.color(name)
        colors = palette(color, "posted" if glow else shown, personality.accent_for(color, who.accent))
        busy = shown == "working"
        if busy and personality.blinking(who, now):
            colors = {**colors, "e": colors["b"]}
        phase = sum(map(ord, name))
        crowned = name == self.queen
        flap = bool(step.flap and state.frame % 2 or busy and (personality.beat(who, state.frame) + phase) // 2 % 2)
        mirror = bool(who.faces and not crowned) != step.flip
        mark, gear = (0, 0) if crowned else (who.mark, state.accessory(name))
        rows = dressed(spot.mini, flap, mark, gear, mirror)
        half = len(rows[0]) // 2
        if name == self.selected:
            for y in range(spot.y - 1, spot.y + len(rows) + 1):
                for x in range(spot.x - half - 1, spot.x + half + 2):
                    canvas.blend(x, y, PICKED, 0.7)
        raised = personality.COLUMNS.get(status) is not None and (step.up or personality.raised(who, now))
        top = spot.y + (0 if spot.mini else 1 - raised)
        sheen = math.tau * (2 * state.frame + phase) / LOOP if busy else None
        canvas.sprite(rows, colors, spot.x - half, top, sheen)
        if crowned:
            canvas.sprite(CROWN, colors, spot.x - half + (len(rows[0]) - 7 if mirror else 2), top + 1)
        if act and not spot.mini:
            canvas.label(spot.x + (-6 if mirror else 6) + 0.5, spot.y // 2, act.action.emote, rgb(act.action.color), True)
        self.draw_badge(canvas, state, spot, shown)

    @staticmethod
    def draw_badge(canvas, state, spot, status):
        """A mark over the stinger for members that are done, asleep or gone."""
        badges = {"gone": ("✕", RED), "waiting": ("z", MUTED), "blocked": (BLOCKED_GLYPH, rgb(BLOCKED_HEX))}
        mark = badges.get(status)
        if status != "blocked" and state.verified(spot.name):
            mark = ("✓", GREEN)
        if mark:
            canvas.label(spot.x + (4 if spot.mini else 6) + 0.5, spot.y // 2 + (0 if spot.mini else 1), mark[0], mark[1], True)


def beams(state, now, spot_of):
    """(source, target, color, age) for each recent post between two drawn members."""
    found = []
    for post in reversed(state.posts):
        sent = state.recent_posts.get(post.seq)
        if sent is None or len(found) >= MAX_BEAMS:
            break
        if not 0 <= now - sent < BEAM_SECONDS or post.sender not in spot_of:
            continue
        for target in recipients(state, post.to, spot_of):
            if target != post.sender:
                found.append((post.sender, target, rgb(state.color(post.sender)), now - sent))
    return found[:MAX_BEAMS]


def recipients(state, to, spot_of):
    names = []
    for token in to.split(","):
        bare = token.removeprefix("@")
        if bare in spot_of:
            names.append(bare)
        elif bare == "all":
            names.extend(spot_of)
        else:
            names.extend(n for n in spot_of if bare in state.info(n).get("groups", ()))
    return list(dict.fromkeys(names))


def draw_beam(canvas, start, end, hub, color, progress):
    """An arc that grows from start to end, bending away from the queen's cell, then fades."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    mid = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
    side = 1 if (mid[0] - hub[0]) * -dy + (mid[1] - hub[1]) * dx >= 0 else -1
    bend = (mid[0] - dy * 0.18 * side, mid[1] + dx * 0.18 * side)
    head = 1 - (1 - min(progress * 1.5, 1)) ** 3
    fade = 1.0 if progress < 0.7 else (1 - progress) / 0.3

    def at(s):
        u = 1 - s
        return tuple(u * u * a + 2 * u * s * q + s * s * b for a, q, b in zip(start, bend, end))

    steps = max(int(math.hypot(dx, dy) * 2.5), 1)
    cover = {}
    for i in range(int(steps * head) + 1):
        x, y = at(i / steps)
        gx, gy = math.floor(x - 0.5), math.floor(y - 0.5)
        for px, py in ((gx, gy), (gx + 1, gy), (gx, gy + 1), (gx + 1, gy + 1)):
            weight = (1 - abs(x - px - 0.5)) * (1 - abs(y - py - 0.5)) * (0.35 + 0.65 * i / steps)
            cover[(px, py)] = max(cover.get((px, py), 0), weight)
    for (px, py), weight in cover.items():
        canvas.blend(px, py, color, min(weight * 1.2, 1) * fade)
    x, y = at(head)
    for px in range(int(x) - 2, int(x) + 3):
        for py in range(int(y) - 2, int(y) + 3):
            near = min(1.8 - math.hypot(px + 0.5 - x, py + 0.5 - y), 1)
            canvas.blend(px, py, mix(color, (255, 255, 255), 0.5), near * fade)


def build(state, cols, rows):
    """The hive for the current members at this size, or None when the window is too small for one."""
    queen, tracks = group_tracks(state)
    counted = [name for track in tracks if track.counted for name in track.members]
    done = sum(map(state.verified, counted))
    tracks = fit_tracks(tracks, cols, rows * 2)
    if tracks is None:
        return None
    key = (cols, rows, queen, done, len(counted), tuple(tracks), state.member_name(), tuple(state.active()),
           tuple((n, state.status(n), state.verified(n)) for t in tracks for n in t.members))
    if state.hive_scene is None or state.hive_scene[0] != key:
        state.hive_scene = (key, Hive(state, tracks, queen, cols, rows, done, len(counted)))
    return state.hive_scene[1]
