"""Discord REST backend for `thebees queens`: structured Embeds + pure-stdlib PNG fingerprints.

Implements the same 7-route `call()` + `events()` interface as `queens.Client` so every
`thebees queens` subcommand and `thebees queens board` work directly over a Discord channel.

URL format:
    discord://<channel_id>[?presence=<presence_channel_id>&ttl=<seconds>&poll=<seconds>&threads=1&pin=0]
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import http.client
import json
import math
import re
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from typing import Callable, Iterator

from thebees import config as thebees_config
from thebees import queens
from thebees.ratings_fetch import NoRedirect

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/STRML/thebees, 1.0)"
SNOWFLAKE_RE = re.compile(r"^[0-9]{15,22}\Z")
QUEEN_RE = re.compile(r"^[A-Za-z0-9._-]+:[A-Za-z0-9._-]{1,64}\Z")
ROOM_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}\Z")
REF_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}\Z")
FORBIDDEN_TEXT_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f"
    r"\u061c\u200b-\u200f\u2028-\u202e\u2060\u2066-\u2069"
    r"\ud800-\udfff\ufeff\U000e0000-\U000e007f]"
)
BAD_ROOM_SEGMENTS = frozenset({"", ".", ".."})
ALLOWED_KINDS = frozenset(queens.KINDS)
ALLOWED_STATUSES = frozenset({"working", "waiting", "blocked", "done"})
ENVELOPE_PREFIX = "thebees:v1|"
MSG_FOOTER_V2_RE = re.compile(r"^([A-Za-z0-9._:/-]+) · (fyi|question|handoff|lock|verdict) · fp:([0-9a-f]{8})\Z")
QUEEN_FOOTER_V2_RE = re.compile(r"^thebees queen · fp:([0-9a-f]{8})\Z")
ROOM_STARTER_FOOTER_RE = re.compile(r"^thebees room · ([A-Za-z0-9._:/-]+) · fp:([0-9a-f]{8})\Z")
QUEEN_AUTHOR_V2_RE = re.compile(r"^[●◐✖✓] ([A-Za-z0-9._-]+:[A-Za-z0-9._-]{1,64}) · (working|waiting|blocked|done)\Z")
REF_LINE_V2_RE = re.compile(r"^`([A-Za-z0-9._-]{1,32})`: (.*)\Z")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
MAX_DISCORD_TITLE = 256
MAX_DISCORD_TABLE_WIDTH = 64
MAX_ROOM_STARTER_PREVIEW = 1500
MAX_ROOM_STARTERS = 4
MAX_PENDING_STARTERS = 16
MAX_PENDING_POLLS = 15
MAX_STARTER_SCAN_PAGES = 20
THREAD_AUTO_ARCHIVE_MINUTES = 1440
DEFAULT_TTL = 300
MIN_TTL = 30
MAX_TTL = 86400
DEFAULT_POLL = 3.0
MIN_POLL = 1.0
MAX_POLL = 60.0
MAX_DISCORD_DESCRIPTION = 4000
MAX_DISCORD_FOOTER = 2048
MAX_DISCORD_EMBED_TOTAL = 6000
MAX_SCAN_PAGES = 20
MAX_RETRY_AFTER = 10.0
PNG_GRID = 8
PNG_SCALE = 8

KIND_COLORS = {
    "handoff": 0x3FB950,
    "verdict": 0xD29922,
    "lock": 0xF85149,
    "question": 0xA371F7,
    "fyi": 0x58A6FF,
}
STATUS_COLORS = {
    "working": 0x3FB950,
    "waiting": 0x58A6FF,
    "blocked": 0xF85149,
    "done": 0x8B949E,
}
STATUS_DOTS = {
    "working": "●",
    "waiting": "◐",
    "blocked": "✖",
    "done": "✓",
}
_ALLOWED_QUERY_KEYS = frozenset({"presence", "ttl", "poll", "pin", "threads"})
_NO_MENTIONS = {"parse": []}


def parse_discord_url(url: str) -> dict:
    """Parse and strictly validate a `discord://<channel_id>[?...]` Queens backend URL."""
    if not isinstance(url, str):
        raise ValueError(f"discord URL must be a string, got {url!r}")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "discord":
        raise ValueError(f"expected discord:// scheme, got {url!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("discord:// URL must not contain userinfo")
    if parsed.port is not None:
        raise ValueError("discord:// URL must not contain a port")
    if parsed.path not in ("", "/") or parsed.fragment:
        raise ValueError(f"discord:// URL must not include a path or fragment: {url!r}")
    channel_id = parsed.netloc
    if not SNOWFLAKE_RE.fullmatch(channel_id):
        raise ValueError(f"discord:// channel id must be a 15-22 digit snowflake, got {channel_id!r}")

    presence_id = channel_id
    ttl = DEFAULT_TTL
    poll = DEFAULT_POLL
    pin = False
    threads = True
    seen_keys: set[str] = set()
    if parsed.query:
        for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            if key not in _ALLOWED_QUERY_KEYS:
                raise ValueError(f"unknown discord:// query parameter {key!r}")
            if key in seen_keys:
                raise ValueError(f"duplicate discord:// query parameter {key!r}")
            seen_keys.add(key)
            if key == "presence":
                if not SNOWFLAKE_RE.fullmatch(value):
                    raise ValueError(f"discord:// presence channel id must be a 15-22 digit snowflake, got {value!r}")
                presence_id = value
            elif key == "ttl":
                try:
                    ttl = int(value)
                except ValueError as exc:
                    raise ValueError(f"discord:// ttl must be an integer, got {value!r}") from exc
                if not (MIN_TTL <= ttl <= MAX_TTL):
                    raise ValueError(f"discord:// ttl must be between {MIN_TTL} and {MAX_TTL}, got {ttl}")
            elif key == "poll":
                try:
                    poll = float(value)
                except ValueError as exc:
                    raise ValueError(f"discord:// poll must be a number, got {value!r}") from exc
                if not math.isfinite(poll) or not (MIN_POLL <= poll <= MAX_POLL):
                    raise ValueError(f"discord:// poll must be between {MIN_POLL} and {MAX_POLL}, got {poll}")
            elif key == "pin":
                if value not in ("0", "1", "true", "false"):
                    raise ValueError(f"discord:// pin must be 0 or 1, got {value!r}")
                pin = value in ("1", "true")
            elif key == "threads":
                if value not in ("0", "1", "true", "false"):
                    raise ValueError(f"discord:// threads must be 0 or 1, got {value!r}")
                threads = value in ("1", "true")

    params = []
    if presence_id != channel_id:
        params.append(("presence", presence_id))
    if ttl != DEFAULT_TTL:
        params.append(("ttl", str(ttl)))
    if poll != DEFAULT_POLL:
        params.append(("poll", f"{poll:g}"))
    if pin:
        params.append(("pin", "1"))
    if not threads:
        params.append(("threads", "0"))
    canonical = f"discord://{channel_id}"
    if params:
        canonical += "?" + urllib.parse.urlencode(params)
    return {
        "url": canonical,
        "channel_id": channel_id,
        "presence_channel_id": presence_id,
        "ttl": ttl,
        "poll": poll,
        "pin": pin,
        "threads": threads,
    }


def _valid_text(text: object, *, allow_newlines: bool = False) -> bool:
    if not isinstance(text, str):
        return False
    if FORBIDDEN_TEXT_RE.search(text):
        return False
    if not allow_newlines and ("\n" in text or "\r" in text or "\t" in text):
        return False
    return True


def _valid_queen_id(queen_id: object) -> bool:
    return isinstance(queen_id, str) and bool(QUEEN_RE.fullmatch(queen_id))


def _valid_room(room: object) -> bool:
    if not isinstance(room, str) or not ROOM_RE.fullmatch(room):
        return False
    return not any(seg in BAD_ROOM_SEGMENTS for seg in room.split("/"))


def _valid_repo(repo: object) -> bool:
    return isinstance(repo, str) and bool(repo) and _valid_room(f"repo:{repo}")


def _valid_refs(refs: object) -> bool:
    if not isinstance(refs, dict):
        return False
    for k, v in refs.items():
        if not isinstance(k, str) or not REF_KEY_RE.fullmatch(k):
            return False
        if not _valid_text(v):
            return False
    return True


def canonical_fingerprint(kind_tag: str, payload: dict) -> str:
    """Return a deterministic 16-hex SHA-256 content hash for a Queens message or presence record."""
    blob = f"thebees:v1:{kind_tag}:".encode("utf-8") + json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _sender_rgb(sender_id: str) -> tuple[int, int, int]:
    """Derive a vivid, deterministic RGB foreground color from `sender_id`."""
    digest = hashlib.sha256(f"sender:{sender_id}".encode("utf-8")).digest()
    hue = (digest[0] / 255.0) * 6.0
    sat = 0.68
    val = 0.92
    sector = int(hue) % 6
    frac = hue - math.floor(hue)
    p = val * (1.0 - sat)
    q = val * (1.0 - sat * frac)
    t = val * (1.0 - sat * (1.0 - frac))
    rgb = (
        (val, t, p),
        (q, val, p),
        (p, val, t),
        (p, q, val),
        (t, p, val),
        (val, p, q),
    )[sector]
    return int(round(rgb[0] * 255)), int(round(rgb[1] * 255)), int(round(rgb[2] * 255))


def render_fingerprint_png(sender_id: str, fp_hex: str, *, is_presence: bool = False) -> bytes:
    """Render a deterministic 64x64 pixel-identicon PNG (pure stdlib) with an embedded `tEXt` fingerprint."""
    fg = _sender_rgb(sender_id)
    bg = (22, 27, 34)
    accent = (242, 204, 96) if is_presence else (201, 209, 217)
    bits_digest = hashlib.sha256(f"glyph:{fp_hex}".encode("ascii")).digest()

    grid = [[bg for _ in range(PNG_GRID)] for _ in range(PNG_GRID)]
    bit_idx = 0
    for y in range(1, PNG_GRID - 1):
        for x in range(1, PNG_GRID // 2):
            on = bool((bits_digest[bit_idx // 8] >> (bit_idx % 8)) & 1)
            bit_idx += 1
            if on:
                grid[y][x] = fg
                grid[y][PNG_GRID - 1 - x] = fg
    grid[0][0] = accent
    grid[0][PNG_GRID - 1] = accent
    if is_presence:
        grid[PNG_GRID - 1][0] = accent
        grid[PNG_GRID - 1][PNG_GRID - 1] = accent

    width = PNG_GRID * PNG_SCALE
    height = PNG_GRID * PNG_SCALE
    rows = bytearray()
    for gy in range(PNG_GRID):
        row = bytearray([0])
        for gx in range(PNG_GRID):
            r, g, b = grid[gy][gx]
            row.extend(bytes((r, g, b)) * PNG_SCALE)
        for _ in range(PNG_SCALE):
            rows.extend(row)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    text_data = b"thebees-fp\x00" + fp_hex.encode("ascii", errors="ignore")
    idat = zlib.compress(bytes(rows), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"tEXt", text_data)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _encode_multipart(payload_json: dict, filename: str, file_bytes: bytes, content_type: str = "image/png") -> tuple[bytes, str]:
    boundary = f"thebees-{uuid.uuid4().hex}"
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(b'Content-Disposition: form-data; name="payload_json"\r\n')
    body.extend(b"Content-Type: application/json\r\n\r\n")
    body.extend(json.dumps(payload_json, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    body.extend(b"\r\n")
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(f'Content-Disposition: form-data; name="files[0]"; filename="{filename}"\r\n'.encode("ascii"))
    body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
    body.extend(file_bytes)
    body.extend(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_epoch(ts: object) -> float | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _clamp(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)] + "…"


def _wrap_pill(text: str) -> str:
    """Wrap `text` in a CommonMark code span so Markdown links/formatting cannot escape and round-trip is lossless."""
    if not text:
        return ""
    runs = re.findall(r"`+", text)
    fence = "`" * (max((len(r) for r in runs), default=0) + 1)
    if len(fence) > 1 or text.startswith(("`", " ")) or text.endswith(("`", " ")):
        return f"{fence} {text} {fence}"
    return f"{fence}{text}{fence}"


def _unwrap_pill(text: str) -> str:
    s = text.strip()
    m = re.match(r"^(`+)(.*)\1\Z", s)
    if not m:
        return s
    fence, inner = m.group(1), m.group(2)
    if len(fence) > 1 and len(inner) >= 2 and inner[0] == " " and inner[-1] == " ":
        return inner[1:-1]
    if len(fence) == 1 and len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip():
        return inner[1:-1]
    return inner


def _split_pipe_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _render_table_for_discord(headers: list[str], rows: list[list[str]]) -> str:
    ncols = len(headers)
    norm_rows = [r[:ncols] + [""] * max(0, ncols - len(r)) for r in rows]
    widths = [max(len(headers[c]), *(len(r[c]) for r in norm_rows)) for c in range(ncols)]
    total_w = sum(widths) + 2 * (ncols - 1)
    if total_w <= MAX_DISCORD_TABLE_WIDTH:
        hdr_line = "  ".join(headers[c].ljust(widths[c]) for c in range(ncols)).rstrip()
        sep_line = "  ".join("-" * widths[c] for c in range(ncols)).rstrip()
        data_lines = [
            "  ".join(r[c].ljust(widths[c]) for c in range(ncols)).rstrip()
            for r in norm_rows
        ]
        return "\n".join(["```", hdr_line, sep_line, *data_lines, "```"])

    # Wide multi-column tables wrap horribly in Discord; render each row as a crisp scannable block.
    verdict_idx = ncols - 1 if ncols >= 3 and headers[-1].strip().lower() in ("verdict", "status", "result", "outcome") else None
    out: list[str] = []
    for r in norm_rows:
        lead = f"**{r[0]}**" if r[0] else "**-**"
        if verdict_idx is not None and r[verdict_idx]:
            lead += f" — `{r[verdict_idx]}`"
        details = []
        for idx in range(1, ncols):
            if idx == verdict_idx or not r[idx] or r[idx] in ("-", "—"):
                continue
            details.append(f"{headers[idx]}: `{r[idx]}`")
        out.append(lead)
        if details:
            out.append("  " + " · ".join(details))
    return "\n".join(out)


def _format_discord_tables(body: str) -> str:
    """Convert GFM pipe tables (which Discord does not render) into readable Discord formatting."""
    if "|" not in body:
        return body
    lines = body.split("\n")
    out: list[str] = []
    in_fence = False
    changed = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            i += 1
            continue
        if not in_fence and i + 2 < len(lines) and "|" in line and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_pipe_row(line)
            sep_cols = _split_pipe_row(lines[i + 1])
            if len(headers) >= 2 and len(sep_cols) == len(headers):
                j = i + 2
                rows: list[list[str]] = []
                while j < len(lines) and "|" in lines[j] and lines[j].strip() and not lines[j].lstrip().startswith("```"):
                    rows.append(_split_pipe_row(lines[j]))
                    j += 1
                if rows:
                    out.append(_render_table_for_discord(headers, rows))
                    changed = True
                    i = j
                    continue
        out.append(line)
        i += 1
    if not changed:
        return body
    rendered = "\n".join(out)
    return rendered if len(rendered) <= MAX_DISCORD_DESCRIPTION else body


def _embed_char_count(embed: dict) -> int:
    total = len(embed.get("title") or "") + len(embed.get("description") or "")
    author = embed.get("author")
    if isinstance(author, dict):
        total += len(author.get("name") or "")
    footer = embed.get("footer")
    if isinstance(footer, dict):
        total += len(footer.get("text") or "")
    for fld in embed.get("fields") or ():
        if isinstance(fld, dict):
            total += len(fld.get("name") or "") + len(fld.get("value") or "")
    return total


def _verified_bot_author(discord_msg: dict) -> tuple[str, str] | None:
    """Return `(author_id, canonical_owner)` only for non-webhook Discord bot messages."""
    if discord_msg.get("webhook_id"):
        return None
    author = discord_msg.get("author")
    if not isinstance(author, dict) or author.get("bot") is not True:
        return None
    author_id = author.get("id")
    username = author.get("username")
    if not isinstance(author_id, str) or not SNOWFLAKE_RE.fullmatch(author_id):
        return None
    if not isinstance(username, str) or not username.strip() or not _valid_text(username):
        return None
    return author_id, f"{username.strip()}#{author_id}"


def _parse_envelope(discord_msg: dict, expected_tag: str) -> tuple[str, dict, dict] | None:
    """Extract `(fp8, meta_dict, embed_dict)` from a rich Discord embed carrying a `thebees:v1` footer."""
    embeds = discord_msg.get("embeds")
    if not isinstance(embeds, list):
        return None
    for embed in embeds:
        if not isinstance(embed, dict):
            continue
        etype = embed.get("type")
        if etype is not None and etype != "rich":
            continue
        footer = embed.get("footer")
        if not isinstance(footer, dict):
            continue
        text = footer.get("text")
        if not isinstance(text, str) or not text.startswith(ENVELOPE_PREFIX):
            continue
        parts = text.split("|", 3)
        if len(parts) != 4 or parts[1] != expected_tag:
            continue
        fp8 = parts[2]
        try:
            meta = json.loads(parts[3])
        except ValueError:
            continue
        if isinstance(meta, dict):
            return fp8, meta, embed
    return None


def _queen_record(
    *,
    queen_id: str,
    owner: str,
    repos: list[str],
    env: str,
    branch: str,
    status: str,
    summary: str,
    touching: list[str],
    harness: str,
    model: str,
    updated_at: str,
    ttl: int,
) -> dict:
    return {
        "queen_id": queen_id,
        "owner": owner,
        "repos": repos,
        "rooms": [f"repo:{r}" for r in repos],
        "env": env,
        "branch": branch,
        "status": status,
        "summary": summary,
        "touching": touching,
        "harness": harness,
        "model": model,
        "updated_at": updated_at,
        "last_seen": updated_at,
        "ttl_seconds": ttl,
    }


def _message_record(
    *,
    msg_id: int,
    room: str,
    frm: str,
    owner: str,
    to: list[str],
    cc: list[str],
    kind: str,
    topic: str,
    refs: dict[str, str],
    body: str,
    ts: str,
) -> dict:
    return {
        "id": msg_id,
        "room": room,
        "from": frm,
        "owner": owner,
        "to": to,
        "cc": cc,
        "kind": kind,
        "topic": topic,
        "refs": refs,
        "body": body,
        "ts": ts,
    }


def _validate_message_fields(room: str, frm: str, kind: str, to: list[str], cc: list[str], topic: str, refs: dict[str, str], body: str) -> str | None:
    if not _valid_room(room):
        return f"invalid room {room!r}"
    if not _valid_queen_id(frm):
        return f"invalid sender queen id {frm!r}"
    if kind not in ALLOWED_KINDS:
        return f"invalid message kind {kind!r}"
    if not all(_valid_queen_id(x) for x in to):
        return "invalid recipient in to"
    if not all(_valid_queen_id(x) for x in cc):
        return "invalid recipient in cc"
    if not _valid_text(topic):
        return "invalid control characters in topic"
    if len(topic) > MAX_DISCORD_TITLE:
        return f"topic exceeds {MAX_DISCORD_TITLE} character Discord title limit"
    if not _valid_refs(refs):
        return "invalid message refs"
    if not body or not _valid_text(body, allow_newlines=True):
        return "empty or forbidden characters in message body"
    if len(body) > MAX_DISCORD_DESCRIPTION:
        return f"discord message body exceeds {MAX_DISCORD_DESCRIPTION} character embed limit"
    return None


def _validate_queen_fields(queen_id: str, repos: list[str], env: str, branch: str, status: str, summary: str, touching: list[str], harness: str, model: str) -> str | None:
    if not _valid_queen_id(queen_id):
        return f"invalid queen id {queen_id!r}"
    if not all(_valid_repo(r) for r in repos):
        return "invalid repo name in repos"
    if status not in ALLOWED_STATUSES:
        return f"invalid status {status!r}"
    for name, val in (("env", env), ("branch", branch), ("summary", summary), ("harness", harness), ("model", model)):
        if not _valid_text(val):
            return f"forbidden characters in {name}"
    if not all(_valid_text(t) for t in touching):
        return "forbidden characters in touching"
    return None


def _build_message_embed(
    room: str, frm: str, author_id: str, kind: str, to: list[str], cc: list[str], topic: str, refs: dict[str, str], body: str
) -> tuple[dict, str, bytes]:
    formatted_body = _format_discord_tables(body)
    if err := _validate_message_fields(room, frm, kind, to, cc, topic, refs, formatted_body):
        raise queens.QueensError(2, err)
    fp_payload = {
        "r": room, "f": frm, "a": author_id, "k": kind,
        "to": to, "cc": cc, "tp": topic, "rf": refs, "b": formatted_body,
    }
    fp16 = canonical_fingerprint("msg", fp_payload)
    fp8 = fp16[:8]
    footer_text = f"{room} · {kind} · fp:{fp8}"
    if len(footer_text) > MAX_DISCORD_FOOTER:
        raise queens.QueensError(2, f"discord message metadata exceeds {MAX_DISCORD_FOOTER} character footer limit")

    fields: list[dict] = []
    if to:
        to_val = ", ".join(_wrap_pill(x) for x in to)
        if len(to_val) > 1024:
            raise queens.QueensError(2, "discord message 'to' list exceeds 1024 character field limit")
        fields.append({"name": "To", "value": to_val, "inline": True})
    if cc:
        cc_val = ", ".join(_wrap_pill(x) for x in cc)
        if len(cc_val) > 1024:
            raise queens.QueensError(2, "discord message 'cc' list exceeds 1024 character field limit")
        fields.append({"name": "CC", "value": cc_val, "inline": True})
    if refs:
        refs_val = "\n".join(f"`{k}`: {_wrap_pill(v)}" for k, v in refs.items())
        if len(refs_val) > 1024:
            raise queens.QueensError(2, "discord message refs exceed 1024 character field limit")
        fields.append({"name": "Refs", "value": refs_val, "inline": False})

    embed: dict = {
        "author": {"name": frm, "icon_url": f"attachment://fp-{fp8}.png"},
        "description": formatted_body,
        "color": KIND_COLORS.get(kind, 0x58A6FF),
        "timestamp": _now_iso(),
        "footer": {"text": footer_text},
    }
    if topic:
        embed["title"] = topic
    if fields:
        embed["fields"] = fields
    if _embed_char_count(embed) > MAX_DISCORD_EMBED_TOTAL:
        raise queens.QueensError(2, f"discord embed exceeds {MAX_DISCORD_EMBED_TOTAL} character combined limit")
    png = render_fingerprint_png(frm, fp16, is_presence=False)
    return embed, fp8, png


def _build_presence_embed(queen_id: str, author_id: str, payload: dict) -> tuple[dict, str, bytes, dict]:
    repos = [str(r) for r in (payload.get("repos") or [])]
    env = str(payload.get("env") or "")
    branch = str(payload.get("branch") or "")
    status = str(payload.get("status") or "working")
    summary = str(payload.get("summary") or "")
    touching = [str(t) for t in (payload.get("touching") or [])]
    harness = str(payload.get("harness") or "")
    model = str(payload.get("model") or "")

    if err := _validate_queen_fields(queen_id, repos, env, branch, status, summary, touching, harness, model):
        raise queens.QueensError(2, err)
    if len(summary) > MAX_DISCORD_DESCRIPTION:
        raise queens.QueensError(2, f"discord presence summary exceeds {MAX_DISCORD_DESCRIPTION} character limit")

    fp_payload = {
        "q": queen_id, "a": author_id, "rp": repos, "e": env, "br": branch,
        "s": status, "sm": summary, "t": touching, "h": harness, "m": model,
    }
    fp16 = canonical_fingerprint("queen", fp_payload)
    fp8 = fp16[:8]
    footer_text = f"thebees queen · fp:{fp8}"

    dot = STATUS_DOTS.get(status, "●")
    fields: list[dict] = []
    if repos:
        val = ", ".join(_wrap_pill(r) for r in repos)
        if len(val) > 1024:
            raise queens.QueensError(2, "discord presence repos exceed 1024 character field limit")
        fields.append({"name": "Repos", "value": val, "inline": True})
    if branch:
        val = _wrap_pill(branch)
        if len(val) > 1024:
            raise queens.QueensError(2, "discord presence branch exceeds 1024 character field limit")
        fields.append({"name": "Branch", "value": val, "inline": True})
    if env:
        val = _wrap_pill(env)
        if len(val) > 1024:
            raise queens.QueensError(2, "discord presence env exceeds 1024 character field limit")
        fields.append({"name": "Env", "value": val, "inline": True})
    if harness:
        val = _wrap_pill(harness)
        if len(val) > 1024:
            raise queens.QueensError(2, "discord presence harness exceeds 1024 character field limit")
        fields.append({"name": "Seat", "value": val, "inline": True})
    if model:
        val = _wrap_pill(model)
        if len(val) > 1024:
            raise queens.QueensError(2, "discord presence model exceeds 1024 character field limit")
        fields.append({"name": "Model", "value": val, "inline": True})
    if touching:
        val = "\n".join(_wrap_pill(t) for t in touching)
        if len(val) > 1024:
            raise queens.QueensError(2, "discord presence touching exceeds 1024 character field limit")
        fields.append({"name": "Touching", "value": val, "inline": False})

    embed: dict = {
        "author": {"name": f"{dot} {queen_id} · {status}", "icon_url": f"attachment://fp-{fp8}.png"},
        "color": STATUS_COLORS.get(status, 0x58A6FF),
        "timestamp": _now_iso(),
        "footer": {"text": footer_text},
    }
    if summary:
        embed["description"] = summary
    if fields:
        embed["fields"] = fields
    if _embed_char_count(embed) > MAX_DISCORD_EMBED_TOTAL:
        raise queens.QueensError(2, f"discord presence embed exceeds {MAX_DISCORD_EMBED_TOTAL} character combined limit")
    png = render_fingerprint_png(queen_id, fp16, is_presence=True)
    norm = {
        "repos": repos, "env": env, "branch": branch, "status": status,
        "summary": summary, "touching": touching, "harness": harness, "model": model,
    }
    return embed, fp8, png, norm


def _embed_fields_map(embed: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for fld in embed.get("fields") or ():
        if isinstance(fld, dict) and isinstance(fld.get("name"), str) and isinstance(fld.get("value"), str):
            out[fld["name"]] = fld["value"]
    return out


def _parse_v2_message_embed(discord_msg: dict) -> tuple[str, dict, dict] | None:
    embeds = discord_msg.get("embeds")
    if not isinstance(embeds, list):
        return None
    for embed in embeds:
        if not isinstance(embed, dict):
            continue
        etype = embed.get("type")
        if etype is not None and etype != "rich":
            continue
        footer = embed.get("footer")
        author = embed.get("author")
        if not isinstance(footer, dict) or not isinstance(author, dict):
            continue
        m = MSG_FOOTER_V2_RE.fullmatch(footer.get("text") or "")
        if not m:
            continue
        room, kind, fp8 = m.group(1), m.group(2), m.group(3)
        frm = author.get("name")
        if not isinstance(frm, str):
            continue
        topic = embed.get("title") or ""
        if not isinstance(topic, str):
            continue
        fmap = _embed_fields_map(embed)
        to = [_unwrap_pill(p) for p in fmap["To"].split(",") if p.strip()] if "To" in fmap else []
        cc = [_unwrap_pill(p) for p in fmap["CC"].split(",") if p.strip()] if "CC" in fmap else []
        refs: dict[str, str] = {}
        if "Refs" in fmap:
            bad_ref = False
            for line in fmap["Refs"].splitlines():
                rm = REF_LINE_V2_RE.fullmatch(line)
                if not rm:
                    bad_ref = True
                    break
                refs[rm.group(1)] = _unwrap_pill(rm.group(2))
            if bad_ref:
                continue
        meta = {"r": room, "f": frm, "k": kind, "to": to, "cc": cc, "tp": topic, "rf": refs}
        return fp8, meta, embed
    return None


def _parse_v2_queen_embed(discord_msg: dict) -> tuple[str, dict, dict] | None:
    embeds = discord_msg.get("embeds")
    if not isinstance(embeds, list):
        return None
    for embed in embeds:
        if not isinstance(embed, dict):
            continue
        etype = embed.get("type")
        if etype is not None and etype != "rich":
            continue
        footer = embed.get("footer")
        author = embed.get("author")
        if not isinstance(footer, dict) or not isinstance(author, dict):
            continue
        fm = QUEEN_FOOTER_V2_RE.fullmatch(footer.get("text") or "")
        am = QUEEN_AUTHOR_V2_RE.fullmatch(author.get("name") or "")
        if not fm or not am:
            continue
        fp8 = fm.group(1)
        queen_id, status = am.group(1), am.group(2)
        summary = embed.get("description") or ""
        if not isinstance(summary, str):
            continue
        fmap = _embed_fields_map(embed)
        repos = [_unwrap_pill(p) for p in fmap["Repos"].split(",") if p.strip()] if "Repos" in fmap else []
        branch = _unwrap_pill(fmap["Branch"]) if "Branch" in fmap else ""
        env = _unwrap_pill(fmap["Env"]) if "Env" in fmap else ""
        harness = _unwrap_pill(fmap["Seat"]) if "Seat" in fmap else ""
        model = _unwrap_pill(fmap["Model"]) if "Model" in fmap else ""
        touching = [_unwrap_pill(p) for p in fmap["Touching"].splitlines() if p.strip()] if "Touching" in fmap else []
        meta = {
            "q": queen_id, "rp": repos, "e": env, "br": branch,
            "s": status, "sm": summary, "t": touching, "h": harness, "m": model,
        }
        return fp8, meta, embed
    return None


def _clamp_preview(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    suffix = "\n```…"
    cut = text[: max(1, limit - 1)].rstrip()
    if cut.count("```") % 2 == 1:
        shorter = text[: max(1, limit - len(suffix))].rstrip()
        if shorter.count("```") % 2 == 1:
            return shorter + suffix
        return shorter + "…"
    return cut + "…"


def _build_room_starter_embed(
    room: str, author_id: str, frm: str, kind: str, topic: str, formatted_body: str, to: list[str]
) -> tuple[dict, str, bytes]:
    """Build the top-level Room Starter Card in the parent channel whose attached thread holds all room updates."""
    fp16 = canonical_fingerprint("room", {"r": room, "a": author_id})
    fp8 = fp16[:8]
    fields: list[dict] = [
        {"name": "Latest from", "value": _clamp(_wrap_pill(frm), 1024), "inline": True},
        {"name": "Kind", "value": _wrap_pill(kind), "inline": True},
    ]
    if to:
        fields.append({"name": "To", "value": _clamp(", ".join(_wrap_pill(x) for x in to), 1024), "inline": True})
    embed: dict = {
        "author": {"name": _clamp(f"🧵 {room}", 256), "icon_url": f"attachment://fp-{fp8}.png"},
        "description": _clamp_preview(formatted_body, MAX_ROOM_STARTER_PREVIEW),
        "color": KIND_COLORS.get(kind, 0x58A6FF),
        "fields": fields,
        "timestamp": _now_iso(),
        "footer": {"text": f"thebees room · {room} · fp:{fp8}"},
    }
    if topic:
        embed["title"] = _clamp(topic, MAX_DISCORD_TITLE)
    png = render_fingerprint_png(room, fp16, is_presence=True)
    return embed, fp8, png


def _room_starter_room(discord_msg: dict, author_id: str) -> str | None:
    """Return the verified room name from a Room Starter Card embed, or None."""
    embeds = discord_msg.get("embeds")
    if not isinstance(embeds, list):
        return None
    for embed in embeds:
        if not isinstance(embed, dict):
            continue
        etype = embed.get("type")
        if etype is not None and etype != "rich":
            continue
        footer = embed.get("footer")
        if not isinstance(footer, dict):
            continue
        m = ROOM_STARTER_FOOTER_RE.fullmatch(footer.get("text") or "")
        if not m:
            continue
        room, fp8 = m.group(1), m.group(2)
        if not _valid_room(room):
            continue
        expected_fp = canonical_fingerprint("room", {"r": room, "a": author_id})[:8]
        if fp8 != expected_fp:
            continue
        return room
    return None


def _parse_discord_room_starter(discord_msg: dict, channel_id: str) -> tuple[str, str, str, bool] | None:
    """Parse and fail-closed verify a Discord bot Room Starter Card with an attached thread.

    Returns `(room, starter_msg_id, author_id, is_locked)` or None.
    """
    verified = _verified_bot_author(discord_msg)
    if verified is None:
        return None
    author_id, _ = verified
    msg_id = discord_msg.get("id")
    if not isinstance(msg_id, str) or not SNOWFLAKE_RE.fullmatch(msg_id):
        return None
    tinfo = discord_msg.get("thread")
    if not isinstance(tinfo, dict) or tinfo.get("id") != msg_id:
        return None
    parent_id = tinfo.get("parent_id")
    if parent_id is not None and parent_id != channel_id:
        return None
    tmeta = tinfo.get("thread_metadata")
    is_locked = bool(tmeta.get("locked")) if isinstance(tmeta, dict) else bool(tinfo.get("locked"))
    room = _room_starter_room(discord_msg, author_id)
    if room is None:
        return None
    return room, msg_id, author_id, is_locked


def _parse_discord_message(discord_msg: dict) -> tuple[str, dict] | None:
    """Parse and fail-closed verify a Discord bot message (v2 clean embed or legacy v1 footer)."""
    verified = _verified_bot_author(discord_msg)
    if verified is None:
        return None
    author_id, owner = verified
    raw_id = discord_msg.get("id")
    if not isinstance(raw_id, str) or not SNOWFLAKE_RE.fullmatch(raw_id):
        return None
    parsed = _parse_v2_message_embed(discord_msg) or _parse_envelope(discord_msg, "msg")
    if parsed is None:
        return None
    fp8, meta, embed = parsed
    room = meta.get("r")
    frm = meta.get("f")
    kind = meta.get("k")
    to = meta.get("to")
    cc = meta.get("cc")
    topic = meta.get("tp")
    refs = meta.get("rf")
    body = embed.get("description")
    if not isinstance(to, list) or not isinstance(cc, list) or not isinstance(refs, dict):
        return None
    if not all(isinstance(x, str) for x in to) or not all(isinstance(x, str) for x in cc):
        return None
    if not isinstance(room, str) or not isinstance(frm, str) or not isinstance(kind, str) or not isinstance(topic, str) or not isinstance(body, str):
        return None
    if _validate_message_fields(room, frm, kind, to, cc, topic, refs, body) is not None:
        return None
    expected_fp = canonical_fingerprint("msg", {
        "r": room, "f": frm, "a": author_id, "k": kind,
        "to": to, "cc": cc, "tp": topic, "rf": refs, "b": body,
    })[:8]
    if fp8 != expected_fp:
        return None
    ts = str(discord_msg.get("timestamp") or "")
    if _parse_iso_epoch(ts) is None:
        return None
    return author_id, _message_record(
        msg_id=int(raw_id), room=room, frm=frm, owner=owner,
        to=to, cc=cc, kind=kind, topic=topic, refs=refs, body=body, ts=ts,
    )


def _parse_discord_queen(discord_msg: dict, ttl: int) -> tuple[str, str, dict, float, float] | None:
    """Parse and fail-closed verify a Discord bot presence card.

    Returns `(msg_id, author_id, queen_dict, updated_epoch, created_epoch)` or None.
    """
    verified = _verified_bot_author(discord_msg)
    if verified is None:
        return None
    author_id, owner = verified
    msg_id = discord_msg.get("id")
    if not isinstance(msg_id, str) or not SNOWFLAKE_RE.fullmatch(msg_id):
        return None
    parsed = _parse_v2_queen_embed(discord_msg) or _parse_envelope(discord_msg, "queen")
    if parsed is None:
        return None
    fp8, meta, _ = parsed
    queen_id = meta.get("q")
    repos = meta.get("rp")
    env = meta.get("e")
    branch = meta.get("br")
    status = meta.get("s")
    summary = meta.get("sm")
    touching = meta.get("t")
    harness = meta.get("h")
    model = meta.get("m")
    if not isinstance(repos, list) or not isinstance(touching, list):
        return None
    if not all(isinstance(r, str) for r in repos) or not all(isinstance(t, str) for t in touching):
        return None
    if not all(isinstance(v, str) for v in (queen_id, env, branch, status, summary, harness, model)):
        return None
    if _validate_queen_fields(queen_id, repos, env, branch, status, summary, touching, harness, model) is not None:
        return None
    expected_fp = canonical_fingerprint("queen", {
        "q": queen_id, "a": author_id, "rp": repos, "e": env, "br": branch,
        "s": status, "sm": summary, "t": touching, "h": harness, "m": model,
    })[:8]
    if fp8 != expected_fp:
        return None
    created_at = str(discord_msg.get("timestamp") or "")
    updated_at = str(discord_msg.get("edited_timestamp") or created_at)
    updated_epoch = _parse_iso_epoch(updated_at)
    created_epoch = _parse_iso_epoch(created_at)
    if updated_epoch is None or created_epoch is None:
        return None
    rec = _queen_record(
        queen_id=queen_id, owner=owner, repos=repos, env=env, branch=branch,
        status=status, summary=summary, touching=touching, harness=harness,
        model=model, updated_at=updated_at, ttl=ttl,
    )
    return msg_id, author_id, rec, updated_epoch, created_epoch


class DiscordClient:
    """Stdlib Discord REST adapter implementing the `queens.Client` interface."""

    sparse_ids = True

    def __init__(
        self,
        url: str,
        *,
        token: str = "",
        token_refresher: Callable[[], str] | None = None,
        ca: str = "",
        timeout: float = 30.0,
        sse_timeout: float = 300.0,
        api_base: str | None = None,
    ) -> None:
        try:
            spec = parse_discord_url(url)
        except ValueError as exc:
            raise queens.QueensError(2, str(exc)) from exc
        if not token:
            raise queens.QueensError(2, "discord:// backend requires a bot token via QUEENS_TOKEN or queens.token_command")
        raw_api = api_base or DISCORD_API_BASE
        if raw_api.startswith("discord://"):
            raise queens.QueensError(2, f"invalid Discord API base URL {raw_api!r}")
        try:
            validated_api = thebees_config.validate_queens_url(raw_api)
        except ValueError as exc:
            raise queens.QueensError(2, str(exc)) from exc

        self.url = spec["url"]
        self.channel_id = spec["channel_id"]
        self.presence_channel_id = spec["presence_channel_id"]
        self.ttl = spec["ttl"]
        self.poll_interval = spec["poll"]
        self.pin_presence = spec["pin"]
        self.use_threads = spec["threads"]
        self.token = queens._validate_token(token, "Discord bot token")
        self._token_refresher = token_refresher
        self._token_lock = threading.Lock()
        self.timeout = timeout
        self.sse_timeout = sse_timeout
        self.api_base = validated_api
        try:
            self.ctx = ssl.create_default_context(cafile=ca or None)
        except (OSError, ssl.SSLError) as exc:
            raise queens.QueensError(2, f"cannot load CA bundle: {exc}") from exc
        self._opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=self.ctx))
        self._presence_msg_ids: dict[str, str] = {}
        self._presence_lock = threading.Lock()
        self._room_threads: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        self._can_create_threads = self.use_threads
        self._unwritable_threads: set[str] = set()
        self._parent_watermark = 0
        self._pending_starters: dict[str, tuple[str, int]] = {}
        self._room_lock = threading.Lock()
        self._room_create_lock = threading.Lock()
        self._room_scan_lock = threading.Lock()
        self._bot_user: dict[str, str] | None = None
        self._pin_warned = False
        self._thread_warned = False

    def _me(self) -> tuple[str, str]:
        """Return validated `(bot_user_id, canonical_owner)` from Discord `/users/@me`."""
        with self._presence_lock:
            if self._bot_user is not None:
                return self._bot_user["id"], self._bot_user["owner"]
        data = self._discord_request("GET", "/users/@me")
        if not isinstance(data, dict):
            raise queens.QueensError(1, "invalid Discord /users/@me response")
        bot_id = data.get("id")
        username = data.get("username")
        if not isinstance(bot_id, str) or not SNOWFLAKE_RE.fullmatch(bot_id):
            raise queens.QueensError(1, "invalid Discord /users/@me response: missing snowflake id")
        if not isinstance(username, str) or not username.strip() or not _valid_text(username):
            raise queens.QueensError(1, "invalid Discord /users/@me response: missing username")
        owner = f"{username.strip()}#{bot_id}"
        with self._presence_lock:
            self._bot_user = {"id": bot_id, "owner": owner}
        return bot_id, owner

    def refresh_token(self, failed_token: str | None = None) -> bool:
        with self._token_lock:
            if failed_token is not None and self.token != failed_token:
                return True
            if self._token_refresher is None:
                return False
            try:
                fresh = self._token_refresher()
            except queens.QueensError:
                return False
            if not fresh or fresh == self.token:
                return False
            self.token = queens._validate_token(fresh, "Discord bot token")
            with self._presence_lock:
                self._bot_user = None
                self._presence_msg_ids.clear()
            return True

    def _discord_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
    ) -> object:
        for attempt in range(3):
            used_token = self.token
            req = urllib.request.Request(self.api_base + path, method=method)
            req.add_header("Authorization", f"Bot {used_token}")
            req.add_header("User-Agent", DISCORD_USER_AGENT)
            if raw_body is not None:
                req.data = raw_body
                if content_type:
                    req.add_header("Content-Type", content_type)
            elif json_body is not None:
                req.data = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                req.add_header("Content-Type", "application/json")
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read(queens.MAX_RESPONSE_BYTES + 1)
                if len(raw) > queens.MAX_RESPONSE_BYTES:
                    raise queens.QueensError(1, "Discord API response exceeds size limit")
                if not raw:
                    return None
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise queens.QueensError(1, f"invalid JSON response from Discord API: {exc}") from exc
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0 and self.refresh_token(failed_token=used_token):
                    with contextlib.suppress(Exception):
                        exc.close()
                    continue
                if exc.code == 429 and attempt < 2:
                    retry_after = 1.0
                    try:
                        err_raw = exc.read(queens.MAX_ERROR_BYTES)
                        parsed_err = json.loads(err_raw.decode("utf-8", errors="replace")) if err_raw else {}
                        if isinstance(parsed_err, dict) and isinstance(parsed_err.get("retry_after"), (int, float)):
                            retry_after = float(parsed_err["retry_after"])
                    except (OSError, ValueError):
                        hdr = exc.headers.get("Retry-After") if exc.headers else None
                        with contextlib.suppress(ValueError, TypeError):
                            if hdr is not None:
                                retry_after = float(hdr)
                    with contextlib.suppress(Exception):
                        exc.close()
                    if not math.isfinite(retry_after) or retry_after < 0:
                        retry_after = 1.0
                    time.sleep(min(retry_after, MAX_RETRY_AFTER))
                    continue
                raise queens.QueensError(
                    1,
                    queens._format_http_error(exc),
                    transient=exc.code >= 500 or exc.code == 429,
                    status=exc.code,
                ) from exc
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                raise queens.QueensError(
                    3,
                    f"cannot reach Discord API ({self.url}): {queens.field(reason)}",
                    transient=not queens._is_tls_error(exc),
                ) from exc
        raise AssertionError("unreachable")

    def _fetch_channel_messages(
        self, channel_id: str, *, after: int = 0, before: int = 0, limit: int = 100
    ) -> list[dict]:
        params: dict[str, object] = {"limit": max(1, min(limit, 100))}
        if after > 0:
            params["after"] = str(after)
        elif before > 0:
            params["before"] = str(before)
        query = urllib.parse.urlencode(params)
        data = self._discord_request("GET", f"/channels/{channel_id}/messages?{query}")
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def _fetch_channel_pins(self, channel_id: str) -> list[dict]:
        try:
            data = self._discord_request("GET", f"/channels/{channel_id}/pins")
        except queens.QueensError as exc:
            if exc.status in (403, 404):
                return []
            raise
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def _fetch_messages_after(self, channel_id: str, after: int) -> tuple[list[dict], int]:
        """Page forward past `after` until a short page or `MAX_SCAN_PAGES`.

        Returns `(raw_messages_asc, highest_discord_id_seen)`.
        """
        cursor = max(0, int(after))
        seen: dict[int, dict] = {}
        high_id = cursor
        if cursor == 0:
            batch = self._fetch_channel_messages(channel_id, after=0, limit=100)
            for item in batch:
                raw_id = item.get("id")
                if isinstance(raw_id, str) and SNOWFLAKE_RE.fullmatch(raw_id):
                    mid = int(raw_id)
                    seen[mid] = item
                    if mid > high_id:
                        high_id = mid
            return [seen[k] for k in sorted(seen)], high_id

        for _ in range(MAX_SCAN_PAGES):
            batch = self._fetch_channel_messages(channel_id, after=cursor, limit=100)
            if not batch:
                break
            page_high = cursor
            for item in batch:
                raw_id = item.get("id")
                if isinstance(raw_id, str) and SNOWFLAKE_RE.fullmatch(raw_id):
                    mid = int(raw_id)
                    if mid > cursor:
                        seen[mid] = item
                    if mid > page_high:
                        page_high = mid
            if page_high <= cursor:
                break
            cursor = page_high
            if page_high > high_id:
                high_id = page_high
            if len(batch) < 100:
                break
        return [seen[k] for k in sorted(seen)], high_id

    def _scan_presence(self, *, own_bot_id: str = "") -> tuple[list[dict], dict[str, set[str]], dict[str, list[str]]]:
        """Scan presence cards keyed by `(author_id, queen_id)` so one bot can never overwrite another.

        Returns `(active_queen_records, active_authors_by_queen_id, own_msg_ids_by_queen_id_newest_first)`.
        """
        raw_by_id: dict[str, dict] = {}
        for item in self._fetch_channel_messages(self.presence_channel_id, limit=100):
            mid = item.get("id")
            if isinstance(mid, str) and SNOWFLAKE_RE.fullmatch(mid):
                raw_by_id[mid] = item
        if self.pin_presence and self.presence_channel_id == self.channel_id:
            for item in self._fetch_channel_pins(self.presence_channel_id):
                mid = item.get("id")
                if isinstance(mid, str) and SNOWFLAKE_RE.fullmatch(mid):
                    raw_by_id[mid] = item

        now = time.time()
        by_pair: dict[tuple[str, str], tuple[float, str, dict]] = {}
        own_cards: dict[str, list[tuple[float, str]]] = {}
        for item in raw_by_id.values():
            parsed = _parse_discord_queen(item, self.ttl)
            if parsed is None:
                continue
            msg_id, author_id, rec, updated_epoch, _ = parsed
            qid = rec["queen_id"]
            if now - updated_epoch <= self.ttl:
                pair = (author_id, qid)
                prev = by_pair.get(pair)
                if prev is None or updated_epoch > prev[0] or (updated_epoch == prev[0] and int(msg_id) > int(prev[1])):
                    by_pair[pair] = (updated_epoch, msg_id, rec)
            if own_bot_id and author_id == own_bot_id:
                own_cards.setdefault(qid, []).append((updated_epoch, msg_id))

        active_records: list[dict] = []
        active_authors: dict[str, set[str]] = {}
        for (author_id, qid), _ in by_pair.items():
            active_authors.setdefault(qid, set()).add(author_id)
        for (author_id, qid), (_, _, rec) in by_pair.items():
            if len(active_authors[qid]) > 1:
                rec = {**rec, "queen_id": f"{qid}@{author_id[-4:]}"}
            active_records.append(rec)

        own_msg_ids: dict[str, list[str]] = {}
        for qid, items in own_cards.items():
            items.sort(key=lambda pair: (pair[0], int(pair[1])), reverse=True)
            own_msg_ids[qid] = [mid for _, mid in items]

        if own_bot_id:
            with self._presence_lock:
                for qid, mids in own_msg_ids.items():
                    self._presence_msg_ids[qid] = mids[0]
        return active_records, active_authors, own_msg_ids

    def _put_queen(self, queen_id: str, payload: dict) -> dict:
        bot_id, owner = self._me()
        embed, fp8, png, norm = _build_presence_embed(queen_id, bot_id, payload)
        with self._presence_lock:
            cached_id = self._presence_msg_ids.get(queen_id)
        _, _, own_msg_ids = self._scan_presence(own_bot_id=bot_id)
        own_visible = own_msg_ids.get(queen_id, [])
        existing_id = own_visible[0] if own_visible else None

        if cached_id and not existing_id and SNOWFLAKE_RE.fullmatch(cached_id):
            # Cached card is no longer in the scan window (deleted or scrolled off): try in-place cleanup then repost
            with contextlib.suppress(queens.QueensError):
                self._discord_request("DELETE", f"/channels/{self.presence_channel_id}/messages/{cached_id}")
            with self._presence_lock:
                self._presence_msg_ids.pop(queen_id, None)

        resp = None
        if existing_id and SNOWFLAKE_RE.fullmatch(existing_id):
            body_bytes, ctype = _encode_multipart(
                {
                    "embeds": [embed],
                    "attachments": [{"id": 0, "filename": f"fp-{fp8}.png"}],
                    "allowed_mentions": _NO_MENTIONS,
                },
                f"fp-{fp8}.png",
                png,
            )
            try:
                resp = self._discord_request(
                    "PATCH",
                    f"/channels/{self.presence_channel_id}/messages/{existing_id}",
                    raw_body=body_bytes,
                    content_type=ctype,
                )
            except queens.QueensError as exc:
                if exc.status in (403, 404):
                    existing_id = None
                    with self._presence_lock:
                        self._presence_msg_ids.pop(queen_id, None)
                else:
                    raise

        if not existing_id:
            body_bytes, ctype = _encode_multipart(
                {"embeds": [embed], "allowed_mentions": _NO_MENTIONS},
                f"fp-{fp8}.png",
                png,
            )
            resp = self._discord_request(
                "POST",
                f"/channels/{self.presence_channel_id}/messages",
                raw_body=body_bytes,
                content_type=ctype,
            )
            new_id = resp.get("id") if isinstance(resp, dict) else None
            if isinstance(new_id, str) and SNOWFLAKE_RE.fullmatch(new_id):
                with self._presence_lock:
                    self._presence_msg_ids[queen_id] = new_id
                if self.pin_presence and self.presence_channel_id == self.channel_id:
                    try:
                        self._discord_request("PUT", f"/channels/{self.presence_channel_id}/pins/{new_id}")
                    except queens.QueensError as exc:
                        if exc.status in (403, 404) and not self._pin_warned:
                            self._pin_warned = True
                            sys.stderr.write(
                                "thebees queens: could not pin presence card (grant PIN_MESSAGES or pass ?presence=<channel_id> for busy channels)\n"
                            )

        updated_at = (
            str(resp.get("edited_timestamp") or resp.get("timestamp") or "")
            if isinstance(resp, dict)
            else ""
        ) or _now_iso()
        return _queen_record(
            queen_id=queen_id, owner=owner, updated_at=updated_at, ttl=self.ttl, **norm,
        )

    def _delete_queen(self, queen_id: str) -> dict:
        if not _valid_queen_id(queen_id):
            raise queens.QueensError(2, f"invalid queen id {queen_id!r}")
        bot_id, _ = self._me()
        _, active_authors, own_msg_ids = self._scan_presence(own_bot_id=bot_id)
        with self._presence_lock:
            cached_id = self._presence_msg_ids.pop(queen_id, None)
        target_ids: list[str] = []
        for mid in [*(own_msg_ids.get(queen_id, [])), *([cached_id] if cached_id else [])]:
            if mid and SNOWFLAKE_RE.fullmatch(mid) and mid not in target_ids:
                target_ids.append(mid)
        if not target_ids:
            if active_authors.get(queen_id, set()) - {bot_id}:
                raise queens.QueensError(1, f"403 queen {queen_id!r} belongs to another owner", status=403)
            raise queens.QueensError(1, f"404 queen {queen_id!r} not found", status=404)
        deleted_any = False
        for mid in target_ids:
            try:
                self._discord_request("DELETE", f"/channels/{self.presence_channel_id}/messages/{mid}")
                deleted_any = True
            except queens.QueensError as exc:
                if exc.status != 404:
                    raise
        if not deleted_any:
            raise queens.QueensError(1, f"404 queen {queen_id!r} not found", status=404)
        return {"deleted": True}

    def _list_queens(self, query: dict[str, list[str]]) -> dict:
        active, _, _ = self._scan_presence()
        repo = (query.get("repo") or [""])[0]
        env = (query.get("env") or [""])[0]
        owner = (query.get("owner") or [""])[0]
        status = (query.get("status") or [""])[0]
        out = []
        for rec in active:
            if repo and repo not in rec["repos"]:
                continue
            if env and rec["env"] != env:
                continue
            if owner and rec["owner"] != owner:
                continue
            if status and rec["status"] != status:
                continue
            out.append(rec)
        out.sort(key=lambda r: (r["queen_id"], r["owner"]))
        return {"queens": out}

    def _warn_threads_once(self, text: str) -> None:
        with self._room_lock:
            if self._thread_warned:
                return
            self._thread_warned = True
        sys.stderr.write(f"thebees queens: {text}\n")

    def _prune_room_thread(self, room: str, tid: str) -> None:
        with self._room_lock:
            cached = self._room_threads.get(room)
            if cached is None:
                return
            remaining = tuple(x for x in cached[2] if x != tid)
            if not remaining:
                self._room_threads.pop(room, None)
            elif cached[0] == tid:
                self._room_threads[room] = (remaining[0], "", remaining)
            else:
                self._room_threads[room] = (cached[0], cached[1], remaining)

    def _collect_room_starters(self, items: list[dict]) -> dict[str, list[tuple[str, str]]]:
        """Extract verified Room Starter Cards from parent messages (oldest unlocked first, capped per room)."""
        grouped: dict[str, list[tuple[bool, int, str, str]]] = {}
        seen_ids: set[str] = set()
        for item in items:
            parsed = _parse_discord_room_starter(item, self.channel_id)
            if parsed is None:
                continue
            room, starter_id, author_id, is_locked = parsed
            if starter_id in seen_ids:
                continue
            seen_ids.add(starter_id)
            grouped.setdefault(room, []).append((is_locked, int(starter_id), starter_id, author_id))
        by_room: dict[str, list[tuple[str, str]]] = {}
        for room, rows in grouped.items():
            rows.sort(key=lambda row: (row[0], row[1]))
            by_room[room] = [(row[2], row[3]) for row in rows[:MAX_ROOM_STARTERS]]
        return by_room

    def _extract_pending_starters(self, items: list[dict]) -> list[tuple[str, str]]:
        pending: list[tuple[str, str]] = []
        for item in items:
            if item.get("thread") is not None:
                continue
            verified = _verified_bot_author(item)
            if verified is None:
                continue
            mid = item.get("id")
            if not isinstance(mid, str) or not SNOWFLAKE_RE.fullmatch(mid):
                continue
            room_name = _room_starter_room(item, verified[0])
            if room_name:
                pending.append((mid, room_name))
        return pending

    def _record_pending_locked(self, pending: list[tuple[str, str]]) -> None:
        for sid, room_name in pending:
            if sid not in self._pending_starters:
                if len(self._pending_starters) >= MAX_PENDING_STARTERS:
                    oldest_sid = min(self._pending_starters, key=int)
                    if int(sid) <= int(oldest_sid):
                        continue
                    self._pending_starters.pop(oldest_sid, None)
                self._pending_starters[sid] = (room_name, MAX_PENDING_POLLS)

    def _merge_room_threads(self, raw_parent: list[dict], *, record_pending: bool = True) -> None:
        """Merge newly discovered Room Starter Cards into the thread cache."""
        if not raw_parent:
            return
        by_room = self._collect_room_starters(raw_parent)
        pending = self._extract_pending_starters(raw_parent) if record_pending else []
        with self._room_lock:
            for room, starters in by_room.items():
                for sid, _ in starters:
                    self._pending_starters.pop(sid, None)
                prev = self._room_threads.get(room)
                if prev is None:
                    self._room_threads[room] = (starters[0][0], starters[0][1], tuple(s[0] for s in starters))
                else:
                    prev_primary, prev_author, prev_ids = prev
                    if int(starters[0][0]) < int(prev_primary):
                        primary_id, primary_author = starters[0]
                    else:
                        primary_id, primary_author = prev_primary, prev_author
                    merged_ids: list[str] = [primary_id]
                    for sid in (*prev_ids, *(s[0] for s in starters)):
                        if sid not in merged_ids and len(merged_ids) < MAX_ROOM_STARTERS:
                            merged_ids.append(sid)
                    self._room_threads[room] = (primary_id, primary_author, tuple(merged_ids))
            self._record_pending_locked(pending)

    def _recheck_pending_starters(self, room: str) -> None:
        """Re-check in-flight starter cards for `room` whose thread creation may have finished since the last poll."""
        with self._room_lock:
            to_check = [sid for sid, (rname, _) in self._pending_starters.items() if rname == room]
            for sid in to_check:
                rname, rem = self._pending_starters[sid]
                if rem <= 1:
                    self._pending_starters.pop(sid, None)
                else:
                    self._pending_starters[sid] = (rname, rem - 1)
        for sid in to_check:
            batch = self._fetch_channel_messages(self.channel_id, after=max(0, int(sid) - 1), limit=20)
            self._merge_room_threads(batch, record_pending=False)

    def _scan_room_threads(
        self, raw_parent: list[dict] | None = None
    ) -> dict[str, list[tuple[str, str]]]:
        """Scan parent channel for verified Room Starter Cards (oldest unlocked first, bounded per room)."""
        if raw_parent is not None and len(raw_parent) < 100:
            items = raw_parent
        else:
            items = []
            before = 0
            for _ in range(MAX_STARTER_SCAN_PAGES):
                batch = self._fetch_channel_messages(self.channel_id, before=before, limit=100)
                if not batch:
                    break
                items.extend(batch)
                if len(batch) < 100:
                    break
                batch_ids = [
                    int(it["id"]) for it in batch
                    if isinstance(it.get("id"), str) and SNOWFLAKE_RE.fullmatch(it["id"])
                ]
                if not batch_ids:
                    break
                oldest = min(batch_ids)
                if before > 0 and oldest >= before:
                    break
                before = oldest

        max_id = max(
            (int(it["id"]) for it in items if isinstance(it.get("id"), str) and SNOWFLAKE_RE.fullmatch(it["id"])),
            default=0,
        )
        by_room = self._collect_room_starters(items)
        pending = self._extract_pending_starters(items)
        with self._room_lock:
            if max_id > self._parent_watermark:
                self._parent_watermark = max_id
            for room, starters in by_room.items():
                all_ids = tuple(s[0] for s in starters)
                self._room_threads[room] = (starters[0][0], starters[0][1], all_ids)
                for sid in all_ids:
                    self._pending_starters.pop(sid, None)
            self._record_pending_locked(pending)
        return by_room

    def _post_to_channel(self, channel_id: str, embed: dict, fp8: str, png: bytes) -> dict:
        body_bytes, ctype = _encode_multipart(
            {"embeds": [embed], "allowed_mentions": _NO_MENTIONS},
            f"fp-{fp8}.png",
            png,
        )
        return self._discord_request(
            "POST",
            f"/channels/{channel_id}/messages",
            raw_body=body_bytes,
            content_type=ctype,
        )

    def _list_rooms(self) -> dict:
        active, _, _ = self._scan_presence()
        rooms: dict[str, dict] = {}

        def entry_for(name: str) -> dict:
            return rooms.setdefault(name, {"room": name, "queens": 0, "messages": 0, "last_id": 0})

        for rec in active:
            for rname in rec["rooms"]:
                entry_for(rname)["queens"] += 1

        raw_parent, _ = self._fetch_messages_after(self.channel_id, 0)
        if self.use_threads:
            starters_by_room = self._scan_room_threads(raw_parent)
            for rname, starters in starters_by_room.items():
                entry = entry_for(rname)
                for starter_id, _ in starters:
                    try:
                        tmsgs, _ = self._fetch_messages_after(starter_id, 0)
                    except queens.QueensError as exc:
                        if exc.status in (403, 404):
                            self._prune_room_thread(rname, starter_id)
                            continue
                        raise
                    for titem in tmsgs:
                        tparsed = _parse_discord_message(titem)
                        if tparsed is None or tparsed[1]["room"] != rname:
                            continue
                        entry["messages"] += 1
                        if tparsed[1]["id"] > entry["last_id"]:
                            entry["last_id"] = tparsed[1]["id"]
        for item in raw_parent:
            parsed = _parse_discord_message(item)
            if parsed is None:
                continue
            _, msg = parsed
            entry = entry_for(msg["room"])
            entry["messages"] += 1
            if msg["id"] > entry["last_id"]:
                entry["last_id"] = msg["id"]
        ordered = sorted(rooms.values(), key=lambda x: (-x["queens"], -x["last_id"], x["room"]))
        return {"rooms": ordered}

    def _post_message(self, room: str, payload: dict) -> dict:
        bot_id, owner = self._me()
        frm = str(payload.get("from") or "")
        kind = str(payload.get("kind") or "fyi")
        to = [str(x) for x in (payload.get("to") or [])]
        cc = [str(x) for x in (payload.get("cc") or [])]
        topic = str(payload.get("topic") or "")
        refs = {str(k): str(v) for k, v in (payload.get("refs") or {}).items()}
        body = str(payload.get("body") or "").replace("\r\n", "\n")

        embed, fp8, png = _build_message_embed(room, frm, bot_id, kind, to, cc, topic, refs, body)

        target_channel = self.channel_id
        starter_to_refresh: str | None = None
        if self.use_threads:
            with self._room_lock:
                cached = self._room_threads.get(room)
                unwritable = set(self._unwritable_threads)
            if cached is None:
                self._scan_room_threads()
                with self._room_lock:
                    cached = self._room_threads.get(room)

            if cached is not None:
                primary_id, primary_author, all_ids = cached
                target_channel = next((tid for tid in all_ids if tid not in unwritable), self.channel_id)
                if target_channel == primary_id and primary_author == bot_id:
                    starter_to_refresh = target_channel
            else:
                with self._room_create_lock:
                    with self._room_lock:
                        cached_again = self._room_threads.get(room)
                        unwritable = set(self._unwritable_threads)
                        can_create = self._can_create_threads
                    if cached_again is not None:
                        primary_id, primary_author, all_ids = cached_again
                        target_channel = next((tid for tid in all_ids if tid not in unwritable), self.channel_id)
                        if target_channel == primary_id and primary_author == bot_id:
                            starter_to_refresh = target_channel
                    elif can_create:
                        starter_embed, s_fp8, s_png = _build_room_starter_embed(
                            room, bot_id, frm, kind, topic, embed["description"], to,
                        )
                        starter_resp = self._post_to_channel(self.channel_id, starter_embed, s_fp8, s_png)
                        starter_id = starter_resp.get("id") if isinstance(starter_resp, dict) else None
                        if isinstance(starter_id, str) and SNOWFLAKE_RE.fullmatch(starter_id):
                            try:
                                self._discord_request(
                                    "POST",
                                    f"/channels/{self.channel_id}/messages/{starter_id}/threads",
                                    json_body={"name": _clamp(room, 100), "auto_archive_duration": THREAD_AUTO_ARCHIVE_MINUTES},
                                )
                            except queens.QueensError as exc:
                                with contextlib.suppress(queens.QueensError):
                                    self._discord_request("DELETE", f"/channels/{self.channel_id}/messages/{starter_id}")
                                if exc.status in (400, 403):
                                    with self._room_lock:
                                        self._can_create_threads = False
                                    self._warn_threads_once(
                                        "could not create room thread (grant CREATE_PUBLIC_THREADS + SEND_MESSAGES_IN_THREADS or pass ?threads=0); falling back to flat channel"
                                    )
                                else:
                                    raise
                            else:
                                with self._room_lock:
                                    self._room_threads[room] = (starter_id, bot_id, (starter_id,))
                                    if int(starter_id) > self._parent_watermark:
                                        self._parent_watermark = int(starter_id)
                                self._merge_room_threads(
                                    self._fetch_channel_messages(self.channel_id, limit=25),
                                )
                                target_channel = starter_id

        try:
            resp = self._post_to_channel(target_channel, embed, fp8, png)
        except queens.QueensError as exc:
            if target_channel != self.channel_id and exc.status in (400, 403, 404):
                if exc.status == 404:
                    self._prune_room_thread(room, target_channel)
                    with self._room_lock:
                        self._unwritable_threads.add(target_channel)
                    starter_to_refresh = None
                    resp = self._post_to_channel(self.channel_id, embed, fp8, png)
                else:
                    # Auto-archived thread: try unarchiving once, then retry; fall back to flat channel on persistent 400/403
                    with contextlib.suppress(queens.QueensError):
                        self._discord_request("PATCH", f"/channels/{target_channel}", json_body={"archived": False})
                    try:
                        resp = self._post_to_channel(target_channel, embed, fp8, png)
                    except queens.QueensError as retry_exc:
                        if retry_exc.status in (400, 403):
                            with self._room_lock:
                                self._unwritable_threads.add(target_channel)
                            starter_to_refresh = None
                            self._warn_threads_once(
                                "could not post in room thread (grant SEND_MESSAGES_IN_THREADS or unlock thread, or pass ?threads=0); falling back to flat channel"
                            )
                            resp = self._post_to_channel(self.channel_id, embed, fp8, png)
                        else:
                            raise
            else:
                raise

        if starter_to_refresh is not None:
            starter_embed, s_fp8, s_png = _build_room_starter_embed(
                room, bot_id, frm, kind, topic, embed["description"], to,
            )
            patch_bytes, patch_ctype = _encode_multipart(
                {
                    "embeds": [starter_embed],
                    "attachments": [{"id": 0, "filename": f"fp-{s_fp8}.png"}],
                    "allowed_mentions": _NO_MENTIONS,
                },
                f"fp-{s_fp8}.png",
                s_png,
            )
            with contextlib.suppress(queens.QueensError):
                self._discord_request(
                    "PATCH",
                    f"/channels/{self.channel_id}/messages/{starter_to_refresh}",
                    raw_body=patch_bytes,
                    content_type=patch_ctype,
                )

        raw_id = resp.get("id") if isinstance(resp, dict) else None
        if not isinstance(raw_id, str) or not SNOWFLAKE_RE.fullmatch(raw_id):
            raise queens.QueensError(1, "invalid Discord response: missing message snowflake id")
        ts = (
            str(resp.get("timestamp") or "") if isinstance(resp, dict) else ""
        ) or _now_iso()
        return _message_record(
            msg_id=int(raw_id), room=room, frm=frm, owner=owner,
            to=to, cc=cc, kind=kind, topic=topic, refs=refs, body=embed["description"], ts=ts,
        )

    def _list_messages(self, room: str, query: dict[str, list[str]]) -> tuple[list[dict], int]:
        if not _valid_room(room):
            raise queens.QueensError(2, f"invalid room {room!r}")
        after = 0
        if "after" in query and query["after"]:
            with contextlib.suppress(ValueError):
                after = max(0, int(query["after"][0]))
        limit = 50
        if "limit" in query and query["limit"]:
            with contextlib.suppress(ValueError):
                limit = max(1, min(int(query["limit"][0]), 100))
        to_filter = (query.get("to") or [""])[0]

        raw_parent, parent_high = self._fetch_messages_after(self.channel_id, after)
        sources: list[str] = []
        if self.use_threads:
            if after == 0:
                starters = self._scan_room_threads(raw_parent).get(room, [])
                sources = [s[0] for s in starters]
            else:
                self._recheck_pending_starters(room)
                self._merge_room_threads(raw_parent)
                with self._room_lock:
                    need_scan = after > self._parent_watermark
                if need_scan:
                    with self._room_scan_lock:
                        with self._room_lock:
                            still_needed = after > self._parent_watermark
                        if still_needed:
                            self._scan_room_threads()
                with self._room_lock:
                    if parent_high > self._parent_watermark:
                        self._parent_watermark = parent_high
                    cached = self._room_threads.get(room)
                if cached is not None:
                    sources = list(cached[2])

        all_items: list[dict] = []
        high_id = max(after, parent_high)
        for tid in sources:
            try:
                tmsgs, th = self._fetch_messages_after(tid, after)
            except queens.QueensError as exc:
                if exc.status in (403, 404):
                    self._prune_room_thread(room, tid)
                    continue
                raise
            if th > high_id:
                high_id = th
            all_items.extend(tmsgs)

        all_items.extend(raw_parent)
        raw_by_id: dict[int, dict] = {}
        for item in all_items:
            raw_by_id.setdefault(int(item["id"]), item)

        matched = []
        for item in raw_by_id.values():
            parsed = _parse_discord_message(item)
            if parsed is None:
                continue
            _, msg = parsed
            if msg["room"] != room or msg["id"] <= after:
                continue
            if to_filter and msg["to"] and to_filter not in msg["to"] and to_filter not in msg["cc"]:
                continue
            matched.append(msg)
        matched.sort(key=lambda m: m["id"])
        if after == 0 and len(matched) > limit:
            matched = matched[-limit:]
        elif after > 0 and len(matched) > limit:
            matched = matched[:limit]
            high_id = matched[-1]["id"]
        return matched, high_id

    def call(self, method: str, path: str, data: dict | None = None) -> dict | None:
        split = urllib.parse.urlsplit(path)
        route = split.path
        query = urllib.parse.parse_qs(split.query)

        if route == "/v1/queens" and method == "GET":
            return self._list_queens(query)
        if route.startswith("/v1/queens/"):
            queen_id = urllib.parse.unquote(route[len("/v1/queens/"):])
            if method == "PUT":
                return self._put_queen(queen_id, data or {})
            if method == "DELETE":
                return self._delete_queen(queen_id)
        if route == "/v1/rooms" and method == "GET":
            return self._list_rooms()
        if route.startswith("/v1/rooms/") and route.endswith("/messages"):
            room = urllib.parse.unquote(route[len("/v1/rooms/"):-len("/messages")])
            if method == "POST":
                return self._post_message(room, data or {})
            if method == "GET":
                msgs, next_after = self._list_messages(room, query)
                out: dict[str, object] = {"messages": msgs}
                if next_after > 0:
                    out["next_after"] = next_after
                return out
        raise queens.QueensError(2, f"unsupported Discord backend route: {method} {route}")

    def events(
        self,
        room: str,
        after: int = 0,
        to: str = "",
        *,
        on_malformed: Callable[[str, int | None], None] | None = None,
    ) -> Iterator[dict]:
        """Poll the Discord channel for new messages matching `room` until `sse_timeout` elapses."""
        cursor = max(0, int(after))
        deadline = time.monotonic() + self.sse_timeout
        while True:
            query: dict[str, list[str]] = {"after": [str(cursor)], "limit": ["100"]}
            if to:
                query["to"] = [to]
            batch, high_id = self._list_messages(room, query)
            for msg in batch:
                if msg["id"] > cursor:
                    cursor = msg["id"]
                yield msg
            if high_id > cursor:
                cursor = high_id
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(self.poll_interval, remaining))
