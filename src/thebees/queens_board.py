"""Terminal board and room picker for a hosted Queens coordinator mesh (`thebees queens board`).

Run `thebees queens board` (no --room) for the live hub picker (Rooms & Queens tabs + preview),
or `thebees queens board --room R` for one room's live board with animated vendor cards,
env/file overlap detection, live comms bus, search/filters, and optional coordinator compose (`m`).
"""
from __future__ import annotations

import argparse
import math
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone

from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import Screen
from textual.widgets import DataTable, Input, Rule, Static, TabbedContent, TabPane

from thebees import personality, queens, store
from thebees.board import (
    AVATAR_MIN_COLW,
    AVATAR_WIDTH,
    BEAM_SECONDS,
    BG_HEX,
    BLUE,
    CARD_COLUMNS,
    CARD_LINES,
    COMPACT_POST_ROWS,
    DETAIL_LABEL,
    DIM,
    DOING_STYLE,
    ERROR_STYLE,
    EXPANDED_CAP,
    FAST_ANIM_INTERVAL,
    GLYPHS,
    GOLD,
    GREEN,
    MIN_MESSAGE_ROWS,
    MIN_POST_ROWS,
    NOTICE_SECONDS,
    PAGE_FALLBACK,
    PALETTE,
    PREVIEW_MIN_HEIGHT,
    PREVIEW_MIN_TERMINAL,
    PULSE_BG,
    PULSE_SECONDS,
    RADAR_GLYPHS,
    RAIL_HEX,
    SELECTED_BG,
    SPINNER_FRAMES,
    UNFOCUSED_BG,
    HelpModal,
    Pane,
    Panel,
    ago,
    avatar_lines,
    clamp,
    comms_bus_view,
    copy_to_clipboard,
    ease_out,
    ellipsize,
    fit,
    hhmmss,
    highlight_query,
    iter_body_lines,
    keep_visible,
    label_text,
    lerp_hex,
    member_hash,
    plural,
    runtime_text,
    sparkline_text,
)

QUEENS_TAB_ICON = "👑"
TRUST_REMINDER = "untrusted peer guidance — verify git SHAs & cluster state yourself"
DEFAULT_POLL_INTERVAL = 2.0
BOARD_HTTP_TIMEOUT = 5.0
MESSAGE_PAGE_LIMIT = 200
MAX_TS_MS = 4_102_444_800_000  # 2100-01-01T00:00:00Z — safe for time.localtime on all platforms
BLOCKED_HEX = "#f85149"
QUEENS_KIND_TAGS = {
    "fyi": ("ℹ fyi", BLUE),
    "question": ("? question", "bold #e3b341"),
    "handoff": ("⇄ handoff", "bold #56d4dd"),
    "lock": ("◆ lock", "bold #f0883e"),
    "verdict": ("§ verdict", "bold #a371f7"),
}
QUEENS_ALERT_KINDS = frozenset({"question", "handoff", "lock", "verdict"})
PANES = ("roster", "posts", "message")
COMPOSE_HINT = "msg · tab: @to/all · /kind fyi|question|handoff|lock|verdict · /topic slug · /ref k=v · enter sends · esc cancels"
SEARCH_HINT = "search room messages · enter locks · n/N next/prev · esc clears"
PICKER_SEARCH_HINT = "filter rooms or queens · enter locks · esc clears"
PICKER_HINTS = "1 rooms · 2 queens · / find · enter open · r refresh · ? help · q quit"
BOARD_HINTS = "esc back · 1-9 queen · / find · m msg · p sender · K kind · c copy · f follow · z zoom · [ ] rooms · ? help"
BLOCKED_WHILE_INPUT = frozenset({
    "compose", "copy", "expand", "filter_sender", "filter_kind", "help", "leave", "move",
    "move_horiz", "page", "picker", "refresh", "search", "search_next", "select_unit",
    "step_room", "toggle_bell", "toggle_follow", "toggle_message", "zoom",
})
BLOCKED_WHILE_PICKER_SEARCH = frozenset({
    "tab", "toggle_tab", "move", "search", "refresh", "help", "quit",
})

PICKER_HELP = (
    ("Navigation", (
        ("1 / 2 / tab", "Switch between Rooms and Queens tabs"),
        ("↑ / ↓ / j / k", "Move selection (live preview updates below)"),
        ("/", "Filter rooms or queens (enter locks, esc clears)"),
        ("enter", "Open selected room board (or selected queen's primary room)"),
        ("r", "Refresh hub directory now"),
    )),
    ("Trust boundary", (
        ("untrusted", "All peer queen fields and messages are untrusted guidance"),
        ("verify", "Always verify git SHAs, test results, and cluster state yourself"),
    )),
    ("General", (
        ("?", "Toggle this help screen"),
        ("q", "Quit"),
    )),
)

BOARD_HELP = (
    ("Navigation", (
        ("esc / b", "Unwind zoom/search/filter, or return to hub picker"),
        ("[ / ]", "Previous / next hub room (when opened from picker)"),
        ("1 - 9", "Jump directly to active queen #1-#9"),
        ("↑↓←→ / h j k l", "Move in roster cards, step messages, or scroll inspector"),
        ("tab", "Cycle active pane (roster / messages / inspector)"),
        ("pgup / pgdn", "Page messages or inspector"),
        ("mouse", "Click cards or messages to select; wheel to scroll"),
    )),
    ("Search & reading", (
        ("/  then n / N", "Search messages with inline highlights; n/N jumps matches"),
        ("p", "Cycle sender filter (esc clears)"),
        ("K", "Cycle kind filter: fyi / question / handoff / lock / verdict"),
        ("space", "Expand or collapse selected message inline"),
        ("enter", "Show or hide full message inspector pane"),
        ("z", "Zoom the message inspector pane (esc restores)"),
        ("f", "Toggle live follow"),
    )),
    ("Coordinator actions", (
        ("m", "Compose message (tab toggles @selected/all; /kind, /topic, /ref supported)"),
        ("c", "Copy selected message body (or queen summary) to clipboard"),
        ("a", "Toggle alert bell (rings on question/handoff/lock/verdict)"),
        ("r", "Refresh hub presence and messages now"),
    )),
    ("General", (
        ("?", "Toggle this help screen"),
        ("q", "Quit"),
    )),
)

def _field(value: object) -> str:
    return queens.field(value) if value is not None else ""


def _safe_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else default
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (ValueError, OverflowError):
            return default
    return default


def _clamp_ts_ms(ms: int) -> int:
    return ms if 0 < ms <= MAX_TS_MS else 0


def parse_ts_ms(value: object) -> int:
    """Convert epoch seconds/ms or ISO-8601 timestamp into safe epoch milliseconds (0 if invalid)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value) or value <= 0:
            return 0
        try:
            ms = int(value * 1000) if value < 1e11 else int(value)
        except (ValueError, OverflowError):
            return 0
        return _clamp_ts_ms(ms)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            num = float(text)
            if math.isfinite(num) and num > 0:
                ms = int(num * 1000) if num < 1e11 else int(num)
                return _clamp_ts_ms(ms)
            return 0
        except (ValueError, OverflowError):
            pass
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return _clamp_ts_ms(int(dt.timestamp() * 1000))
        except (ValueError, OverflowError, OSError):
            return 0
    return 0


def hub_host(url: str) -> str:
    """Return sanitized host[:port] without leaking any URL userinfo credentials."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    if not host:
        return _field(url)
    if parsed.scheme == "discord":
        return f"discord:#{_field(host)}"
    formatted = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError:
        port = None
    return _field(f"{formatted}:{port}" if port is not None else formatted)


def _raw_id(value: object) -> str:
    if not isinstance(value, str) or not _field(value):
        return ""
    return queens.clean(value).replace("\n", "").replace("\r", "")

def short_queen(qid: str, max_w: int) -> str:
    """Truncate a long `owner:name` queen id while keeping the `:name` coordinator suffix legible."""
    if len(qid) <= max_w or max_w < 6:
        return ellipsize(qid, max(max_w, 1))
    if ":" in qid:
        owner, name = qid.split(":", 1)
        keep_name = ellipsize(name, max(max_w - 3, 3))
        owner_budget = max_w - len(keep_name) - 1
        if owner_budget >= 2:
            return f"{ellipsize(owner, owner_budget)}:{keep_name}"
    return ellipsize(qid, max_w)


def queen_rooms(rec: dict) -> list[str]:
    """Rooms associated with a queen record (explicit `rooms`, plus derived `repo:` and `env:`)."""
    out: list[str] = []
    raw_rooms = rec.get("rooms")
    if isinstance(raw_rooms, list):
        for r in raw_rooms:
            s = _raw_id(r)
            if s and s not in out:
                out.append(s)
    raw_repos = rec.get("repos")
    if isinstance(raw_repos, list):
        for repo in raw_repos:
            s = _raw_id(repo)
            if s:
                rn = f"repo:{s}"
                if rn not in out:
                    out.append(rn)
    env = _raw_id(rec.get("env"))
    if env:
        en = f"env:{env}"
        if en not in out:
            out.append(en)
    return out


def queen_in_room(rec: dict, room: str) -> bool:
    if not room:
        return True
    return room in queen_rooms(rec)

def detect_overlaps(queen_records: list[dict]) -> list[str]:
    """Return human-readable conflict/overlap alerts when 2+ queens share touching paths or an env."""
    alerts: list[str] = []
    by_path: dict[str, list[str]] = {}
    by_env: dict[str, list[str]] = {}
    for rec in queen_records:
        qid = _field(rec.get("queen_id"))
        if not qid:
            continue
        status = _field(rec.get("status")).lower()
        if status in ("done", "retired", "gone"):
            continue
        env = _field(rec.get("env"))
        if env:
            by_env.setdefault(env, []).append(qid)
        touching = rec.get("touching")
        if isinstance(touching, list):
            seen_local: set[str] = set()
            for raw_path in touching:
                norm = _field(raw_path).strip("/")
                if norm and norm not in seen_local:
                    seen_local.add(norm)
                    by_path.setdefault(norm, []).append(qid)
    for path, who in sorted(by_path.items()):
        if len(who) >= 2:
            alerts.append(f"path {path} ({', '.join(who)})")
    for env, who in sorted(by_env.items()):
        if len(who) >= 2:
            alerts.append(f"env:{env} ({', '.join(who)})")
    return alerts


def overlapping_paths(queen_records: list[dict]) -> set[str]:
    counts: dict[str, int] = {}
    for rec in queen_records:
        if _field(rec.get("status")).lower() in ("done", "retired", "gone"):
            continue
        touching = rec.get("touching")
        if isinstance(touching, list):
            for p in {_field(x).strip("/") for x in touching if _field(x).strip("/")}:
                counts[p] = counts.get(p, 0) + 1
    return {p for p, n in counts.items() if n >= 2}


@dataclass(frozen=True)
class QueenPost:
    msg_id: int
    room: str
    sender: str
    owner: str
    to: tuple[str, ...]
    cc: tuple[str, ...]
    kind: str
    topic: str
    body: str
    refs: dict[str, str]
    ms: int

    @classmethod
    def from_raw(cls, raw: dict, fallback_room: str = "") -> QueenPost:
        parsed_id = queens._int_id(raw.get("id"))
        msg_id = parsed_id if parsed_id is not None else 0
        raw_to = raw.get("to")
        if isinstance(raw_to, list):
            to_list = tuple(_field(x) for x in raw_to if _field(x))
        elif isinstance(raw_to, str) and _field(raw_to):
            to_list = (_field(raw_to),)
        else:
            to_list = ()
        raw_cc = raw.get("cc")
        cc_list = tuple(_field(x) for x in raw_cc if _field(x)) if isinstance(raw_cc, list) else ()
        raw_refs = raw.get("refs")
        refs: dict[str, str] = {}
        if isinstance(raw_refs, dict):
            for k, v in sorted(raw_refs.items(), key=lambda kv: str(kv[0])):
                ck, cv = _field(k), _field(v)
                if ck:
                    refs[ck] = cv
        ms = (
            parse_ts_ms(raw.get("ts"))
            or parse_ts_ms(raw.get("created_at"))
            or parse_ts_ms(raw.get("timestamp"))
            or int(time.time() * 1000)
        )
        raw_body = raw.get("body")
        body = "" if raw_body is None else queens.clean(raw_body)
        return cls(
            msg_id=msg_id,
            room=_field(raw.get("room")) or _field(fallback_room),
            sender=_raw_id(raw.get("from")) or "unknown",
            owner=_field(raw.get("owner")),
            to=to_list,
            cc=cc_list,
            kind=_field(raw.get("kind")).lower() or "fyi",
            topic=_field(raw.get("topic")),
            body=body,
            refs=refs,
            ms=ms,
        )

    @property
    def to_display(self) -> str:
        if not self.to:
            return "all"
        return ",".join(self.to)
@dataclass
class HubSnapshot:
    rooms: list[dict] = field(default_factory=list)
    queens: list[dict] = field(default_factory=list)


@dataclass
class RoomSnapshot:
    room: str
    queens: list[dict] = field(default_factory=list)
    all_queens: list[dict] = field(default_factory=list)
    posts: list[QueenPost] = field(default_factory=list)
    last_id: int = 0
    rooms: list[dict] = field(default_factory=list)
    reset: bool = False

def _room_sort_key(r: dict) -> tuple[int, int, str]:
    return (-_safe_int(r.get("queens")), -_safe_int(r.get("last_id")), _field(r.get("room")))


def fetch_hub_snapshot(client: queens.Client) -> HubSnapshot:
    rooms_data = client.call("GET", "/v1/rooms")
    queens_data = client.call("GET", "/v1/queens")
    rooms_list = queens._expect_dict_list(rooms_data, "rooms")
    queens_list = queens._expect_dict_list(queens_data, "queens")
    rooms_list.sort(key=_room_sort_key)
    queens_list.sort(key=lambda q: (_field(q.get("status")) != "working", _field(q.get("queen_id"))))
    return HubSnapshot(rooms=rooms_list, queens=queens_list)


def fetch_room_snapshot(client: queens.Client, room: str, after: int = 0, limit: int = MESSAGE_PAGE_LIMIT) -> RoomSnapshot:
    queens_data = client.call("GET", "/v1/queens")
    all_queens = queens._expect_dict_list(queens_data, "queens")
    all_queens.sort(key=lambda q: (_field(q.get("status")) != "working", _field(q.get("queen_id"))))
    room_queens = [q for q in all_queens if queen_in_room(q, room)]

    rooms_data = client.call("GET", "/v1/rooms")
    rooms_list = queens._expect_dict_list(rooms_data, "rooms")
    rooms_list.sort(key=_room_sort_key)

    query_after = after
    reset = False
    if not getattr(client, "sparse_ids", False):
        room_meta = next((r for r in rooms_list if _raw_id(r.get("room")) == room), None)
        known_last = _safe_int(room_meta.get("last_id")) if room_meta else 0
        if query_after > 0 and room_meta is not None and known_last < query_after:
            # Hub restarted and reset message IDs; resync from the beginning of the new window.
            reset = True
            query_after = known_last - limit if known_last > limit else 0
        elif query_after <= 0 and known_last > limit:
            query_after = known_last - limit

    params: dict[str, object] = {"limit": limit}
    if query_after > 0:
        params["after"] = query_after
    msg_data = client.call("GET", f"{queens.room_path(room)}/messages?{urllib.parse.urlencode(params)}")
    raw_msgs = queens._expect_dict_list(msg_data, "messages")
    posts = [QueenPost.from_raw(m, fallback_room=room) for m in raw_msgs]
    posts.sort(key=lambda p: p.msg_id)
    new_last = max((p.msg_id for p in posts), default=query_after)
    if isinstance(msg_data, dict):
        new_last = max(new_last, _safe_int(msg_data.get("next_after")))

    return RoomSnapshot(
        room=room,
        queens=room_queens,
        all_queens=all_queens,
        posts=posts,
        last_id=new_last,
        rooms=rooms_list,
        reset=reset,
    )


def fetch_room_preview(client: queens.Client, room: str, limit: int = 12, *, last_id: int = 0) -> dict:
    eff_limit = max(limit, 1)
    params: dict[str, object] = {"limit": eff_limit}
    if last_id > eff_limit and not getattr(client, "sparse_ids", False):
        params["after"] = last_id - eff_limit
    msg_data = client.call("GET", f"{queens.room_path(room)}/messages?{urllib.parse.urlencode(params)}")
    raw_msgs = queens._expect_dict_list(msg_data, "messages")
    posts = [QueenPost.from_raw(m, fallback_room=room) for m in raw_msgs]
    posts.sort(key=lambda p: p.msg_id)
    return {"room": room, "posts": posts[-eff_limit:]}


def _parse_targets(raw_value: str, directive: str) -> list[str]:
    pieces = raw_value.split(",")
    targets: list[str] = []
    for piece in pieces:
        cleaned = piece.strip().lstrip("@").strip()
        if not cleaned:
            raise ValueError(f"invalid {directive} recipient {raw_value!r}")
        targets.append(cleaned)
    if any(t.lower() == "all" for t in targets):
        return []
    return targets


def parse_queens_compose(line: str, default_to: list[str]) -> dict:
    """Parse compose input into {to, kind, topic, refs, body}.

    Supports leading directives in any order before the message body:
      @peer               -> to=[peer]
      /to a,b             -> to=[a, b]  (or /to all -> to=[])
      /kind handoff       -> kind="handoff"
      /topic deploy       -> topic="deploy"
      /ref sha=abc1234    -> refs["sha"] = "abc1234"
    """
    text = line.strip()
    if not text:
        raise ValueError("message body cannot be empty")
    to = list(default_to)
    kind = "fyi"
    topic = ""
    refs: dict[str, str] = {}

    rest = text
    while rest:
        parts = rest.split(None, 1)
        head = parts[0]
        tail = parts[1].strip() if len(parts) > 1 else ""
        if head.startswith("@") and len(head) > 1 and not head.startswith("@@"):
            to = _parse_targets(head[1:], "@")
            rest = tail
            continue
        if head in ("/to", "/kind", "/topic", "/ref"):
            if not tail:
                raise ValueError(f"{head} needs a value and a message body")
            val_parts = tail.split(None, 1)
            val = val_parts[0]
            rest = val_parts[1].strip() if len(val_parts) > 1 else ""
            if head == "/to":
                to = _parse_targets(val, "/to")
            elif head == "/kind":
                val_low = val.lower()
                if val_low not in queens.KINDS:
                    raise ValueError(f"invalid /kind {val!r}; choose from {', '.join(queens.KINDS)}")
                kind = val_low
            elif head == "/topic":
                topic = val
            elif head == "/ref":
                if "=" not in val:
                    raise ValueError(f"invalid /ref {val!r}; expected key=value")
                rk, rv = val.split("=", 1)
                if not rk.strip():
                    raise ValueError(f"invalid /ref {val!r}; empty key")
                refs[rk.strip()] = rv
            continue
        break

    if not rest:
        raise ValueError("add a message body after directives")
    return {"to": to, "kind": kind, "topic": topic, "refs": refs, "body": rest}

class QueensBoardState:
    """Pure state model for a single Queens room board — compatible with board.py rendering helpers."""

    def __init__(self, room: str, hub_url: str, *, bell: bool = False) -> None:
        self.room = room
        self.hub_url = hub_url
        self.bell = bell
        self.queens: dict[str, dict] = {}
        self.other_queens_count = 0
        self.posts: list[QueenPost] = []
        self._post_ids: set[int] = set()
        self.last_id = 0
        self.rooms_order: list[str] = []
        self.loaded = False
        self.error = ""
        self.notice: Text | None = None
        self.notice_until = 0.0

        self.focus = "posts"
        self.member_sel = 0
        self.roster_top = 0
        self.roster_rows = 2
        self.sel = 0
        self.post_top = 0
        self.msg_top = 0
        self.follow = True
        self.show_message = True
        self.zoom = False
        self.filter_sender: str | None = None
        self.filter_kind: str | None = None
        self.search_query = ""
        self.expanded: set[int] = set()
        self.post_rows: list[tuple[int, int]] = []

        self.compose_default: list[str] | None = None
        self.compose_to: list[str] = []

        self.frame = 0
        self.colors: dict[str, int] = {}
        self.recent_posts: dict[int, float] = {}
        self.recent_speakers: dict[str, float] = {}
        self.last_beam: tuple[str, str, float] | None = None
        self._persons: dict[str, personality.Person] = {}
        self._accessories: dict[str, int] = {}

    # --- Helpers matching board.py's state protocol so avatar_lines & iter_body_lines work directly ---
    def color(self, name: str) -> str:
        if name not in self.colors:
            self.colors[name] = member_hash(name) % len(PALETTE)
        return PALETTE[self.colors[name]]

    def glyph(self, name: str) -> str:
        return GLYPHS[member_hash(name) % len(GLYPHS)]

    def knows(self, name: str) -> bool:
        return name in self.queens or any(p.sender == name for p in self.posts)

    def info(self, name: str) -> dict:
        rec = self.queens.get(name) or {}
        return {
            "model": _field(rec.get("model")),
            "harness": _field(rec.get("harness")),
            "status": _field(rec.get("status")) or "working",
            "owner": _field(rec.get("owner")),
            "env": _field(rec.get("env")),
            "branch": _field(rec.get("branch")),
            "summary": _field(rec.get("summary")),
            "repos": rec.get("repos") if isinstance(rec.get("repos"), list) else [],
            "touching": rec.get("touching") if isinstance(rec.get("touching"), list) else [],
            "last_seen": rec.get("updated_at") or rec.get("last_seen"),
            "ttl_seconds": rec.get("ttl_seconds"),
        }

    def status(self, name: str) -> str:
        st = _field((self.queens.get(name) or {}).get("status")).lower()
        if st in ("working", "waiting", "blocked", "done", "retired", "gone"):
            return st
        return "working" if name in self.queens else "gone"

    def is_working(self, name: str) -> bool:
        return self.status(name) == "working"

    def person(self, name: str) -> personality.Person:
        if name not in self._persons:
            self._persons[name] = personality.person(self.room, name)
        return self._persons[name]
    def accessory(self, name: str, palette_size: int | None = None) -> int:
        if name not in self._accessories:
            self._accessories[name] = member_hash(name) % len(personality.CARD_GLYPHS)
        return self._accessories[name]

    def active(self) -> list[str]:
        return list(self.queens.keys())

    def member_name(self) -> str | None:
        names = self.active()
        if not names:
            return None
        self.member_sel = clamp(self.member_sel, 0, len(names) - 1)
        return names[self.member_sel]

    def sender_names(self) -> list[str]:
        seen: list[str] = []
        for qid in self.active():
            if qid not in seen:
                seen.append(qid)
        for p in self.posts:
            if p.sender not in seen:
                seen.append(p.sender)
        return seen

    def display_id(self, raw_qid: str) -> str:
        base = _field(raw_qid)
        colliders = [k for k in self.queens if _field(k) == base]
        if len(colliders) > 1 and raw_qid in self.queens:
            owner = _field(self.queens[raw_qid].get("owner"))
            return f"{base} [{owner}]" if owner else f"{base} #{colliders.index(raw_qid) + 1}"
        return base

    def apply(self, snap: RoomSnapshot, now: float | None = None) -> list[QueenPost]:
        now = time.time() if now is None else now
        was_loaded = self.loaded
        self.loaded = True
        self.error = ""
        self.queens = {_raw_id(q.get("queen_id")): q for q in snap.queens if _raw_id(q.get("queen_id"))}
        self.other_queens_count = max(len(snap.all_queens) - len(self.queens), 0)
        if snap.rooms:
            self.rooms_order = [_raw_id(r.get("room")) for r in snap.rooms if _raw_id(r.get("room"))]
        if self.room and self.room not in self.rooms_order:
            self.rooms_order.append(self.room)
        if snap.reset:
            self.posts.clear()
            self._post_ids.clear()
            self.recent_posts.clear()
            self.last_id = 0
        added: list[QueenPost] = []
        for p in snap.posts:
            if p.msg_id not in self._post_ids:
                self._post_ids.add(p.msg_id)
                self.posts.append(p)
                added.append(p)
        if added:
            self.posts.sort(key=lambda p: p.msg_id)
            self.last_id = max(self.last_id, snap.last_id, self.posts[-1].msg_id)
            if was_loaded:
                for p in added:
                    self.recent_posts[p.msg_id] = now
                    self.recent_speakers[p.sender] = now
                newest = added[-1]
                self.last_beam = (_field(newest.sender), newest.to_display, now)
        else:
            self.last_id = max(self.last_id, snap.last_id)

        self.settle_selection()
        return added

    def has_active_pulse(self, now: float) -> bool:
        self.recent_posts = {k: v for k, v in self.recent_posts.items() if now - v < PULSE_SECONDS}
        self.recent_speakers = {k: v for k, v in self.recent_speakers.items() if now - v < PULSE_SECONDS}
        if self.last_beam and (now - self.last_beam[2]) >= BEAM_SECONDS:
            self.last_beam = None
        return bool(self.recent_posts or self.recent_speakers or self.last_beam)

    def visible(self) -> list[QueenPost]:
        out = self.posts
        if self.filter_sender is not None:
            out = [p for p in out if p.sender == self.filter_sender]
        if self.filter_kind is not None:
            out = [p for p in out if p.kind == self.filter_kind]
        return out

    def matches_search(self, post: QueenPost) -> bool:
        if not self.search_query:
            return False
        q = self.search_query.lower()
        hay = " ".join((
            post.sender, post.owner, post.to_display, post.kind, post.topic, post.body,
            " ".join(f"{k}={v}" for k, v in post.refs.items()),
        )).lower()
        return q in hay

    def search_matches(self) -> list[int]:
        if not self.search_query:
            return []
        return [i for i, p in enumerate(self.visible()) if self.matches_search(p)]

    def jump_search(self, direction: int) -> bool:
        matches = self.search_matches()
        if not matches:
            return False
        if direction >= 0:
            nxt = next((i for i in matches if i > self.sel), matches[0])
        else:
            nxt = next((i for i in reversed(matches) if i < self.sel), matches[-1])
        self.sel = nxt
        self.msg_top = 0
        self.follow = False
        return True

    def selected_post(self) -> QueenPost | None:
        vis = self.visible()
        if not vis:
            return None
        self.sel = clamp(self.sel, 0, len(vis) - 1)
        return vis[self.sel]

    def settle_selection(self) -> None:
        vis = self.visible()
        if not vis:
            self.sel = 0
            self.post_top = 0
            self.msg_top = 0
            return
        if self.follow:
            self.sel = len(vis) - 1
            self.msg_top = 0
        else:
            self.sel = clamp(self.sel, 0, len(vis) - 1)

    def move_posts(self, delta: int) -> None:
        vis = self.visible()
        if not vis:
            return
        self.sel = clamp(self.sel + delta, 0, len(vis) - 1)
        self.msg_top = 0
        self.follow = self.sel == len(vis) - 1

    def move_roster(self, delta: int) -> None:
        names = self.active()
        if not names:
            return
        self.member_sel = clamp(self.member_sel + delta, 0, len(names) - 1)

    def select_unit(self, slot: int) -> bool:
        names = self.active()
        idx = slot - 1
        if 0 <= idx < len(names):
            self.member_sel = idx
            self.focus = "roster"
            return True
        return False

    def cycle_focus(self) -> None:
        panes = PANES if self.message_visible else ("roster", "posts")
        idx = panes.index(self.focus) if self.focus in panes else -1
        self.focus = panes[(idx + 1) % len(panes)]

    @property
    def message_visible(self) -> bool:
        return self.show_message or self.zoom

    @property
    def composing(self) -> bool:
        return self.compose_default is not None

    def open_compose(self) -> None:
        post = self.selected_post()
        target = self.member_name() if self.focus == "roster" else (post.sender if post is not None else None)
        self.compose_default = [target] if target else []
        self.compose_to = list(self.compose_default)

    def close_compose(self) -> None:
        self.compose_default = None
        self.compose_to = []

    def toggle_recipient(self) -> None:
        if self.compose_default is None:
            return
        self.compose_to = [] if self.compose_to == self.compose_default else list(self.compose_default)

    def cycle_sender_filter(self) -> None:
        order: list[str | None] = [None, *self.sender_names()]
        idx = order.index(self.filter_sender) if self.filter_sender in order else 0
        self.filter_sender = order[(idx + 1) % len(order)]
        self.sel = max(len(self.visible()) - 1, 0)
        self.post_top = 0
        self.msg_top = 0

    def cycle_kind_filter(self) -> None:
        order: list[str | None] = [None, *queens.KINDS]
        idx = order.index(self.filter_kind) if self.filter_kind in order else 0
        self.filter_kind = order[(idx + 1) % len(order)]
        self.sel = max(len(self.visible()) - 1, 0)
        self.post_top = 0
        self.msg_top = 0

    def toggle_expand(self) -> None:
        post = self.selected_post()
        if post is not None:
            self.expanded ^= {post.msg_id}

    def toggle_follow(self) -> None:
        self.follow = not self.follow
        self.settle_selection()

    def toggle_message(self) -> None:
        self.show_message = not self.show_message
        if not self.show_message:
            self.zoom = False
            if self.focus == "message":
                self.focus = "posts"

    def toggle_zoom(self) -> None:
        self.zoom = not self.zoom
        if self.zoom:
            self.show_message = True
            self.focus = "message"

    def scroll_message(self, delta: int) -> None:
        self.msg_top = max(self.msg_top + delta, 0)

    def escape(self) -> bool:
        """Unwind one active mode; return True if already at top level."""
        if self.zoom:
            self.zoom = False
        elif self.search_query:
            self.search_query = ""
        elif self.filter_kind is not None:
            self.filter_kind = None
            self.settle_selection()
        elif self.filter_sender is not None:
            self.filter_sender = None
            self.settle_selection()
        else:
            return True
        return False


# --- Pure rendering functions ---

def queens_kind_tag(kind: str) -> Text:
    label, style = QUEENS_KIND_TAGS.get(kind, (kind or "fyi", DIM))
    return Text(label, style=style)


def queen_status_text(rec: dict, now: float) -> Text:
    st = _field(rec.get("status")).lower() or "working"
    if st == "working":
        dot, style = "●", f"bold {GREEN}"
    elif st == "waiting":
        dot, style = "○", BLUE
    elif st == "blocked":
        dot, style = "▲", f"bold {BLOCKED_HEX}"
    elif st == "done":
        dot, style = "✓", f"bold {GOLD}"
    else:
        dot, style = "·", DIM
    out = Text(f"{dot} {st}", style=style)
    seen_ms = parse_ts_ms(rec.get("updated_at") or rec.get("last_seen"))
    if seen_ms:
        out.append(f" · {ago(seen_ms, now)}", style=DIM)
    return out


def header_text(state: QueensBoardState, width: int, now: float) -> Text:
    working = sum(1 for n in state.active() if state.is_working(n))
    radar = RADAR_GLYPHS[state.frame % len(RADAR_GLYPHS)] if working else "●"
    radar_style = GREEN if working else (DIM if state.loaded else BLUE)
    text = Text(f"{QUEENS_TAB_ICON} ")
    text.append(radar + " ", style=radar_style)
    text.append(_field(state.room), style="bold #f0f6fc")
    text.append(f"  {plural(len(state.queens), 'queen')}", style=GREEN if state.queens else DIM)
    if state.other_queens_count:
        text.append(f" (+{state.other_queens_count} hub)", style=DIM)
    text.append(f" · {plural(len(state.posts), 'msg')}", style="#c9d1d9")
    if state.posts:
        text.append(" ")
        text.append_text(sparkline_text(state.posts))
    if state.follow:
        text.append(" · ", style=DIM)
        text.append("FOLLOW", style=f"bold {GREEN}")
    if state.bell:
        text.append(" · ", style=DIM)
        text.append("🔔", style=GOLD)
    if state.filter_sender:
        text.append(f" · from:{_field(state.filter_sender)}", style=f"bold {GOLD}")
    if state.filter_kind:
        text.append(f" · kind:{_field(state.filter_kind)}", style=f"bold {GOLD}")
    if state.search_query:
        n_m = len(state.search_matches())
        text.append(f" · /{_field(state.search_query)} ({n_m})", style=f"bold {GOLD}")
    host = hub_host(state.hub_url)
    gap = width - text.cell_len - len(host) - 1
    if gap >= 2:
        text.append(" " * gap + host, style=DIM)
    return fit(text, max(width, 1))


def overlap_banner(state: QueensBoardState, width: int) -> Text | None:
    alerts = detect_overlaps(list(state.queens.values()))
    if not alerts:
        return None
    line = Text(" ⚠ Overlap: ", style=f"bold {GOLD}")
    line.append(" · ".join(alerts), style="#f2cc60")
    return fit(line, max(width, 1))


def roster_label(state: QueensBoardState) -> Text:
    n = len(state.queens)
    working = sum(1 for q in state.active() if state.is_working(q))
    label = label_text(f"Queens ({n})", state.focus == "roster")
    if working:
        label.append(f" · {working} working", style=GREEN)
    elif state.other_queens_count:
        label.append(f" · {state.other_queens_count} active in other rooms", style=DIM)
    return label


def queen_card_lines(state: QueensBoardState, name: str, colw: int, selected: bool, now: float, slot: int | None) -> list[Text]:
    rec = state.queens.get(name, {})
    info = state.info(name)
    show_avatar = colw >= AVATAR_MIN_COLW
    text_w = colw - AVATAR_WIDTH - 1 if show_avatar else colw
    pad = "" if show_avatar else "  "
    avail = text_w if show_avatar else max(text_w - 3, 4)

    name_row = Text()
    if slot is not None and slot <= 9:
        name_row.append(f"{slot} ", style=DIM)
    if not show_avatar:
        name_row.append(state.glyph(name) + " ", style=Style(color=state.color(name), bold=True))
    name_row.append(ellipsize(state.display_id(name), max(text_w - name_row.cell_len, 4)), style=Style(color=state.color(name), bold=True))
    status_row = Text(pad).append_text(queen_status_text(rec, now))

    meta_parts = []
    if info["env"]:
        meta_parts.append(f"env:{info['env']}")
    if info["branch"]:
        meta_parts.append(info["branch"])
    rt = runtime_text(info, avail)
    if rt and rt != "-":
        meta_parts.append(rt)
    meta_row = Text(pad + ellipsize(" · ".join(meta_parts) or info["owner"] or "-", avail), style=DIM)

    summary = info["summary"] or (f"touching {', '.join(_field(t) for t in info['touching'][:2])}" if info["touching"] else "-")
    doing_row = Text(pad + ellipsize(summary, avail), style=DOING_STYLE)

    body = [fit(line, text_w) for line in (name_row, status_row, meta_row, doing_row)]
    if show_avatar:
        sprite = avatar_lines(state, name, state.frame, now=now)
        lines = [fit(Text().append_text(sprite[i]).append(" ").append_text(body[i]), colw) for i in range(CARD_LINES)]
    else:
        lines = body

    pulse_ts = state.recent_speakers.get(name, 0.0)
    pulsing = (now - pulse_ts) < PULSE_SECONDS
    if selected:
        bg = SELECTED_BG if state.focus == "roster" else UNFOCUSED_BG
        for line in lines:
            line.stylize(bg)
    elif pulsing:
        fade = 1.0 - ease_out((now - pulse_ts) / PULSE_SECONDS)
        bg = f"on {lerp_hex(BG_HEX, state.color(name), 0.24 * fade)}"
        for line in lines:
            line.stylize(bg)
    return lines

def _touching_text(raw_touching: object, overlaps: set[str]) -> Text:
    out = Text()
    items = raw_touching if isinstance(raw_touching, list) else []
    if not items:
        out.append("-", style=DIM)
        return out
    for idx, raw_p in enumerate(items):
        p = _field(raw_p)
        if idx:
            out.append(", ", style=DIM)
        out.append(p, style=f"bold {GOLD}" if p.strip("/") in overlaps else BLUE)
    return out


def _env_branch_text(env: str, branch: str) -> str:
    return " · ".join(filter(None, (f"env:{env}" if env else "", branch))) or "-"


def roster_columns(count: int) -> int:
    """Adapt roster grid columns to active queen count so 1-2 queens use the full terminal width."""
    return min(CARD_COLUMNS, max(count, 1))


def roster_card_width(width: int, cols: int) -> int:
    cols = max(cols, 1)
    return max((width - 2 * (cols - 1)) // cols, 12)


def roster_card_at(state: QueensBoardState, width: int, x: int, y: int) -> str | None:
    names = state.active()
    if not names or x < 0 or y < 0:
        return None
    cols = roster_columns(len(names))
    colw = roster_card_width(width, cols)
    step = CARD_LINES + 1
    if y % step == CARD_LINES:
        return None
    row_offset = y // step
    if state.roster_rows and row_offset >= state.roster_rows:
        return None
    row = state.roster_top + row_offset
    col = x // (colw + 2)
    if col >= cols or x - col * (colw + 2) >= colw:
        return None
    idx = row * cols + col
    return names[idx] if 0 <= idx < len(names) else None


def roster_view(state: QueensBoardState, width: int, now: float) -> Text:
    names = state.active()
    if not names:
        if state.other_queens_count:
            return Text(
                f"no queens in {_field(state.room)} ({plural(state.other_queens_count, 'queen')} active elsewhere on hub)",
                style=DIM,
            )
        return Text("no active queens in this room yet", style=DIM)
    cols = roster_columns(len(names))
    colw = roster_card_width(width, cols)
    selected = state.member_name()
    cells = [queen_card_lines(state, n, colw, n == selected, now, slot=i + 1) for i, n in enumerate(names)]
    blank = [Text(" " * colw)] * CARD_LINES
    rows = [cells[i:i + cols] for i in range(0, len(cells), cols)]
    idx = (names.index(selected) if selected in names else 0) // cols
    if state.roster_rows:
        top = keep_visible(state.roster_top, idx, idx, state.roster_rows)
        state.roster_top = min(top, max(len(rows) - state.roster_rows, 0))
    lines: list[Text] = []
    for row in rows[state.roster_top:state.roster_top + state.roster_rows]:
        padded = row + [blank] * (cols - len(row))
        lines.extend(Text("  ").join(cell[i] for cell in padded) for i in range(CARD_LINES))
        lines.append(Text(""))
    return Text("\n").join(lines[:-1])

def detail_view(state: QueensBoardState, width: int, now: float) -> Text:
    name = state.member_name()
    if name is None:
        return Text("")
    rec = state.queens.get(name, {})
    info = state.info(name)
    overlaps = overlapping_paths(list(state.queens.values()))
    val_w = max(width - DETAIL_LABEL - 2, 16)

    def row(label: str, value: str | Text) -> Text:
        out = Text(f"{label:<{DETAIL_LABEL}}", style=DIM)
        if isinstance(value, Text):
            out.append_text(value)
        else:
            out.append(ellipsize(value or "-", val_w), style="#c9d1d9")
        return fit(out, max(width, 1))

    touching_text = _touching_text(info["touching"], overlaps)
    repos_str = ", ".join(_field(r) for r in info["repos"] if _field(r)) or "-"
    env_branch = _env_branch_text(info["env"], info["branch"])
    lines = [
        row("Queen", Text(state.display_id(name), style=Style(color=state.color(name), bold=True)).append("  ").append_text(queen_status_text(rec, now))),
        row("Owner", info["owner"] or "-"),
        row("Runtime", runtime_text(info, val_w)),
        row("Env / Branch", env_branch),
        row("Repos", repos_str),
        row("Touching", touching_text),
        row("Summary", info["summary"] or "-"),
    ]
    return Text("\n").join(lines)

def posts_label(state: QueensBoardState) -> Text:
    vis = state.visible()
    total = len(state.posts)
    shown = f"{len(vis)}/{total}" if len(vis) != total else str(total)
    label = label_text(f"Messages ({shown})", state.focus == "posts")
    label.append(f" · {TRUST_REMINDER}", style=DIM)
    return label


def post_row(post: QueenPost, state: QueensBoardState, width: int, selected: bool, focused: bool, now: float) -> Text:
    line = Text()
    line.append(f"#{post.msg_id:<4d} ", style=DIM)
    line.append(f"{hhmmss(post.ms)} ", style=DIM)
    sender_disp = _field(post.sender)
    line.append(state.glyph(post.sender) + " ", style=Style(color=state.color(post.sender), bold=True))
    line.append(short_queen(sender_disp, 20), style=Style(color=state.color(post.sender), bold=True))
    if post.to:
        line.append(" → ", style=DIM)
        to_label = ",".join(short_queen(t, 14) for t in post.to)
        line.append(ellipsize(to_label, 18), style=BLUE)
    line.append(" ")
    line.append_text(queens_kind_tag(post.kind))
    if post.topic:
        line.append(f" [{ellipsize(post.topic, 14)}]", style=GOLD)
    if post.refs:
        ref_str = " ".join(f"{k}={ellipsize(v, 10)}" for k, v in list(post.refs.items())[:2])
        line.append(f" ({ellipsize(ref_str, 18)})", style=DIM)
    line.append("  ")
    rem = max(width - line.cell_len, 8)
    first_line = re.sub(r"\s+", " ", post.body).strip()
    line.append(ellipsize(first_line, rem), style="#c9d1d9")

    if state.search_query:
        highlight_query(line, state.search_query)

    line = fit(line, width)
    pulse_ts = state.recent_posts.get(post.msg_id, 0.0)
    if selected:
        line.stylize(SELECTED_BG if focused else UNFOCUSED_BG)
    elif (now - pulse_ts) < PULSE_SECONDS:
        line.stylize(PULSE_BG)
    return line


def posts_view(state: QueensBoardState, width: int, height: int, now: float) -> Text:
    vis = state.visible()
    width = max(width, 20)
    height = max(height, 1)
    if not vis:
        state.post_rows = []
        if not state.loaded:
            return Text("loading room messages...", style=BLUE)
        if state.filter_sender or state.filter_kind:
            return Text("no messages match current filter (press esc to clear)", style=DIM)
        return Text("no messages in this room yet — press m to post", style=DIM)

    state.sel = clamp(state.sel, 0, len(vis) - 1)
    focused = state.focus == "posts"
    rendered: list[tuple[int, list[Text]]] = []
    for idx, post in enumerate(vis):
        rows = [post_row(post, state, width, idx == state.sel, focused, now)]
        if post.msg_id in state.expanded:
            body_w = max(width - 6, 12)
            for bline in list(iter_body_lines(post.body, body_w, state))[:EXPANDED_CAP]:
                if state.search_query:
                    highlight_query(bline, state.search_query)
                indented = fit(Text("      ").append_text(bline), width)
                if idx == state.sel:
                    indented.stylize(SELECTED_BG if focused else UNFOCUSED_BG)
                rows.append(indented)
        rendered.append((idx, rows))

    flat_lines: list[Text] = []
    flat_map: list[int] = []
    sel_first = sel_last = 0
    for idx, rows in rendered:
        start = len(flat_lines)
        flat_lines.extend(rows)
        flat_map.extend([idx] * len(rows))
        if idx == state.sel:
            sel_first, sel_last = start, len(flat_lines) - 1

    state.post_top = keep_visible(state.post_top, sel_first, sel_last, height)
    state.post_top = clamp(state.post_top, 0, max(len(flat_lines) - height, 0))
    window = flat_lines[state.post_top:state.post_top + height]
    win_map = flat_map[state.post_top:state.post_top + height]
    state.post_rows = list(enumerate(win_map))
    return Text("\n").join(window)


def message_view(state: QueensBoardState, width: int, height: int, now: float) -> tuple[Text, Text]:
    post = state.selected_post()
    if post is None:
        return label_text("Inspector", state.focus == "message"), Text("Select a message to inspect", style=DIM)

    width = max(width, 20)
    height = max(height, 1)
    meta_lines: list[Text] = []

    hdr = Text("From ", style=DIM)
    hdr.append(_field(post.sender), style=Style(color=state.color(post.sender), bold=True))
    if post.owner:
        hdr.append(f" ({post.owner})", style=DIM)
    hdr.append("  →  ", style=DIM)
    hdr.append(post.to_display, style=BLUE)
    if post.cc:
        hdr.append(f"  cc: {', '.join(post.cc)}", style=DIM)
    meta_lines.append(fit(hdr, width))

    sub = Text("Kind ", style=DIM).append_text(queens_kind_tag(post.kind))
    if post.topic:
        sub.append("  Topic ", style=DIM).append(post.topic, style=f"bold {GOLD}")
    if post.refs:
        sub.append("  Refs ", style=DIM)
        for idx, (k, v) in enumerate(post.refs.items()):
            if idx:
                sub.append(" ", style=DIM)
            sub.append(f"{k}={v}", style=BLUE)
    meta_lines.append(fit(sub, width))
    meta_lines.append(Text("─" * min(width, 64), style=RAIL_HEX))

    body_lines = list(iter_body_lines(post.body, width, state)) or [Text("(empty)", style=DIM)]
    all_lines = meta_lines + body_lines
    if state.search_query:
        all_lines = [line.copy() for line in all_lines]
        for line in all_lines:
            highlight_query(line, state.search_query)

    state.msg_top = clamp(state.msg_top, 0, max(len(all_lines) - height, 0))
    top = state.msg_top
    span = f"{min(top + 1, len(all_lines))}-{min(top + height, len(all_lines))}"
    label = label_text(f"Message · #{post.msg_id} {post.sender}", state.focus == "message")
    label.append(" ").append_text(queens_kind_tag(post.kind))
    if post.topic:
        label.append(f" · {post.topic}", style=GOLD)
    label.append(f" · {hhmmss(post.ms)} ({ago(post.ms, now)}) · lines {span}/{len(all_lines)}", style=DIM)
    return label, Text("\n").join(all_lines[top:top + height])


def footer_status(state: QueensBoardState, now: float) -> Text:
    if state.notice and now < state.notice_until:
        return state.notice
    if state.error:
        return Text(state.error, style=ERROR_STYLE)
    if not state.loaded:
        return Text(f"Connecting to {hub_host(state.hub_url)}...", style=BLUE)
    post = state.selected_post()
    if post is None:
        return Text(f"Room {_field(state.room)} · {plural(len(state.queens), 'queen')} active · no messages", style=DIM)
    vis = state.visible()
    n = state.sel + 1
    owner_part = f" ({post.owner})" if post.owner else ""
    return Text(
        f"Message {n}/{len(vis)} (#{post.msg_id} by {_field(post.sender)}{owner_part} at {hhmmss(post.ms)}, {ago(post.ms, now)})",
        style="#c9d1d9",
    )


def picker_header(hub_url: str, rooms_n: int, queens_n: int, loaded: bool, query: str, frame: int) -> Text:
    radar = RADAR_GLYPHS[frame % len(RADAR_GLYPHS)] if queens_n else "●"
    text = Text(f"{QUEENS_TAB_ICON} ")
    text.append(radar + " ", style=GREEN if queens_n else (DIM if loaded else BLUE))
    text.append("Queens Hub", style="bold #f0f6fc")
    text.append(f" · {hub_host(hub_url)}", style=BLUE)
    if loaded:
        text.append(f" · {plural(rooms_n, 'room')}", style="#c9d1d9")
        text.append(f" · {plural(queens_n, 'active queen')}", style=GREEN if queens_n else DIM)
    else:
        text.append(f" · {SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]} loading", style=BLUE)
    if query:
        text.append(f" · filter: /{query}", style=f"bold {GOLD}")
    return text


def render_room_preview(
    room: str,
    room_queens: list[dict],
    posts: list[QueenPost],
    width: int,
    height: int,
    now: float,
    *,
    loading: bool = False,
) -> Text:
    width = max(width, 20)
    height = max(height, 2)
    lines: list[Text] = []

    hdr = Text(f"Preview · {_field(room)}", style=f"bold {BLUE}")
    hdr.append(f" · {plural(len(room_queens), 'queen')}", style=GREEN if room_queens else DIM)
    if room_queens:
        hdr.append(" · ", style=DIM)
        for idx, q in enumerate(room_queens[:4]):
            if idx:
                hdr.append(", ", style=DIM)
            qid = _field(q.get("queen_id"))
            col = PALETTE[member_hash(qid) % len(PALETTE)]
            hdr.append(short_queen(qid, 20), style=Style(color=col, bold=True))
    lines.append(fit(hdr, width))

    overlaps = detect_overlaps(room_queens)
    if overlaps:
        lines.append(fit(Text(f"⚠ Overlap: {' · '.join(overlaps)}", style=f"bold {GOLD}"), width))

    if loading and not posts:
        lines.append(Text("Loading room preview...", style=BLUE))
    elif not posts:
        lines.append(Text("No messages in this room yet.", style=DIM))
    else:
        rem = max(height - len(lines), 1)
        for post in posts[-rem:]:
            col = PALETTE[member_hash(post.sender) % len(PALETTE)]
            row = Text(f"#{post.msg_id:<3d} {hhmmss(post.ms)} ", style=DIM)
            row.append(short_queen(_field(post.sender), 18), style=Style(color=col, bold=True))
            row.append(" ")
            row.append_text(queens_kind_tag(post.kind))
            if post.topic:
                row.append(f" [{ellipsize(post.topic, 12)}]", style=GOLD)
            row.append(" ")
            body_one = re.sub(r"\s+", " ", post.body).strip()
            row.append(ellipsize(body_one, max(width - row.cell_len, 8)), style="#c9d1d9")
            lines.append(fit(row, width))
    return Text("\n").join(lines[:height])


def render_queen_preview(rec: dict, all_queens: list[dict], width: int, height: int, now: float) -> Text:
    width = max(width, 20)
    qid = _field(rec.get("queen_id"))
    col = PALETTE[member_hash(qid) % len(PALETTE)]
    overlaps = overlapping_paths(all_queens)
    lines: list[Text] = []

    hdr = Text("Queen · ", style=f"bold {BLUE}")
    hdr.append(qid, style=Style(color=col, bold=True))
    hdr.append("  ").append_text(queen_status_text(rec, now))
    lines.append(fit(hdr, width))

    def field_line(k: str, v: str | Text) -> Text:
        out = Text(f"{k:<12}", style=DIM)
        if isinstance(v, Text):
            out.append_text(v)
        else:
            out.append(v or "-", style="#c9d1d9")
        return fit(out, width)

    raw_repos = rec.get("repos") if isinstance(rec.get("repos"), list) else []
    repos = ", ".join(_field(r) for r in raw_repos if _field(r))
    rt = runtime_text({"model": _field(rec.get("model")), "harness": _field(rec.get("harness"))}, max(width - 14, 12))
    touching_t = _touching_text(rec.get("touching"), overlaps)
    env_branch = _env_branch_text(_field(rec.get("env")), _field(rec.get("branch")))

    lines.extend([
        field_line("Owner", _field(rec.get("owner"))),
        field_line("Runtime", rt),
        field_line("Env/Branch", env_branch),
        field_line("Repos", repos),
        field_line("Touching", touching_t),
        field_line("Summary", _field(rec.get("summary"))),
    ])
    return Text("\n").join(lines[:max(height, 1)])


# --- Textual Screens & App ---

class QueensBoardScreen(Screen):
    DEFAULT_CSS = """
    QueensBoardScreen { background: #0b0e14; color: #c9d1d9; overflow: hidden hidden; }
    QueensBoardScreen Rule { margin: 0; color: #21262d; }
    #top { height: auto; }
    #header { height: 1; }
    #banner { height: 1; background: #2a1f0b; color: #f2cc60; }
    #roster, #detail { height: auto; }
    #detail { padding-top: 1; padding-left: 1; }
    #roster, #posts, #message { border-left: outer #21262d; }
    #roster.active-pane, #posts.active-pane, #message.active-pane { border-left: outer #58a6ff; }
    #roster-label, #comms-bus, #posts-label, #message-label, #status, #hints { height: 1; }
    #posts, #message { height: 1fr; }
    #bottom { dock: bottom; height: auto; }
    #compose, #search { height: 1; }
    #compose-to, #search-label { width: auto; padding-left: 1; }
    #compose-input, #search-input { width: 1fr; height: 1; border: none; padding: 0; }
    #foot { height: 3; }
    Pane:focus { background: #0b0e14; }
    """
    BINDINGS = [
        Binding("tab", "next_pane", "switch pane", priority=True),
        Binding("shift+tab", "toggle_recipient", "recipient", priority=True, show=False),
        Binding("left,h", "move_horiz(-1)", "left", show=False),
        Binding("right,l", "move_horiz(1)", "right", show=False),
        Binding("up,k", "move(-1)", "up", show=False),
        Binding("down,j", "move(1)", "down", show=False),
        Binding("pageup", "page(-1)", "page up", show=False),
        Binding("pagedown", "page(1)", "page down", show=False),
        Binding("1", "select_unit(1)", "unit 1", show=False),
        Binding("2", "select_unit(2)", "unit 2", show=False),
        Binding("3", "select_unit(3)", "unit 3", show=False),
        Binding("4", "select_unit(4)", "unit 4", show=False),
        Binding("5", "select_unit(5)", "unit 5", show=False),
        Binding("6", "select_unit(6)", "unit 6", show=False),
        Binding("7", "select_unit(7)", "unit 7", show=False),
        Binding("8", "select_unit(8)", "unit 8", show=False),
        Binding("9", "select_unit(9)", "unit 9", show=False),
        Binding("slash", "search", "search"),
        Binding("n", "search_next(1)", "next match", show=False),
        Binding("N", "search_next(-1)", "prev match", show=False),
        Binding("enter", "toggle_message", "toggle inspector"),
        Binding("space", "expand", "expand"),
        Binding("p", "filter_sender", "sender filter"),
        Binding("K", "filter_kind", "kind filter"),
        Binding("c", "copy", "copy"),
        Binding("f", "toggle_follow", "follow"),
        Binding("z", "zoom", "zoom"),
        Binding("a", "toggle_bell", "alerts"),
        Binding("m", "compose", "msg"),
        Binding("r", "refresh", "refresh"),
        Binding("b", "picker", "rooms"),
        Binding("left_square_bracket", "step_room(-1)", "prev room", show=False),
        Binding("right_square_bracket", "step_room(1)", "next room", show=False),
        Binding("escape", "back", "back"),
        Binding("question_mark", "help", "help"),
        Binding("q", "leave", "quit"),
    ]

    def __init__(
        self,
        client: queens.Client,
        room: str,
        qcfg: dict | None = None,
        paths: list | None = None,
        *,
        interval: float = DEFAULT_POLL_INTERVAL,
        bell: bool = False,
        copier=None,
    ) -> None:
        super().__init__()
        self.client = client
        self.qcfg = qcfg or {}
        self.paths = paths if paths is not None else queens.state_paths(self.qcfg)
        self.interval = interval
        self.copier = copier or copy_to_clipboard
        self.state = QueensBoardState(room, client.url, bell=bell)
        self.polling = False
        self.searching = False
        self._anim_ticks = 0

    def compose(self):
        with Vertical(id="top"):
            yield Panel(id="header")
            yield Panel(id="banner")
            yield Rule(id="roster-rule")
            yield Panel(id="roster-label")
            yield Pane(id="roster", rows_fit=True)
            yield Panel(id="detail")
        with Vertical(id="posts-sec"):
            yield Panel(id="comms-bus", rows_fit=True)
            yield Panel(id="posts-label")
            yield Pane(id="posts", rows_fit=True)
        with Vertical(id="msg-sec"):
            yield Rule()
            yield Panel(id="message-label")
            yield Pane(id="message")
        with Vertical(id="bottom"):
            with Horizontal(id="compose"):
                yield Panel(id="compose-to")
                yield Input(id="compose-input", placeholder=COMPOSE_HINT, select_on_focus=False)
            with Horizontal(id="search"):
                yield Static(Text("/ ", style=f"bold {GOLD}"), id="search-label")
                yield Input(id="search-input", placeholder=SEARCH_HINT, select_on_focus=False)
            with Vertical(id="foot"):
                yield Rule()
                yield Panel(id="status")
                yield Static(Text(BOARD_HINTS, style=DIM), id="hints")

    def on_mount(self) -> None:
        self.query_one("#banner").display = False
        self.query_one("#compose").display = False
        self.query_one("#search").display = False
        self.query_one(f"#{self.state.focus}").focus()
        self.render_all()
        if self.interval and self.interval > 0:
            self.set_interval(self.interval, self.poll)
            self.set_interval(FAST_ANIM_INTERVAL, self.tick_animation)
        self.poll()

    def on_resize(self, event: events.Resize) -> None:
        self.render_all()

    def check_action(self, action: str, parameters: tuple) -> bool:
        if (self.state.composing or self.searching) and action in BLOCKED_WHILE_INPUT:
            return False
        return True

    def say(self, message: str, style: str = GREEN) -> None:
        self.state.notice = Text(message, style=style)
        self.state.notice_until = time.time() + NOTICE_SECONDS
        self.render_status()

    def poll(self) -> None:
        if self.polling:
            return
        self.polling = True
        room = self.state.room
        after = self.state.last_id
        self.run_worker(lambda: self._poll_thread(room, after), thread=True, exclusive=True, group="queens-poll")

    def _poll_thread(self, room: str, after: int) -> None:
        try:
            snap = fetch_room_snapshot(self.client, room, after=after)
        except Exception as exc:
            self.app.call_from_thread(self._apply_error, str(exc))
            return
        self.app.call_from_thread(self._apply_snapshot, snap)

    def _apply_error(self, msg: str) -> None:
        self.polling = False
        self.state.error = _field(msg)
        self.render_status()

    def _apply_snapshot(self, snap: RoomSnapshot) -> None:
        self.polling = False
        if snap.room != self.state.room:
            return
        now = time.time()
        added = self.state.apply(snap, now=now)
        if added and self.state.bell and any(p.kind in QUEENS_ALERT_KINDS for p in added):
            self.app.bell()
        self.render_all()

    def tick_animation(self) -> None:
        if not self.is_current:
            return
        now = time.time()
        self._anim_ticks += 1
        had_pulse = bool(self.state.recent_posts or self.state.recent_speakers or self.state.last_beam)
        has_pulse = self.state.has_active_pulse(now)
        if had_pulse or has_pulse:
            self.render_dynamic(now)
            return
        if self._anim_ticks % 4 == 0:
            self.state.frame = (self.state.frame + 1) % 40
            self.render_dynamic(now)

    def render_dynamic(self, now: float) -> None:
        try:
            width = max(self.size.width - 2, 20)
            self.query_one("#header", Panel).update(header_text(self.state, width, now))
            if self.query_one("#top").display:
                self.query_one("#roster", Pane).update(roster_view(self.state, width, now))
            if self.query_one("#posts-sec").display:
                self.query_one("#comms-bus", Panel).update(comms_bus_view(self.state, width, now))
                posts_h = max(self.query_one("#posts").size.height, MIN_POST_ROWS)
                self.query_one("#posts", Pane).update(posts_view(self.state, width, posts_h, now))
        except NoMatches:
            pass

    def render_status(self) -> None:
        try:
            self.query_one("#status", Panel).update(footer_status(self.state, time.time()))
        except NoMatches:
            pass

    def _layout_heights(self) -> tuple[int, int]:
        total_h = max(self.size.height, 20)
        foot_h = 3 + (1 if self.state.composing else 0) + (1 if self.searching else 0)
        banner_h = 1 if overlap_banner(self.state, max(self.size.width, 20)) else 0
        if self.state.zoom:
            return 0, max(total_h - foot_h - 4, MIN_MESSAGE_ROWS)
        n_q = len(self.state.queens)
        cols = roster_columns(n_q)
        n_rows = max((n_q + cols - 1) // cols, 1) if n_q else 0
        self.state.roster_rows = min(n_rows, 2) if n_rows else 1
        roster_h = (self.state.roster_rows * (CARD_LINES + 1) - 1) if n_rows else 1
        detail_h = 8 if (self.state.focus == "roster" and n_q) else 0
        top_h = 1 + banner_h + 1 + 1 + roster_h + detail_h
        rem = max(total_h - top_h - foot_h - 3, MIN_POST_ROWS + MIN_MESSAGE_ROWS)
        if self.state.show_message:
            posts_h = max(rem // 2, COMPACT_POST_ROWS)
            msg_h = max(rem - posts_h - 2, MIN_MESSAGE_ROWS)
        else:
            posts_h = max(rem, MIN_POST_ROWS)
            msg_h = 0
        return posts_h, msg_h

    def render_all(self) -> None:
        try:
            now = time.time()
            width = max(self.size.width - 2, 20)
            posts_h, msg_h = self._layout_heights()

            with self.app.batch_update():
                self.query_one("#header", Panel).update(header_text(self.state, width, now))

                banner = overlap_banner(self.state, width)
                banner_w = self.query_one("#banner", Panel)
                banner_w.display = banner is not None and not self.state.zoom
                if banner is not None:
                    banner_w.update(banner)

                top_w = self.query_one("#top")
                posts_sec = self.query_one("#posts-sec")
                msg_sec = self.query_one("#msg-sec")

                top_w.display = not self.state.zoom
                posts_sec.display = not self.state.zoom
                msg_sec.display = self.state.message_visible

                for pid in PANES:
                    w = self.query_one(f"#{pid}")
                    w.set_class(self.state.focus == pid, "active-pane")

                if top_w.display:
                    self.query_one("#roster-label", Panel).update(roster_label(self.state))
                    self.query_one("#roster", Pane).update(roster_view(self.state, width, now))
                    detail_w = self.query_one("#detail", Panel)
                    show_detail = self.state.focus == "roster" and bool(self.state.queens)
                    detail_w.display = show_detail
                    if show_detail:
                        detail_w.update(detail_view(self.state, width, now))

                if posts_sec.display:
                    self.query_one("#comms-bus", Panel).update(comms_bus_view(self.state, width, now))
                    self.query_one("#posts-label", Panel).update(posts_label(self.state))
                    actual_posts_h = max(self.query_one("#posts").size.height or posts_h, COMPACT_POST_ROWS)
                    self.query_one("#posts", Pane).update(posts_view(self.state, width, actual_posts_h, now))

                if msg_sec.display:
                    actual_msg_h = max(self.query_one("#message").size.height or msg_h, MIN_MESSAGE_ROWS)
                    mlabel, mbody = message_view(self.state, width, actual_msg_h, now)
                    self.query_one("#message-label", Panel).update(mlabel)
                    self.query_one("#message", Pane).update(mbody)

                self.query_one("#status", Panel).update(footer_status(self.state, now))
        except NoMatches:
            return

    # --- Mouse support for Pane ---
    def click_pane(self, pane_id: str | None, offset) -> None:
        if pane_id not in PANES or offset is None:
            return
        self.state.focus = pane_id
        if pane_id == "roster":
            width = max(self.query_one("#roster").size.width, 20)
            name = roster_card_at(self.state, width, offset.x, offset.y)
            if name and name in self.state.active():
                self.state.member_sel = self.state.active().index(name)
        elif pane_id == "posts":
            for y, idx in self.state.post_rows:
                if y == offset.y:
                    self.state.sel = idx
                    self.state.msg_top = 0
                    self.state.follow = idx == len(self.state.visible()) - 1
                    break
        self.render_all()

    def wheel_pane(self, pane_id: str | None, delta: int) -> None:
        if pane_id == "posts":
            self.state.move_posts(delta * 2)
        elif pane_id == "message":
            self.state.scroll_message(delta * 3)
        elif pane_id == "roster":
            self.state.move_roster(delta)
        self.render_all()

    # --- Actions ---
    def action_next_pane(self) -> None:
        if self.state.composing:
            self.state.toggle_recipient()
            self._update_compose_to()
            return
        if self.searching:
            return
        self.state.cycle_focus()
        self.query_one(f"#{self.state.focus}").focus()
        self.render_all()

    def action_toggle_recipient(self) -> None:
        if self.state.composing:
            self.state.toggle_recipient()
            self._update_compose_to()

    def action_move(self, delta: int) -> None:
        if self.state.focus == "roster":
            self.state.move_roster(delta * roster_columns(len(self.state.active())))
        elif self.state.focus == "posts":
            self.state.move_posts(delta)
        else:
            self.state.scroll_message(delta)
        self.render_all()

    def action_move_horiz(self, delta: int) -> None:
        if self.state.focus == "roster":
            self.state.move_roster(delta)
            self.render_all()

    def action_page(self, delta: int) -> None:
        step = max((self.query_one("#message").size.height if self.state.focus == "message" else PAGE_FALLBACK) - 2, 4)
        if self.state.focus == "message":
            self.state.scroll_message(delta * step)
        elif self.state.focus == "posts":
            self.state.move_posts(delta * step)
        self.render_all()

    def action_select_unit(self, slot: int) -> None:
        if self.state.select_unit(slot):
            self.query_one("#roster").focus()
            self.render_all()

    def action_toggle_message(self) -> None:
        self.state.toggle_message()
        self.render_all()

    def action_expand(self) -> None:
        self.state.toggle_expand()
        self.render_all()

    def action_filter_sender(self) -> None:
        self.state.cycle_sender_filter()
        self.say(f"Filter sender: {_field(self.state.filter_sender) if self.state.filter_sender else 'all'}", BLUE)
        self.render_all()

    def action_filter_kind(self) -> None:
        self.state.cycle_kind_filter()
        self.say(f"Filter kind: {self.state.filter_kind or 'all'}", BLUE)
        self.render_all()

    def action_toggle_follow(self) -> None:
        self.state.toggle_follow()
        self.say("Live follow ON" if self.state.follow else "Live follow OFF", GREEN if self.state.follow else DIM)
        self.render_all()

    def action_zoom(self) -> None:
        self.state.toggle_zoom()
        self.render_all()

    def action_toggle_bell(self) -> None:
        self.state.bell = not self.state.bell
        self.say("Alert bell ON" if self.state.bell else "Alert bell OFF", GOLD if self.state.bell else DIM)
        self.render_all()

    def action_copy(self) -> None:
        mname = self.state.member_name()
        if self.state.focus == "roster" and mname is not None:
            info = self.state.info(mname)
            payload = info["summary"] or info["branch"] or mname
            what = "queen summary"
        elif (post := self.state.selected_post()) is not None:
            payload = post.body
            what = f"message #{post.msg_id}"
        else:
            self.say("Nothing selected to copy", DIM)
            return
        ok, err = self.copier(payload)
        self.say(f"Copied {what}" if ok else f"Copy failed: {_field(err) or 'clipboard error'}", GREEN if ok else ERROR_STYLE)

    def action_refresh(self) -> None:
        self.poll()
        self.say("Refreshing...", BLUE)

    def action_help(self) -> None:
        self.app.push_screen(HelpModal("Queens Board Help", BOARD_HELP))

    def action_picker(self) -> None:
        if isinstance(self.app, QueensApp):
            self.app.open_picker()

    def action_step_room(self, delta: int) -> None:
        if not self.state.rooms_order or not isinstance(self.app, QueensApp):
            return
        order = self.state.rooms_order
        idx = order.index(self.state.room) if self.state.room in order else 0
        nxt = order[(idx + delta) % len(order)]
        if nxt != self.state.room:
            self.app.open_room(nxt)

    def action_back(self) -> None:
        if self.state.composing:
            self._close_compose()
            return
        if self.searching:
            self._close_search(clear=True)
            return
        if self.state.escape():
            if isinstance(self.app, QueensApp):
                self.app.open_picker()
            return
        self.render_all()

    def action_leave(self) -> None:
        self.app.exit()

    # --- Search ---
    def action_search(self) -> None:
        self.searching = True
        self.query_one("#search").display = True
        inp = self.query_one("#search-input", Input)
        inp.value = self.state.search_query
        inp.focus()

    def _close_search(self, *, clear: bool = False) -> None:
        self.searching = False
        self.query_one("#search").display = False
        if clear:
            self.state.search_query = ""
            self.query_one("#search-input", Input).value = ""
        self.query_one(f"#{self.state.focus}").focus()
        self.render_all()

    def action_search_next(self, delta: int) -> None:
        if self.state.search_query and self.state.jump_search(delta):
            self.render_all()

    # --- Compose ---
    def _update_compose_to(self) -> None:
        target = ",".join(_field(t) for t in self.state.compose_to) if self.state.compose_to else "all"
        self.query_one("#compose-to", Panel).update(
            Text("to ", style=DIM).append(target, style=f"bold {GOLD}").append(" › ", style=DIM)
        )

    def action_compose(self) -> None:
        if store.worker_agent_env():
            self.say("Worker seats cannot post to Queens (coordinator-only)", ERROR_STYLE)
            return
        self.state.open_compose()
        self.query_one("#compose").display = True
        self._update_compose_to()
        inp = self.query_one("#compose-input", Input)
        inp.value = ""
        inp.focus()

    def _close_compose(self) -> None:
        self.state.close_compose()
        self.query_one("#compose").display = False
        self.query_one("#compose-input", Input).value = ""
        self.query_one(f"#{self.state.focus}").focus()
        self.render_all()

    def _resolve_sender(self) -> str:
        with queens._lock_stores(self.paths, mode="read"):
            stores = queens._load_stores(self.paths)
            resolved, _ = queens._resolve_queen_across_stores(stores, None, self.qcfg, allow_multi=False)
            if resolved:
                return resolved
        return queens.default_id(self.qcfg)

    def _send_message(self, line: str) -> None:
        if store.worker_agent_env():
            self.say("Worker seats cannot post to Queens (coordinator-only)", ERROR_STYLE)
            return
        try:
            parsed = parse_queens_compose(line, self.state.compose_to)
        except ValueError as exc:
            self.say(_field(str(exc)), ERROR_STYLE)
            return
        if len(parsed["body"].encode("utf-8")) > queens.MAX_SEND_BODY_BYTES:
            self.say(f"Message body exceeds {queens.MAX_SEND_BODY_BYTES} byte limit", ERROR_STYLE)
            return
        room = self.state.room
        self._close_compose()
        self.say(f"Sending to {_field(room)}...", BLUE)
        self.run_worker(lambda: self._post_thread(room, parsed), thread=True, group="queens-send")

    def _post_thread(self, room: str, parsed: dict) -> None:
        try:
            sender = self._resolve_sender()
            payload = {
                "from": sender,
                "to": parsed["to"],
                "cc": [],
                "kind": parsed["kind"],
                "topic": parsed["topic"],
                "body": parsed["body"],
                "refs": parsed["refs"],
            }
            res = self.client.call("POST", f"{queens.room_path(room)}/messages", payload)
            msg_id = queens._int_id(res.get("id")) if isinstance(res, dict) else None
            if (
                not isinstance(res, dict)
                or msg_id is None
                or res.get("room") != room
                or not isinstance(res.get("owner"), str)
                or not res["owner"].strip()
                or not isinstance(res.get("ts"), str)
                or not res["ts"].strip()
            ):
                raise queens.QueensError(1, "invalid hub response: incomplete message record")
        except Exception as exc:
            self.app.call_from_thread(self.say, f"Send failed: {_field(str(exc))}", ERROR_STYLE)
            return
        self.app.call_from_thread(self._on_sent, msg_id)

    def _on_sent(self, msg_id: int) -> None:
        self.say(f"Sent message #{msg_id}", GREEN)
        self.state.follow = True
        self.poll()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search-input" and self.searching:
            self.state.search_query = event.value.strip()
            self.state.jump_search(1)
            self.render_all()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-input":
            self._close_search(clear=False)
        elif event.input.id == "compose-input":
            self._send_message(event.value)


class QueensPickerScreen(Screen):
    """Tabbed Queens Hub picker: Rooms tab + Active Queens tab + live preview pane."""

    DEFAULT_CSS = """
    QueensPickerScreen { background: #0b0e14; color: #c9d1d9; overflow: hidden; }
    QueensPickerScreen Rule { margin: 0; color: #21262d; }
    QueensPickerScreen > #header { height: 1; }
    #tabs { height: 1fr; background: #0b0e14; }
    #tabs ContentSwitcher { height: 1fr; }
    #tabs TabPane { padding: 0; height: 1fr; }
    #tabs Tabs { background: #0b0e14; }
    #tabs Tab { color: #8b949e; background: #0b0e14; padding: 0 2; }
    #tabs Tab.-active { color: #c9d1d9; text-style: bold; }
    #tabs Underline > .underline--bar { color: #58a6ff; background: #21262d; }
    QueensPickerScreen DataTable { height: 1fr; background: #0b0e14; }
    QueensPickerScreen DataTable > .datatable--header { background: #11161d; color: #8b949e; text-style: bold; }
    QueensPickerScreen DataTable > .datatable--cursor { background: #1f334d; }
    QueensPickerScreen DataTable:focus > .datatable--cursor { background: #1f334d; }
    #preview { height: 1fr; padding: 0 1; border-left: outer #58a6ff; }
    #picker-search { height: 1; }
    #picker-search-label { width: auto; padding-left: 1; }
    #picker-search-input { width: 1fr; height: 1; border: none; padding: 0; }
    #bottom { dock: bottom; height: auto; }
    #foot { height: 3; }
    """
    BINDINGS = [
        Binding("1", "tab('rooms')", "rooms", show=False),
        Binding("2", "tab('queens')", "queens", show=False),
        Binding("tab", "toggle_tab", "switch tab", priority=True),
        Binding("j", "move(1)", "down", show=False),
        Binding("k", "move(-1)", "up", show=False),
        Binding("slash", "search", "find"),
        Binding("r", "refresh", "refresh"),
        Binding("question_mark", "help", "help"),
        Binding("escape", "cancel", "cancel", show=False),
        Binding("q", "quit", "quit"),
    ]

    def __init__(self, client: queens.Client, *, interval: float = DEFAULT_POLL_INTERVAL) -> None:
        super().__init__()
        self.client = client
        self.interval = interval
        self.rooms: list[dict] = []
        self.queens: list[dict] = []
        self.seen_last_ids: dict[str, int] = {}
        self.loaded = False
        self.polling = False
        self.searching = False
        self.filter_query = ""
        self.error = ""
        self.message = ""
        self.frame = 0
        self._preview_key: tuple | None = None
        self._preview_posts: list[QueenPost] = []
        self._preview_loading = False
        self.preview_height = PREVIEW_MIN_HEIGHT

    @property
    def active_tab(self) -> str:
        try:
            return self.query_one("#tabs", TabbedContent).active or "rooms"
        except NoMatches:
            return "rooms"

    def active_table(self) -> DataTable:
        return self.query_one("#rooms-table" if self.active_tab == "rooms" else "#queens-table", DataTable)

    def compose(self):
        yield Static(id="header")
        with TabbedContent(id="tabs", initial="rooms"):
            with TabPane("Rooms (0)", id="rooms"):
                yield DataTable(id="rooms-table", cursor_type="row", zebra_stripes=False)
            with TabPane("Queens (0)", id="queens"):
                yield DataTable(id="queens-table", cursor_type="row", zebra_stripes=False)
        with Vertical(id="preview-sec"):
            yield Rule()
            yield Static(id="preview")
        with Vertical(id="bottom"):
            with Horizontal(id="picker-search"):
                yield Static(Text("/ ", style=f"bold {GOLD}"), id="picker-search-label")
                yield Input(id="picker-search-input", placeholder=PICKER_SEARCH_HINT, select_on_focus=False)
            with Vertical(id="foot"):
                yield Rule()
                yield Static(id="status")
                yield Static(Text(PICKER_HINTS, style=DIM), id="hints")

    def on_mount(self) -> None:
        rt = self.query_one("#rooms-table", DataTable)
        rt.add_columns("Room", "Queens", "Messages", "Last #", "Status")
        qt = self.query_one("#queens-table", DataTable)
        qt.add_columns("Queen", "Owner", "Status", "Env", "Branch", "Summary")
        self.query_one("#picker-search").display = False
        self._update_preview_size()
        rt.focus()
        self.render_all()
        if self.interval and self.interval > 0:
            self.set_interval(self.interval, self.poll)
            self.set_interval(0.5, self._tick)
        self.poll()

    def on_resize(self, event: events.Resize) -> None:
        self._update_preview_size()
        self.render_preview()

    def _update_preview_size(self) -> None:
        sec = self.query_one("#preview-sec")
        if self.size.height < PREVIEW_MIN_TERMINAL:
            sec.display = False
            return
        sec.display = True
        self.preview_height = max(min(self.size.height // 3, 14), PREVIEW_MIN_HEIGHT)
        sec.styles.height = self.preview_height

    def check_action(self, action: str, parameters: tuple) -> bool:
        return not (self.searching and action in BLOCKED_WHILE_PICKER_SEARCH)

    def _tick(self) -> None:
        if not self.is_current:
            return
        self.frame = (self.frame + 1) % 40
        self.render_header()

    def poll(self) -> None:
        if self.polling:
            return
        self.polling = True
        self.run_worker(self._poll_thread, thread=True, exclusive=True, group="queens-hub-poll")

    def _poll_thread(self) -> None:
        try:
            snap = fetch_hub_snapshot(self.client)
        except Exception as exc:
            self.app.call_from_thread(self._apply_error, str(exc))
            return
        self.app.call_from_thread(self._apply_hub, snap)

    def _apply_error(self, msg: str) -> None:
        self.polling = False
        self.error = _field(msg)
        self.render_status()

    def _apply_hub(self, snap: HubSnapshot) -> None:
        self.polling = False
        self.loaded = True
        self.error = ""
        if not self.seen_last_ids:
            for r in snap.rooms:
                rn = _raw_id(r.get("room"))
                if rn:
                    self.seen_last_ids[rn] = _safe_int(r.get("last_id"))
        self.rooms = snap.rooms
        self.queens = snap.queens
        self.render_all()
        self.request_preview(force=True)

    def filtered_rooms(self) -> list[dict]:
        if not self.filter_query:
            return self.rooms
        q = self.filter_query.lower()
        return [r for r in self.rooms if q in _field(r.get("room")).lower()]

    def filtered_queens(self) -> list[dict]:
        if not self.filter_query:
            return self.queens
        q = self.filter_query.lower()
        return [
            qn for qn in self.queens
            if q in " ".join(
                _field(qn.get(k)) for k in ("queen_id", "owner", "status", "env", "branch", "summary")
            ).lower()
        ]

    def selected_room_record(self) -> dict | None:
        rows = self.filtered_rooms()
        rt = self.query_one("#rooms-table", DataTable)
        if not rows or not (0 <= rt.cursor_row < len(rows)):
            return None
        return rows[rt.cursor_row]

    def selected_room(self) -> str | None:
        rec = self.selected_room_record()
        return _raw_id(rec.get("room")) if rec else None

    def selected_queen(self) -> dict | None:
        rows = self.filtered_queens()
        qt = self.query_one("#queens-table", DataTable)
        if not rows or not (0 <= qt.cursor_row < len(rows)):
            return None
        return rows[qt.cursor_row]

    def render_all(self) -> None:
        try:
            with self.app.batch_update():
                self._fill_rooms()
                self._fill_queens()
                tabs = self.query_one("#tabs", TabbedContent)
                tabs.get_tab("rooms").label = f"Rooms ({len(self.filtered_rooms())})"
                tabs.get_tab("queens").label = f"Queens ({len(self.filtered_queens())})"
                self.render_header()
                self.render_status()
                self.render_preview()
        except NoMatches:
            return

    def _fill_rooms(self) -> None:
        rt = self.query_one("#rooms-table", DataTable)
        keep = self.selected_room()
        rt.clear()
        rows = self.filtered_rooms()
        keep_idx = 0
        for idx, r in enumerate(rows):
            raw_name = _raw_id(r.get("room"))
            disp_name = _field(raw_name)
            if raw_name == keep:
                keep_idx = idx
            q_cnt = _safe_int(r.get("queens"))
            m_cnt = _safe_int(r.get("messages"))
            last_id = _safe_int(r.get("last_id"))
            unread = max(last_id - self.seen_last_ids.get(raw_name, last_id), 0)
            status = Text()
            if q_cnt:
                status.append("● live", style=f"bold {GREEN}")
            else:
                status.append("○ idle", style=DIM)
            if unread:
                if getattr(self.client, "sparse_ids", False):
                    status.append("  ● new", style=f"bold {GOLD}")
                else:
                    status.append(f"  +{unread} new", style=f"bold {GOLD}")
            rt.add_row(
                Text(disp_name, style="bold #c9d1d9" if q_cnt else "#c9d1d9"),
                Text(str(q_cnt), style=f"bold {GREEN}" if q_cnt else DIM),
                Text(str(m_cnt), style="#c9d1d9" if m_cnt else DIM),
                Text(f"#{last_id}" if last_id else "-", style=DIM),
                status,
                key=f"r:{idx}",
            )
        if rows:
            rt.move_cursor(row=keep_idx)

    def _fill_queens(self) -> None:
        qt = self.query_one("#queens-table", DataTable)
        keep = _raw_id((self.selected_queen() or {}).get("queen_id"))
        qt.clear()
        rows = self.filtered_queens()
        keep_idx = 0
        now = time.time()
        for idx, qn in enumerate(rows):
            raw_qid = _raw_id(qn.get("queen_id"))
            disp_qid = _field(raw_qid)
            if raw_qid == keep:
                keep_idx = idx
            col = PALETTE[member_hash(raw_qid) % len(PALETTE)]
            qt.add_row(
                Text(disp_qid, style=Style(color=col, bold=True)),
                Text(_field(qn.get("owner")) or "-", style=DIM),
                queen_status_text(qn, now),
                Text(_field(qn.get("env")) or "-", style=BLUE if qn.get("env") else DIM),
                Text(ellipsize(_field(qn.get("branch")) or "-", 24), style=DIM),
                Text(ellipsize(_field(qn.get("summary")) or "-", 46), style=DOING_STYLE),
                key=f"q:{idx}",
            )
        if rows:
            qt.move_cursor(row=keep_idx)
    def render_header(self) -> None:
        try:
            self.query_one("#header", Static).update(
                picker_header(self.client.url, len(self.rooms), len(self.queens), self.loaded, self.filter_query, self.frame)
            )
        except NoMatches:
            pass

    def render_status(self) -> None:
        try:
            if self.error:
                line = Text(self.error, style=ERROR_STYLE)
            elif not self.loaded:
                line = Text(f"Connecting to {hub_host(self.client.url)}...", style=BLUE)
            elif self.message:
                line = Text(self.message, style=GOLD)
            else:
                line = Text(f"{TRUST_REMINDER} · enter opens room", style=DIM)
            self.query_one("#status", Static).update(line)
        except NoMatches:
            pass

    def render_preview(self) -> None:
        try:
            sec = self.query_one("#preview-sec")
            if not sec.display:
                return
            widget = self.query_one("#preview", Static)
            width = max(self.size.width - 4, 20)
            height = max(self.preview_height - 1, 2)
            now = time.time()
            if self.active_tab == "rooms":
                room = self.selected_room()
                if not room:
                    widget.update(Text("No rooms on hub yet.", style=DIM))
                    return
                rq = [q for q in self.queens if queen_in_room(q, room)]
                widget.update(
                    render_room_preview(
                        room, rq, self._preview_posts, width, height, now, loading=self._preview_loading
                    )
                )
            else:
                qn = self.selected_queen()
                if not qn:
                    widget.update(Text("No active queens on hub right now.", style=DIM))
                    return
                widget.update(render_queen_preview(qn, self.queens, width, height, now))
        except NoMatches:
            pass

    def request_preview(self, *, force: bool = False) -> None:
        if self.active_tab != "rooms":
            self.render_preview()
            return
        rec = self.selected_room_record()
        room = _raw_id(rec.get("room")) if rec else ""
        if not room:
            self._preview_key = None
            self._preview_posts = []
            self._preview_loading = False
            self.render_preview()
            return
        last_id = _safe_int(rec.get("last_id")) if rec else 0
        key = ("room", room, self.preview_height, last_id)
        if not force and key == self._preview_key:
            return
        if self._preview_key is None or self._preview_key[1] != room:
            self._preview_posts = []
        self._preview_key = key
        self._preview_loading = True
        self.render_preview()
        self.run_worker(lambda: self._load_preview(key), thread=True, exclusive=True, group="queens-preview")

    def _load_preview(self, key: tuple) -> None:
        _, room, limit, last_id = key
        try:
            data = fetch_room_preview(self.client, room, limit=max(limit, 4), last_id=last_id)
        except Exception:
            self.app.call_from_thread(self._apply_preview_error, key)
            return
        self.app.call_from_thread(self._apply_preview, key, data["posts"])

    def _apply_preview_error(self, key: tuple) -> None:
        if key != self._preview_key:
            return
        self._preview_loading = False
        self.render_preview()

    def _apply_preview(self, key: tuple, posts: list[QueenPost]) -> None:
        if key != self._preview_key:
            return
        self._preview_loading = False
        self._preview_posts = posts
        self.render_preview()

    # --- Events & Actions ---
    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if not self.searching:
            self.active_table().focus()
        self.request_preview(force=True)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.active_table():
            self.request_preview()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if self.active_tab == "rooms":
            rec = self.selected_room_record()
            if not rec:
                return
            room = _raw_id(rec.get("room"))
            if not room:
                return
            self.seen_last_ids[room] = _safe_int(rec.get("last_id"))
            if isinstance(self.app, QueensApp):
                self.app.open_room(room)
        else:
            qn = self.selected_queen()
            if not qn:
                return
            qrooms = queen_rooms(qn)
            if qrooms and isinstance(self.app, QueensApp):
                self.app.open_room(qrooms[0])
            else:
                self.message = f"{_field(qn.get('queen_id'))} has no associated room"
                self.render_status()
    def action_tab(self, name: str) -> None:
        self.query_one("#tabs", TabbedContent).active = name

    def action_toggle_tab(self) -> None:
        self.action_tab("queens" if self.active_tab == "rooms" else "rooms")

    def action_move(self, delta: int) -> None:
        tbl = self.active_table()
        if tbl.row_count:
            tbl.move_cursor(row=clamp(tbl.cursor_row + delta, 0, tbl.row_count - 1))

    def action_refresh(self) -> None:
        self.message = ""
        self.poll()

    def action_help(self) -> None:
        self.app.push_screen(HelpModal("Queens Hub Picker Help", PICKER_HELP))

    def action_search(self) -> None:
        self.searching = True
        self.query_one("#picker-search").display = True
        inp = self.query_one("#picker-search-input", Input)
        inp.value = self.filter_query
        inp.focus()

    def _close_search(self, *, clear: bool = False) -> None:
        self.searching = False
        self.query_one("#picker-search").display = False
        if clear:
            self.filter_query = ""
            self.query_one("#picker-search-input", Input).value = ""
            self.render_all()
            self.request_preview(force=True)
        self.active_table().focus()

    def action_cancel(self) -> None:
        if self.searching:
            self._close_search(clear=True)
        elif self.filter_query:
            self.filter_query = ""
            self.render_all()
            self.request_preview(force=True)

    def action_quit(self) -> None:
        self.app.exit()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "picker-search-input" and self.searching:
            self.filter_query = event.value.strip()
            self.render_all()
            self.request_preview(force=True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "picker-search-input":
            self._close_search(clear=False)


class QueensApp(App):
    """Top-level Textual application for `thebees queens board`."""

    CSS = "Screen { background: #0b0e14; color: #c9d1d9; }"

    def __init__(
        self,
        client: queens.Client,
        room: str | None = None,
        qcfg: dict | None = None,
        paths: list | None = None,
        *,
        interval: float = DEFAULT_POLL_INTERVAL,
        bell: bool = False,
        copier=None,
    ) -> None:
        super().__init__()
        self.client = client
        self.initial_room = room
        self.qcfg = qcfg or {}
        self.paths = paths if paths is not None else queens.state_paths(self.qcfg)
        self.interval = interval
        self.bell_enabled = bell
        self.copier = copier
        self.picker: QueensPickerScreen | None = None
        self.board_screen: QueensBoardScreen | None = None

    def on_mount(self) -> None:
        self.picker = QueensPickerScreen(self.client, interval=self.interval)
        if self.initial_room is not None:
            self.board_screen = QueensBoardScreen(
                self.client,
                self.initial_room,
                self.qcfg,
                self.paths,
                interval=self.interval,
                bell=self.bell_enabled,
                copier=self.copier,
            )
            self.push_screen(self.picker)
            self.push_screen(self.board_screen)
        else:
            self.push_screen(self.picker)

    def open_room(self, room: str) -> None:
        scr = QueensBoardScreen(
            self.client,
            room,
            self.qcfg,
            self.paths,
            interval=self.interval,
            bell=self.bell_enabled,
            copier=self.copier,
        )
        if self.board_screen is not None and self.screen is self.board_screen:
            self.pop_screen()
        self.board_screen = scr
        self.push_screen(scr)

    def open_picker(self) -> None:
        if self.board_screen is not None and self.screen is self.board_screen:
            self.pop_screen()
            self.board_screen = None
        if self.picker is not None:
            self.picker.poll()


def run_queens_board(client: queens.Client, args: argparse.Namespace, qcfg: dict, paths: list) -> int:
    room = getattr(args, "room", None)
    if room is not None:
        queens.room_path(room)
    interval = getattr(args, "interval", DEFAULT_POLL_INTERVAL)
    if not isinstance(interval, (int, float)) or isinstance(interval, bool) or not math.isfinite(interval) or interval <= 0:
        raise queens.QueensError(2, "--interval must be a positive number")
    if not sys.stdout.isatty():
        raise queens.QueensError(2, "thebees queens board requires an interactive TTY")
    client.timeout = min(client.timeout, BOARD_HTTP_TIMEOUT)
    app = QueensApp(
        client,
        room=room,
        qcfg=qcfg,
        paths=paths,
        interval=interval,
        bell=bool(getattr(args, "bell", False)),
    )
    app.run()
    return app.return_code or 0
