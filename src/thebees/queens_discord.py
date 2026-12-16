"""Discord REST backend for `thebees queens`: structured Embeds + pure-stdlib PNG fingerprints.

Implements the same 7-route `call()` + `events()` interface as `queens.Client` so every
`thebees queens` subcommand (`join`, `status`, `who`, `rooms`, `send`, `tail`, `watch`, `leave`)
and `thebees queens board` work directly over a Discord channel with zero hosted hub server and
zero external dependencies.

URL format:
    discord://<channel_id>[?presence=<presence_channel_id>&ttl=<seconds>&poll=<seconds>]
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import http.client
import json
import math
import os
import re
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from typing import Callable, Iterator

from thebees.ratings_fetch import NoRedirect

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/STRML/thebees, 1.0)"
SNOWFLAKE_RE = re.compile(r"^[0-9]{15,22}\Z")
ENVELOPE_PREFIX = "thebees:v1|"
DEFAULT_TTL = 300
MIN_TTL = 30
MAX_TTL = 86400
DEFAULT_POLL = 3.0
MIN_POLL = 1.0
MAX_POLL = 60.0
MAX_DISCORD_DESCRIPTION = 4000
MAX_DISCORD_FOOTER = 2048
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
_ALLOWED_QUERY_KEYS = frozenset({"presence", "ttl", "poll"})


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

    params = []
    if presence_id != channel_id:
        params.append(("presence", presence_id))
    if ttl != DEFAULT_TTL:
        params.append(("ttl", str(ttl)))
    if poll != DEFAULT_POLL:
        params.append(("poll", f"{poll:g}"))
    canonical = f"discord://{channel_id}"
    if params:
        canonical += "?" + urllib.parse.urlencode(params)
    return {
        "url": canonical,
        "channel_id": channel_id,
        "presence_channel_id": presence_id,
        "ttl": ttl,
        "poll": poll,
    }


def canonical_fingerprint(kind_tag: str, payload: dict) -> str:
    """Return a deterministic 16-hex SHA-256 fingerprint for a Queens message or presence record."""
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
    # Corner dots distinguish presence cards (gold) from messages (silver)
    grid[0][0] = accent
    grid[0][PNG_GRID - 1] = accent
    if is_presence:
        grid[PNG_GRID - 1][0] = accent
        grid[PNG_GRID - 1][PNG_GRID - 1] = accent

    width = PNG_GRID * PNG_SCALE
    height = PNG_GRID * PNG_SCALE
    rows = bytearray()
    for gy in range(PNG_GRID):
        row = bytearray([0])  # filter type 0 (None)
        for gx in range(PNG_GRID):
            r, g, b = grid[gy][gx]
            row.extend(bytes((r, g, b)) * PNG_SCALE)
        for _ in range(PNG_SCALE):
            rows.extend(row)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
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


def _owner_from_queen_id(queen_id: str) -> str:
    if ":" in queen_id:
        owner = queen_id.split(":", 1)[0].strip()
        if owner:
            return owner
    return queen_id.strip() or "discord"


def _clamp(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)] + "…"


def _parse_envelope(discord_msg: dict, expected_tag: str) -> tuple[str, dict, dict] | None:
    """Extract `(fp8, meta_dict, embed_dict)` from a Discord message carrying a `thebees:v1` embed."""
    embeds = discord_msg.get("embeds")
    if not isinstance(embeds, list):
        return None
    for embed in embeds:
        if not isinstance(embed, dict):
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


def _build_message_embed(room: str, frm: str, owner: str, kind: str, to: list[str], cc: list[str], topic: str, refs: dict[str, str], body: str) -> tuple[dict, str, bytes]:
    from thebees import queens

    if len(body) > MAX_DISCORD_DESCRIPTION:
        raise queens.QueensError(2, f"discord message body exceeds {MAX_DISCORD_DESCRIPTION} character embed limit")
    fp_payload = {
        "r": room, "f": frm, "o": owner, "k": kind,
        "to": to, "cc": cc, "tp": topic, "rf": refs, "b": body,
    }
    fp16 = canonical_fingerprint("msg", fp_payload)
    fp8 = fp16[:8]
    meta = {
        "r": room, "f": frm, "o": owner, "k": kind,
        "to": to, "cc": cc, "tp": topic, "rf": refs,
    }
    footer_text = f"{ENVELOPE_PREFIX}msg|{fp8}|{json.dumps(meta, sort_keys=True, separators=(',', ':'), ensure_ascii=False)}"
    if len(footer_text) > MAX_DISCORD_FOOTER:
        raise queens.QueensError(2, f"discord message metadata exceeds {MAX_DISCORD_FOOTER} character footer limit")

    title = f"[{kind}] {room}" + (f" · {topic}" if topic else "")
    fields = [{"name": "From", "value": f"`{frm}`", "inline": True}]
    if to:
        fields.append({"name": "To", "value": ", ".join(f"`{x}`" for x in to)[:1024], "inline": True})
    if cc:
        fields.append({"name": "CC", "value": ", ".join(f"`{x}`" for x in cc)[:1024], "inline": True})
    if refs:
        refs_text = " ".join(f"`{k}={v}`" for k, v in refs.items())
        fields.append({"name": "Refs", "value": _clamp(refs_text, 1024), "inline": False})

    embed = {
        "title": _clamp(title, 256),
        "description": body,
        "color": KIND_COLORS.get(kind, 0x58A6FF),
        "fields": fields,
        "thumbnail": {"url": f"attachment://fp-{fp8}.png"},
        "footer": {"text": footer_text},
    }
    png = render_fingerprint_png(frm, fp16, is_presence=False)
    return embed, fp8, png


def _build_presence_embed(queen_id: str, owner: str, payload: dict) -> tuple[dict, str, bytes]:
    from thebees import queens

    repos = [str(r) for r in (payload.get("repos") or [])]
    env = str(payload.get("env") or "")
    branch = str(payload.get("branch") or "")
    status = str(payload.get("status") or "working")
    summary = str(payload.get("summary") or "")
    touching = [str(t) for t in (payload.get("touching") or [])]
    harness = str(payload.get("harness") or "")
    model = str(payload.get("model") or "")

    fp_payload = {
        "q": queen_id, "o": owner, "rp": repos, "e": env, "br": branch,
        "s": status, "sm": summary, "t": touching, "h": harness, "m": model,
    }
    fp16 = canonical_fingerprint("queen", fp_payload)
    fp8 = fp16[:8]
    footer_text = f"{ENVELOPE_PREFIX}queen|{fp8}|{json.dumps(fp_payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)}"
    if len(footer_text) > MAX_DISCORD_FOOTER:
        raise queens.QueensError(2, f"discord presence record exceeds {MAX_DISCORD_FOOTER} character footer limit")

    dot = STATUS_DOTS.get(status, "·")
    fields = []
    if repos:
        fields.append({"name": "Repos", "value": _clamp(", ".join(f"`{r}`" for r in repos), 1024), "inline": True})
    env_branch = " · ".join(filter(None, (f"env:{env}" if env else "", branch)))
    if env_branch:
        fields.append({"name": "Env / Branch", "value": _clamp(env_branch, 1024), "inline": True})
    if harness or model:
        fields.append({"name": "Seat", "value": _clamp(" / ".join(filter(None, (harness, model))), 1024), "inline": True})
    if touching:
        fields.append({"name": "Touching", "value": _clamp(", ".join(f"`{t}`" for t in touching), 1024), "inline": False})

    embed = {
        "title": _clamp(f"{dot} {queen_id} · {status}", 256),
        "description": _clamp(summary or "-", MAX_DISCORD_DESCRIPTION),
        "color": STATUS_COLORS.get(status, 0x58A6FF),
        "fields": fields,
        "thumbnail": {"url": f"attachment://fp-{fp8}.png"},
        "footer": {"text": footer_text},
    }
    png = render_fingerprint_png(queen_id, fp16, is_presence=True)
    return embed, fp8, png


def _author_owner(discord_msg: dict, fallback: str) -> str:
    author = discord_msg.get("author")
    if isinstance(author, dict):
        uname = author.get("username")
        if isinstance(uname, str) and uname.strip():
            return uname.strip()
        uid = author.get("id")
        if isinstance(uid, str) and uid.strip():
            return uid.strip()
    return fallback


def _author_id(discord_msg: dict) -> str:
    author = discord_msg.get("author")
    if isinstance(author, dict) and isinstance(author.get("id"), str):
        return author["id"].strip()
    return ""


def _parse_discord_message(discord_msg: dict) -> dict | None:
    parsed = _parse_envelope(discord_msg, "msg")
    if parsed is None:
        return None
    fp8, meta, embed = parsed
    raw_id = discord_msg.get("id")
    if not isinstance(raw_id, str) or not raw_id.isdigit():
        return None
    msg_id = int(raw_id)
    room = str(meta.get("r") or "")
    frm = str(meta.get("f") or "")
    meta_owner = str(meta.get("o") or _owner_from_queen_id(frm))
    owner = _author_owner(discord_msg, meta_owner)
    kind = str(meta.get("k") or "fyi")
    to = [str(x) for x in meta.get("to", [])] if isinstance(meta.get("to"), list) else []
    cc = [str(x) for x in meta.get("cc", [])] if isinstance(meta.get("cc"), list) else []
    topic = str(meta.get("tp") or "")
    refs = {str(k): str(v) for k, v in meta.get("rf", {}).items()} if isinstance(meta.get("rf"), dict) else {}
    body = str(embed.get("description") or "")
    expected_fp = canonical_fingerprint("msg", {
        "r": room, "f": frm, "o": meta_owner, "k": kind,
        "to": to, "cc": cc, "tp": topic, "rf": refs, "b": body,
    })[:8]
    if fp8 != expected_fp:
        refs = {**refs, "fp_mismatch": f"{fp8}!={expected_fp}"}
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
        "fingerprint": fp8,
        "fingerprint_ok": fp8 == expected_fp,
        "created_at": str(discord_msg.get("timestamp") or ""),
    }


def _parse_discord_queen(discord_msg: dict, ttl: int) -> tuple[str, str, dict, float] | None:
    parsed = _parse_envelope(discord_msg, "queen")
    if parsed is None:
        return None
    fp8, meta, _ = parsed
    queen_id = str(meta.get("q") or "").strip()
    if not queen_id:
        return None
    updated_at = str(discord_msg.get("edited_timestamp") or discord_msg.get("timestamp") or "")
    epoch = _parse_iso_epoch(updated_at)
    if epoch is None:
        return None
    repos = [str(r) for r in meta.get("rp", [])] if isinstance(meta.get("rp"), list) else []
    meta_owner = str(meta.get("o") or _owner_from_queen_id(queen_id))
    rec = {
        "queen_id": queen_id,
        "owner": _author_owner(discord_msg, meta_owner),
        "repos": repos,
        "rooms": [f"repo:{r}" for r in repos],
        "env": str(meta.get("e") or ""),
        "branch": str(meta.get("br") or ""),
        "status": str(meta.get("s") or "working"),
        "summary": str(meta.get("sm") or ""),
        "touching": [str(t) for t in meta.get("t", [])] if isinstance(meta.get("t"), list) else [],
        "harness": str(meta.get("h") or ""),
        "model": str(meta.get("m") or ""),
        "updated_at": updated_at,
        "last_seen": updated_at,
        "ttl_seconds": ttl,
        "fingerprint": fp8,
    }
    return str(discord_msg.get("id") or ""), _author_id(discord_msg), rec, epoch


class DiscordClient:
    """Stdlib Discord REST adapter implementing the `queens.Client` interface."""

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
        from thebees import queens

        try:
            spec = parse_discord_url(url)
        except ValueError as exc:
            raise queens.QueensError(2, str(exc)) from exc
        if not token:
            raise queens.QueensError(2, "discord:// backend requires a bot token via QUEENS_TOKEN or queens.token_command")
        self.url = spec["url"]
        self.channel_id = spec["channel_id"]
        self.presence_channel_id = spec["presence_channel_id"]
        self.ttl = spec["ttl"]
        self.poll_interval = spec["poll"]
        self.token = queens._validate_token(token, "Discord bot token")
        self._token_refresher = token_refresher
        self._token_lock = threading.Lock()
        self.timeout = timeout
        self.sse_timeout = sse_timeout
        self.api_base = (api_base or DISCORD_API_BASE).rstrip("/")
        try:
            self.ctx = ssl.create_default_context(cafile=ca or None)
        except (OSError, ssl.SSLError) as exc:
            raise queens.QueensError(2, f"cannot load CA bundle: {exc}") from exc
        self._opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=self.ctx))
        self._presence_msg_ids: dict[str, str] = {}
        self._presence_lock = threading.Lock()
        self._bot_user: dict | None = None

    def _me(self) -> tuple[str, str]:
        """Return cached `(bot_user_id, bot_username)` from Discord `/users/@me`."""
        with self._presence_lock:
            if self._bot_user is not None:
                return self._bot_user.get("id", ""), self._bot_user.get("username", "")
        data = self._discord_request("GET", "/users/@me")
        info = {
            "id": str(data.get("id") or "").strip() if isinstance(data, dict) else "",
            "username": str(data.get("username") or "").strip() if isinstance(data, dict) else "",
        }
        with self._presence_lock:
            self._bot_user = info
        return info["id"], info["username"]

    def refresh_token(self, failed_token: str | None = None) -> bool:
        from thebees import queens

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
        from thebees import queens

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

    def _fetch_channel_messages(self, channel_id: str, *, after: int = 0, limit: int = 100) -> list[dict]:
        params: dict[str, object] = {"limit": max(1, min(limit, 100))}
        if after > 0:
            params["after"] = str(after)
        query = urllib.parse.urlencode(params)
        data = self._discord_request("GET", f"/channels/{channel_id}/messages?{query}")
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def _scan_presence(self, *, own_bot_id: str = "") -> tuple[dict[str, dict], dict[str, str]]:
        """Return `(active_queens_by_id, own_latest_msg_id_by_queen_id)` from the presence channel."""
        raw_msgs = self._fetch_channel_messages(self.presence_channel_id, limit=100)
        now = time.time()
        latest_all: dict[str, tuple[float, str, dict]] = {}
        latest_own: dict[str, tuple[float, str]] = {}
        for item in raw_msgs:
            parsed = _parse_discord_queen(item, self.ttl)
            if parsed is None:
                continue
            msg_id, author_id, rec, epoch = parsed
            qid = rec["queen_id"]
            prev = latest_all.get(qid)
            if prev is None or epoch > prev[0]:
                latest_all[qid] = (epoch, msg_id, rec)
            if msg_id and (not own_bot_id or author_id == own_bot_id):
                prev_own = latest_own.get(qid)
                if prev_own is None or epoch > prev_own[0]:
                    latest_own[qid] = (epoch, msg_id)
        active: dict[str, dict] = {}
        msg_ids = {qid: mid for qid, (_, mid) in latest_own.items()}
        for qid, (epoch, _, rec) in latest_all.items():
            if now - epoch <= self.ttl:
                active[qid] = rec
        if own_bot_id:
            with self._presence_lock:
                self._presence_msg_ids.update(msg_ids)
        return active, msg_ids

    def _put_queen(self, queen_id: str, payload: dict) -> dict:
        bot_id, bot_name = self._me()
        owner = bot_name or str(payload.get("owner") or _owner_from_queen_id(queen_id))
        embed, fp8, png = _build_presence_embed(queen_id, owner, payload)
        with self._presence_lock:
            existing_id = self._presence_msg_ids.get(queen_id)
        if not existing_id:
            _, msg_ids = self._scan_presence(own_bot_id=bot_id)
            existing_id = msg_ids.get(queen_id)

        resp = None
        if existing_id:
            # Edit in place (preserves channel quietness on heartbeats)
            patch_embed = {k: v for k, v in embed.items() if k != "thumbnail"}
            try:
                resp = self._discord_request(
                    "PATCH",
                    f"/channels/{self.presence_channel_id}/messages/{existing_id}",
                    json_body={"embeds": [patch_embed]},
                )
            except Exception as exc:
                from thebees import queens

                if isinstance(exc, queens.QueensError) and exc.status in (403, 404):
                    existing_id = None
                else:
                    raise

        if not existing_id:
            body_bytes, ctype = _encode_multipart({"embeds": [embed]}, f"fp-{fp8}.png", png)
            resp = self._discord_request(
                "POST",
                f"/channels/{self.presence_channel_id}/messages",
                raw_body=body_bytes,
                content_type=ctype,
            )
            if isinstance(resp, dict) and isinstance(resp.get("id"), str):
                with self._presence_lock:
                    self._presence_msg_ids[queen_id] = resp["id"]

        updated_at = (
            str(resp.get("edited_timestamp") or resp.get("timestamp") or "")
            if isinstance(resp, dict)
            else ""
        ) or datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        repos = [str(r) for r in (payload.get("repos") or [])]
        return {
            "queen_id": queen_id,
            "owner": owner,
            "repos": repos,
            "rooms": [f"repo:{r}" for r in repos],
            "env": str(payload.get("env") or ""),
            "branch": str(payload.get("branch") or ""),
            "status": str(payload.get("status") or "working"),
            "summary": str(payload.get("summary") or ""),
            "touching": [str(t) for t in (payload.get("touching") or [])],
            "harness": str(payload.get("harness") or ""),
            "model": str(payload.get("model") or ""),
            "updated_at": updated_at,
            "last_seen": updated_at,
            "ttl_seconds": self.ttl,
            "fingerprint": fp8,
        }

    def _delete_queen(self, queen_id: str) -> dict:
        from thebees import queens

        bot_id, _ = self._me()
        with self._presence_lock:
            msg_id = self._presence_msg_ids.pop(queen_id, None)
        if not msg_id:
            _, msg_ids = self._scan_presence(own_bot_id=bot_id)
            msg_id = msg_ids.get(queen_id)
        if msg_id:
            try:
                self._discord_request("DELETE", f"/channels/{self.presence_channel_id}/messages/{msg_id}")
            except queens.QueensError as exc:
                if exc.status != 404:
                    raise
            with self._presence_lock:
                self._presence_msg_ids.pop(queen_id, None)
        return {"deleted": True}

    def _list_queens(self, query: dict[str, list[str]]) -> dict:
        active, _ = self._scan_presence()
        repo = (query.get("repo") or [""])[0]
        env = (query.get("env") or [""])[0]
        owner = (query.get("owner") or [""])[0]
        status = (query.get("status") or [""])[0]
        out = []
        for rec in active.values():
            if repo and repo not in rec["repos"]:
                continue
            if env and rec["env"] != env:
                continue
            if owner and rec["owner"] != owner:
                continue
            if status and rec["status"] != status:
                continue
            out.append(rec)
        out.sort(key=lambda r: r["queen_id"])
        return {"queens": out}

    def _list_rooms(self) -> dict:
        active, _ = self._scan_presence()
        rooms: dict[str, dict] = {}
        for rec in active.values():
            for rname in rec["rooms"]:
                entry = rooms.setdefault(
                    rname,
                    {"room": rname, "active_queens": 0, "message_count": 0, "last_id": 0, "last_at": ""},
                )
                entry["active_queens"] += 1
        for item in self._fetch_channel_messages(self.channel_id, limit=100):
            msg = _parse_discord_message(item)
            if msg is None or not msg["room"]:
                continue
            entry = rooms.setdefault(
                msg["room"],
                {"room": msg["room"], "active_queens": 0, "message_count": 0, "last_id": 0, "last_at": ""},
            )
            entry["message_count"] += 1
            if msg["id"] > entry["last_id"]:
                entry["last_id"] = msg["id"]
                entry["last_at"] = msg["created_at"]
        ordered = sorted(rooms.values(), key=lambda x: (-x["active_queens"], -x["last_id"], x["room"]))
        return {"rooms": ordered}

    def _post_message(self, room: str, payload: dict) -> dict:
        _, bot_name = self._me()
        frm = str(payload.get("from") or "discord:queen")
        owner = bot_name or _owner_from_queen_id(frm)
        kind = str(payload.get("kind") or "fyi")
        to = [str(x) for x in (payload.get("to") or [])]
        cc = [str(x) for x in (payload.get("cc") or [])]
        topic = str(payload.get("topic") or "")
        refs = {str(k): str(v) for k, v in (payload.get("refs") or {}).items()}
        body = str(payload.get("body") or "")

        embed, fp8, png = _build_message_embed(room, frm, owner, kind, to, cc, topic, refs, body)
        body_bytes, ctype = _encode_multipart({"embeds": [embed]}, f"fp-{fp8}.png", png)
        resp = self._discord_request(
            "POST",
            f"/channels/{self.channel_id}/messages",
            raw_body=body_bytes,
            content_type=ctype,
        )
        raw_id = resp.get("id") if isinstance(resp, dict) else None
        msg_id = int(raw_id) if isinstance(raw_id, str) and raw_id.isdigit() else 0
        created_at = (
            str(resp.get("timestamp") or "") if isinstance(resp, dict) else ""
        ) or datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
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
            "fingerprint": fp8,
            "fingerprint_ok": True,
            "created_at": created_at,
        }

    def _list_messages(self, room: str, query: dict[str, list[str]]) -> dict:
        after = 0
        if "after" in query and query["after"]:
            with contextlib.suppress(ValueError):
                after = max(0, int(query["after"][0]))
        limit = 50
        if "limit" in query and query["limit"]:
            with contextlib.suppress(ValueError):
                limit = max(1, min(int(query["limit"][0]), 100))
        to_filter = (query.get("to") or [""])[0]

        raw_msgs = self._fetch_channel_messages(self.channel_id, after=after, limit=100)
        matched = []
        for item in raw_msgs:
            msg = _parse_discord_message(item)
            if msg is None or msg["room"] != room:
                continue
            if msg["id"] <= after:
                continue
            if to_filter and msg["to"] and to_filter not in msg["to"] and to_filter not in msg["cc"]:
                continue
            matched.append(msg)
        matched.sort(key=lambda m: m["id"])
        if after == 0 and len(matched) > limit:
            matched = matched[-limit:]
        elif len(matched) > limit:
            matched = matched[:limit]
        return {"messages": matched}

    def call(self, method: str, path: str, data: dict | None = None) -> dict | None:
        from thebees import queens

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
                return self._list_messages(room, query)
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
            batch = self._list_messages(room, query)["messages"]
            for msg in batch:
                if msg["id"] > cursor:
                    cursor = msg["id"]
                yield msg
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(self.poll_interval, remaining))
