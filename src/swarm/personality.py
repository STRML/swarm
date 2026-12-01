"""Who each member is.

Habits and looks come from a hash of the room and the member's name, so they are the same in every open board and
after a restart. Rare actions come from that hash and the clock alone: nothing is stored, and a frame drawn for the
same time is always the same.
"""
import colorsys
import functools
import zlib
from typing import NamedTuple

MASK = 0xFFFFFFFF
BUCKET = 40.0  # seconds; each member may start at most one rare action in each one
STEP = 0.35  # seconds each pose of a rare action lasts
ACCESSORIES = ("", "halo", "specs", "beanie", "bobbles", "scarf", "bow", "flag")
CARD_GLYPHS = ("", "°", "∞", "⌂", "∴", "≈", "✿", "⚑")
MARKS = ("plain", "saddle", "freckles", "banded", "belly")
PACES = ((3, 2), (1, 1), (3, 4))
BLINKS = (3.1, 4.7, 6.3, 9.1)
BOB_SECONDS = 2.4
BLINK_SECONDS = 0.4
ACCENTS = ("#ffd866", "#ff8fb1", "#7ee0ff", "#9dff9d", "#ffb86b", "#c4a7ff", "#ff6b6b", "#f0f6fc")
COLUMNS = {"working": 0, "waiting": 1}


class Pose(NamedTuple):
    up: bool
    awake: bool  # a sleeper looks up
    flap: bool
    flip: bool  # faces the other way
    glow: bool


class Action(NamedTuple):
    emote: str
    color: str
    weights: tuple  # while working, while waiting
    steps: tuple


class Temper(NamedTuple):
    chance: int  # in a thousand, per bucket
    likes: dict


class Moment(NamedTuple):
    action: Action
    pose: Pose


class Person(NamedTuple):
    seed: int
    temper: int
    pace: tuple
    posture: int  # 0 sits, 1 bobs, 2 hovers
    blink: float
    phase: float
    faces: int
    mark: int
    accent: int
    dress: int
    shift: int


def pose(code):
    """A pose from letters: u up, a awake, f flap, m mirrored, g glow."""
    return Pose("u" in code, "a" in code, "f" in code, "m" in code, "g" in code)


def steps(*codes):
    return tuple(pose(code) for code in codes)


ACTIONS = {
    "hum": Action("♪", "#79c0ff", (20, 0), steps("", "u", "", "u", "", "u", "", "u")),
    "dash": Action("»", "#7ee787", (12, 0), steps(*["f"] * 7)),
    "idea": Action("!", "#f2cc60", (8, 0), steps("u", "u", "", "g", "g", "")),
    "twirl": Action("↻", "#d2a8ff", (1, 0), steps("um", "u", "m", "u", "um", "u", "m", "")),
    "stir": Action("?", "#8b949e", (0, 20), steps("a", "am", "a", "am", "a", "a")),
    "dream": Action("♥", "#ff9bce", (0, 18), steps("", "", "u", "u", "", "", "u", "u", "", "")),
    "yawn": Action("o", "#8b949e", (0, 10), steps("a", "a", "au", "au", "a")),
    "shine": Action("★", "#f2cc60", (1, 1), steps("ug", "g", "ug", "g", "ugf", "gf", "ugf", "g", "")),
}
TEMPERS = (
    Temper(180, {"dash": 3, "idea": 2, "stir": 2}),
    Temper(130, {"dream": 3, "hum": 2, "yawn": 2}),
    Temper(200, {"twirl": 4, "shine": 4, "idea": 2}),
    Temper(90, {}),
)


def draw(seed, n):
    """A 32 bit number for the nth question put to a seed."""
    x = (seed ^ (n * 0x9E3779B1)) & MASK
    x = ((x ^ (x >> 16)) * 0x45D9F3B) & MASK
    x = ((x ^ (x >> 16)) * 0x45D9F3B) & MASK
    return x ^ (x >> 16)


@functools.lru_cache(maxsize=8192)
def person(room, name):
    seed = zlib.crc32(f"{room}\0{name}".encode("utf-8", "replace"))
    pick = functools.partial(draw, seed)
    return Person(
        seed=seed,
        temper=pick(1) % len(TEMPERS),
        pace=PACES[pick(2) % len(PACES)],
        posture=pick(3) % 3,
        blink=BLINKS[pick(4) % len(BLINKS)],
        phase=pick(5) % 1000 / 1000,
        faces=pick(6) & 1,
        mark=pick(7) % len(MARKS),
        accent=pick(8) % len(ACCENTS),
        dress=pick(9) % len(ACCESSORIES),
        shift=zlib.crc32(room.encode("utf-8", "replace")) % len(ACCESSORIES),
    )


def accessory(who, slot, span, coordinator=False):
    """Index into ACCESSORIES. Members take turns through the tints, so two that share a tint (slots a span apart)
    never share an accessory, and the coordinator keeps its crown alone."""
    if coordinator:
        return 0
    if slot is None:
        return who.dress
    return (slot + slot // span + who.shift) % len(ACCESSORIES)


def beat(who, frame):
    mul, div = who.pace
    return frame * mul // div


def raised(who, now):
    """Whether a member is lifted a pixel off its perch at this time."""
    return who.posture == 2 or who.posture == 1 and (now / BOB_SECONDS + who.phase) % 1 < 0.5


def blinking(who, now):
    return (now + who.phase * who.blink) % who.blink < BLINK_SECONDS


@functools.lru_cache(maxsize=256)
def accent_for(body, pick):
    """An accent from the list that does not blend into a body color given as `#rrggbb`."""
    hue, _, sat = colorsys.rgb_to_hls(*(int(body[i:i + 2], 16) / 255 for i in (1, 3, 5)))
    for i in range(len(ACCENTS)):
        accent = ACCENTS[(pick + i) % len(ACCENTS)]
        other, _, other_sat = colorsys.rgb_to_hls(*(int(accent[j:j + 2], 16) / 255 for j in (1, 3, 5)))
        if sat < 0.2 or other_sat < 0.2 or abs((hue - other + 0.5) % 1 - 0.5) > 0.08:
            return accent
    return ACCENTS[pick]


@functools.lru_cache(maxsize=16384)
def plan(seed, temper, column, bucket):
    """(action name, seconds into the bucket) for the rare action started in this bucket, or None."""
    roll = draw(seed, bucket + 1000)
    kind = TEMPERS[temper]
    if roll % 1000 >= kind.chance:
        return None
    names = [name for name, action in ACTIONS.items() if action.weights[column]]
    weights = [ACTIONS[name].weights[column] * kind.likes.get(name, 1) for name in names]
    more = draw(seed, -bucket - 1)
    pick = (more >> 8) % sum(weights)
    for name, weight in zip(names, weights):
        if pick < weight:
            break
        pick -= weight
    room = BUCKET - len(ACTIONS[name].steps) * STEP
    return name, (more & 0xFF) / 256 * room


def moment(who, status, now):
    """The rare action a working or waiting member is in at `now`, or None. Gone and retired members never act."""
    column = COLUMNS.get(status)
    if column is None:
        return None
    bucket = int(now // BUCKET)
    found = plan(who.seed, who.temper, column, bucket)
    if found is None:
        return None
    action = ACTIONS[found[0]]
    index = int((now - bucket * BUCKET - found[1]) // STEP)
    if 0 <= index < len(action.steps):
        return Moment(action, action.steps[index])
    return None
