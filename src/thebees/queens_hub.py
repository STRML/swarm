"""Queens — lightweight hosted coordinator-to-coordinator agent mesh hub.

Optional dependency group: ``pip install 'thebees[hub]'`` (FastAPI, Uvicorn, HTTPX).

Direct ASGI entrypoint for container / Kubernetes deployments:
    uvicorn thebees.queens_hub:app --host 0.0.0.0 --port 8000

Or via the CLI:
    thebees queens serve --host 127.0.0.1 --port 8000 --dev-owner you@localhost
"""

from __future__ import annotations

import asyncio
import base64
import collections
import dataclasses
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import time
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Deque, Dict, List, Literal, Optional, Set
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.background import BackgroundTask

QUEEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}:[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
ROOM_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$")
REF_KEY_RE = re.compile(r"^[a-zA-Z0-9._-]{1,32}$")
# Reject path-traversal segments and ambiguous percent/control/whitespace in room names.
BAD_ROOM_SEGMENTS = ("..", ".")
MAX_REQUEST = 64 * 1024  # hard HTTP body cap (bytes), enforced in ASGI middleware
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

Status = Literal["working", "waiting", "blocked", "done"]
Kind = Literal["fyi", "question", "handoff", "lock", "verdict"]
Verifier = Callable[[str], Awaitable[Optional[str]]]


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    val = int(raw.strip())
    if val < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {val}")
    return val


@dataclasses.dataclass
class Settings:
    """Hub configuration. All fields default to safe, fail-closed values."""

    # Comma-separated allowed email domains (empty = allow any valid email domain).
    allowed_domains: str = dataclasses.field(
        default_factory=lambda: os.environ.get("QUEENS_ALLOWED_DOMAINS", "")
    )
    # Trust X-Forwarded-Client-Cert header (enable ONLY behind an mTLS reverse proxy
    # such as Istio/Envoy that strips client-supplied XFCC headers).
    trust_xfcc: bool = dataclasses.field(
        default_factory=lambda: _env_bool("QUEENS_TRUST_XFCC", False)
    )
    # Optional HTTP endpoint that verifies `Authorization: Bearer <token>` and
    # returns 200 {"email": "user@example.com"} (or "owner" / "user_id").
    auth_verify_url: str = dataclasses.field(
        default_factory=lambda: os.environ.get("QUEENS_AUTH_VERIFY_URL", "")
    )
    queen_ttl: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_QUEEN_TTL", 300)
    )
    room_maxlen: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_ROOM_MAXLEN", 500)
    )
    body_max_bytes: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_BODY_MAX_BYTES", 8192)
    )
    max_rooms: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_MAX_ROOMS", 500)
    )
    max_queens: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_MAX_QUEENS", 500)
    )
    max_sse_per_owner: int = dataclasses.field(
        default_factory=lambda: _env_int("QUEENS_MAX_SSE_PER_OWNER", 20)
    )
    sse_keepalive: float = 15.0
    token_cache_ttl: float = dataclasses.field(
        default_factory=lambda: float(os.environ.get("QUEENS_AUTH_VERIFY_TTL", "300"))
    )
    verify_timeout: float = dataclasses.field(
        default_factory=lambda: float(os.environ.get("QUEENS_AUTH_VERIFY_TIMEOUT", "5"))
    )
    # Explicit local-dev bypass: never active unless BOTH allow_dev_auth=True AND dev_owner is set.
    allow_dev_auth: bool = dataclasses.field(
        default_factory=lambda: _env_bool("QUEENS_ALLOW_DEV_AUTH", False)
    )
    dev_owner: str = dataclasses.field(
        default_factory=lambda: os.environ.get("QUEENS_DEV_OWNER", "")
    )

    @property
    def domains(self) -> Set[str]:
        return {d.strip().lower() for d in self.allowed_domains.split(",") if d.strip()}


# ---------------------------------------------------------------- schemas


class QueenIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repos: List[str] = Field(default_factory=list, max_length=20)
    branch: str = Field(default="", max_length=120)
    env: str = Field(default="", max_length=64)
    summary: str = Field(default="", max_length=500)
    touching: List[str] = Field(default_factory=list, max_length=50)
    status: Status = "working"
    harness: str = Field(default="", max_length=32)
    model: str = Field(default="", max_length=64)

    @field_validator("repos", "touching")
    @classmethod
    def _cap_items(cls, xs: List[str]) -> List[str]:
        for x in xs:
            if len(x) > 200:
                raise ValueError("item too long")
        return xs


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: str = Field(alias="from", min_length=1, max_length=129)
    to: List[str] = Field(default_factory=list, max_length=20)
    cc: List[str] = Field(default_factory=list, max_length=20)
    kind: Kind = "fyi"
    topic: str = Field(default="", max_length=120)
    body: str = Field(min_length=1)
    refs: Dict[str, str] = Field(default_factory=dict)

    @field_validator("to", "cc")
    @classmethod
    def _cap_targets(cls, xs: List[str]) -> List[str]:
        for x in xs:
            if not x or len(x) > 129:
                raise ValueError("invalid target")
        return xs

    @field_validator("refs")
    @classmethod
    def _cap_refs(cls, d: Dict[str, str]) -> Dict[str, str]:
        if len(d) > 20:
            raise ValueError("too many refs")
        for k, v in d.items():
            if not REF_KEY_RE.match(k) or len(v) > 200:
                raise ValueError("invalid ref")
        return d


# ---------------------------------------------------------------- hub state


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _public(q: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in q.items() if not k.startswith("_")}


class Room:
    def __init__(self, maxlen: int) -> None:
        self.messages: Deque[Dict[str, Any]] = collections.deque(maxlen=maxlen)
        self.next_id: int = 1
        self.cond: asyncio.Condition = asyncio.Condition()


class Hub:
    def __init__(self, settings: Settings, clock: Callable[[], float] = time.time) -> None:
        self.s = settings
        self.clock = clock
        self.queens: Dict[str, Dict[str, Any]] = {}
        self.rooms: Dict[str, Room] = {}
        self.streams_by_owner: Dict[str, int] = collections.Counter()

    def sweep(self) -> None:
        now = self.clock()
        expired = [qid for qid, v in self.queens.items() if now - v["_seen"] > self.s.queen_ttl]
        for qid in expired:
            del self.queens[qid]

    def put_queen(self, qid: str, owner: str, data: QueenIn) -> Dict[str, Any]:
        self.sweep()
        cur = self.queens.get(qid)
        if cur is not None and cur["owner"] != owner:
            raise HTTPException(403, "queen belongs to another owner")
        if cur is None and len(self.queens) >= self.s.max_queens:
            raise HTTPException(429, "hub queen limit reached")
        now = self.clock()
        rec = {
            "queen_id": qid,
            "owner": owner,
            "repos": data.repos,
            "rooms": [f"repo:{r}" for r in data.repos],
            "branch": data.branch,
            "env": data.env,
            "summary": data.summary,
            "touching": data.touching,
            "status": data.status,
            "harness": data.harness,
            "model": data.model,
            "joined_at": cur["joined_at"] if cur else _iso(now),
            "updated_at": _iso(now),
            "_seen": now,
        }
        self.queens[qid] = rec
        return rec

    def delete_queen(self, qid: str, owner: str) -> None:
        self.sweep()
        cur = self.queens.get(qid)
        if cur is None:
            raise HTTPException(404, "queen not found")
        if cur["owner"] != owner:
            raise HTTPException(403, "queen belongs to another owner")
        del self.queens[qid]

    def list_queens(
        self,
        repo: Optional[str] = None,
        env: Optional[str] = None,
        owner: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        self.sweep()
        out = []
        for q in self.queens.values():
            if repo and repo not in q["repos"]:
                continue
            if env and q["env"] != env:
                continue
            if owner and q["owner"] != owner.lower():
                continue
            if status and q["status"] != status:
                continue
            out.append(_public(q))
        out.sort(key=lambda x: x["queen_id"])
        return out

    def list_rooms(self) -> List[Dict[str, Any]]:
        self.sweep()
        counts: Dict[str, int] = collections.Counter()
        for q in self.queens.values():
            for repo in q["repos"]:
                counts[f"repo:{repo}"] += 1
        names = set(self.rooms) | set(counts)
        out = []
        for name in sorted(names):
            r = self.rooms.get(name)
            out.append({
                "room": name,
                "queens": counts.get(name, 0),
                "messages": len(r.messages) if r else 0,
                "last_id": (r.next_id - 1) if r else 0,
            })
        return out

    def _room(self, name: str, *, create: bool) -> Optional[Room]:
        r = self.rooms.get(name)
        if r is not None or not create:
            return r
        if len(self.rooms) >= self.s.max_rooms:
            raise HTTPException(429, "hub room limit reached")
        r = Room(self.s.room_maxlen)
        self.rooms[name] = r
        return r

    async def post(self, room: str, owner: str, msg: MessageIn) -> Dict[str, Any]:
        if len(msg.body.encode("utf-8")) > self.s.body_max_bytes:
            raise HTTPException(413, f"body exceeds {self.s.body_max_bytes} bytes")
        r = self._room(room, create=True)
        assert r is not None
        now = self.clock()
        sender_queen = self.queens.get(msg.from_)
        if sender_queen is not None and sender_queen["owner"] == owner:
            sender_queen["_seen"] = now
            sender_queen["updated_at"] = _iso(now)
        rec = {
            "id": r.next_id,
            "room": room,
            "ts": _iso(now),
            "from": msg.from_,
            "owner": owner,
            "to": msg.to,
            "cc": msg.cc,
            "kind": msg.kind,
            "topic": msg.topic,
            "body": msg.body,
            "refs": msg.refs,
        }
        r.next_id += 1
        r.messages.append(rec)
        async with r.cond:
            r.cond.notify_all()
        return rec

    @staticmethod
    def _matches(rec: Dict[str, Any], to: Optional[str]) -> bool:
        if not to:
            return True
        if not rec["to"] and not rec["cc"]:
            return True  # broadcast
        return to in rec["to"] or to in rec["cc"]

    def messages(self, room: str, after: int, to: Optional[str], limit: int) -> List[Dict[str, Any]]:
        r = self._room(room, create=False)
        if r is None:
            return []
        out = [m for m in r.messages if m["id"] > after and self._matches(m, to)]
        return out[:limit]

    def acquire_stream(self, owner: str) -> Callable[[], None]:
        """Reserve an SSE slot; returns an idempotent release callback."""
        if self.streams_by_owner[owner] >= self.s.max_sse_per_owner:
            raise HTTPException(429, "too many open streams")
        self.streams_by_owner[owner] += 1
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            self.streams_by_owner[owner] = max(0, self.streams_by_owner[owner] - 1)
            if self.streams_by_owner[owner] == 0:
                self.streams_by_owner.pop(owner, None)

        return release

    async def stream(
        self,
        room: str,
        after: int,
        to: Optional[str],
        limit: Optional[int],
        release: Callable[[], None],
    ):
        r = self._room(room, create=True)
        assert r is not None
        cursor = after
        sent = 0
        try:
            yield ": connected\n\n"
            while True:
                batch = [m for m in r.messages if m["id"] > cursor and self._matches(m, to)]
                for m in batch:
                    cursor = m["id"]
                    yield f"id: {m['id']}\nevent: message\ndata: {json.dumps(m, separators=(',', ':'))}\n\n"
                    sent += 1
                    if limit is not None and sent >= limit:
                        return
                try:
                    async with r.cond:
                        await asyncio.wait_for(
                            r.cond.wait_for(lambda: r.next_id - 1 > cursor),
                            timeout=self.s.sse_keepalive,
                        )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            release()


# ---------------------------------------------------------------- auth


def _xfcc_subjects(xfcc: str) -> List[str]:
    return [s for s in re.findall(r'Subject="([^"]*)"', xfcc) if s]


def parse_xfcc_email(xfcc: str) -> Optional[str]:
    """Extract CN email from a single-subject Istio/Envoy XFCC header.

    Fail closed on multiple non-empty subjects or backslash escapes.
    """
    subjects = _xfcc_subjects(xfcc)
    if len(subjects) == 1 and "\\" not in subjects[0]:
        cn = re.search(r"(?:^|,)CN=([^\s,]+@[^\s,]+)", subjects[0])
        if cn:
            return cn.group(1).lower()
    return None


def username(email: str) -> str:
    return email.split("@", 1)[0].lower()


def _valid_email(value: str) -> bool:
    if "@" not in value or any(c.isspace() for c in value):
        return False
    local, domain = value.split("@", 1)
    return bool(local) and bool(domain) and "@" not in domain


class BearerVerifier:
    """Verify Bearer tokens against an upstream auth endpoint, caching positive hits."""

    def __init__(self, url: str, ttl: float = 300.0, timeout: float = 5.0, max_entries: int = 1024) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"invalid auth_verify_url: {url!r}")
        self.url = url
        self.ttl = ttl
        self.max_entries = max_entries
        self.cache: Dict[str, tuple[str, float]] = {}
        self.client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    async def __call__(self, token: str) -> Optional[str]:
        if not token:
            return None
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.monotonic()
        hit = self.cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
        owner = await self._lookup(token)
        if owner:
            if len(self.cache) >= self.max_entries:
                self.cache.clear()
            self.cache[key] = (owner, now + self.ttl)
        else:
            self.cache.pop(key, None)
        return owner

    async def _lookup(self, token: str) -> Optional[str]:
        try:
            r = await self.client.get(self.url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            return None
        if r.status_code != 200:
            return None
        try:
            data = r.json()
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        for k in ("email", "owner", "user_id"):
            v = data.get(k)
            if isinstance(v, str) and _valid_email(v):
                return v.lower()
        return None


async def require_owner(request: Request) -> str:
    s: Settings = request.app.state.settings
    owner = await _authenticate(request)
    if not _valid_email(owner):
        raise HTTPException(401, "Invalid identity")
    domain = owner.rsplit("@", 1)[1].lower()
    if s.domains and domain not in s.domains:
        raise HTTPException(403, f"domain {domain!r} not allowed")
    return owner


async def _authenticate(request: Request) -> str:
    s: Settings = request.app.state.settings
    xfcc = request.headers.get("x-forwarded-client-cert") if s.trust_xfcc else None
    if xfcc and _xfcc_subjects(xfcc):
        email = parse_xfcc_email(xfcc)
        if not email:
            raise HTTPException(401, "Invalid certificate")
        return email
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and request.app.state.verifier:
        owner = await request.app.state.verifier(auth[7:].strip())
        if not owner:
            raise HTTPException(401, "Invalid token")
        return owner
    if xfcc:
        raise HTTPException(401, "Invalid certificate")
    if s.allow_dev_auth and s.dev_owner:
        return s.dev_owner.lower()
    raise HTTPException(401, "Authentication required")


def check_queen_id(qid: str, owner: str) -> None:
    if not QUEEN_RE.match(qid):
        raise HTTPException(400, "queen_id must look like <username>:<name>")
    if not hmac.compare_digest(qid.split(":", 1)[0], username(owner)):
        raise HTTPException(403, "queen_id must be scoped under your own username")


def check_room(room: str) -> None:
    if not ROOM_RE.match(room):
        raise HTTPException(400, "invalid room name")
    if any(seg in BAD_ROOM_SEGMENTS for seg in room.split("/")):
        raise HTTPException(400, "invalid room name")


# ---------------------------------------------------------------- app


class TooLarge(Exception):
    pass


class SizeLimit:
    """Pure-ASGI body cap: counts streamed bytes so chunked bodies are limited too."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cl = dict(scope["headers"]).get(b"content-length")
        if cl is not None and not cl.isdigit():
            return await JSONResponse({"detail": "bad content-length"}, status_code=400)(scope, receive, send)
        if cl is not None and int(cl) > MAX_REQUEST:
            return await JSONResponse({"detail": "request too large"}, status_code=413)(scope, receive, send)
        total = 0
        overflowed = False
        replied = False

        async def limited() -> Dict[str, Any]:
            nonlocal total, overflowed
            msg = await receive()
            if msg["type"] == "http.request":
                total += len(msg.get("body", b""))
                if total > MAX_REQUEST:
                    overflowed = True
                    raise TooLarge
            return msg

        async def tracked(msg: Dict[str, Any]) -> None:
            nonlocal replied
            if not overflowed:
                return await send(msg)
            if not replied:
                replied = True
                await JSONResponse({"detail": "request too large"}, status_code=413)(scope, receive, send)

        try:
            await self.app(scope, limited, tracked)
        except TooLarge:
            if not replied:
                await JSONResponse({"detail": "request too large"}, status_code=413)(scope, receive, send)


def create_app(
    settings: Optional[Settings] = None,
    verifier: Optional[Verifier] = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if isinstance(app.state.verifier, BearerVerifier):
            await app.state.verifier.client.aclose()

    app = FastAPI(title="Queens", description="Coordinator-to-coordinator mesh", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.add_middleware(SizeLimit)

    app.state.hub = Hub(settings, clock=clock)
    app.state.verifier = verifier or (
        BearerVerifier(
            settings.auth_verify_url,
            ttl=settings.token_cache_ttl,
            timeout=settings.verify_timeout,
        )
        if settings.auth_verify_url
        else None
    )

    def hub(request: Request) -> Hub:
        return request.app.state.hub

    @app.get("/health")
    async def health(h: Hub = Depends(hub)):
        h.sweep()
        return {
            "status": "healthy",
            "service": "queens",
            "active_queens": len(h.queens),
            "active_rooms": len(h.list_rooms()),
        }

    @app.put("/v1/queens/{queen_id}")
    async def put_queen(queen_id: str, body: QueenIn, owner: str = Depends(require_owner), h: Hub = Depends(hub)):
        check_queen_id(queen_id, owner)
        return _public(h.put_queen(queen_id, owner, body))

    @app.delete("/v1/queens/{queen_id}", status_code=204)
    async def delete_queen(queen_id: str, owner: str = Depends(require_owner), h: Hub = Depends(hub)):
        h.delete_queen(queen_id, owner)

    @app.get("/v1/queens")
    async def list_queens(
        repo: Optional[str] = None,
        env: Optional[str] = None,
        owner_: Optional[str] = Query(None, alias="owner"),
        status: Optional[str] = None,
        _: str = Depends(require_owner),
        h: Hub = Depends(hub),
    ):
        return {"queens": h.list_queens(repo=repo, env=env, owner=owner_, status=status)}

    @app.get("/v1/rooms")
    async def list_rooms(_: str = Depends(require_owner), h: Hub = Depends(hub)):
        return {"rooms": h.list_rooms()}

    @app.post("/v1/rooms/{room:path}/messages", status_code=201)
    async def post_message(room: str, body: MessageIn, owner: str = Depends(require_owner), h: Hub = Depends(hub)):
        check_room(room)
        check_queen_id(body.from_, owner)
        return await h.post(room, owner, body)

    @app.get("/v1/rooms/{room:path}/messages")
    async def get_messages(
        room: str,
        after: int = 0,
        to: Optional[str] = None,
        limit: int = Query(50, ge=1, le=500),
        _: str = Depends(require_owner),
        h: Hub = Depends(hub),
    ):
        check_room(room)
        return {"messages": h.messages(room, after, to, limit)}

    @app.get("/v1/rooms/{room:path}/stream")
    async def stream(
        room: str,
        after: int = 0,
        to: Optional[str] = None,
        limit: Optional[int] = Query(None, ge=1),
        owner: str = Depends(require_owner),
        h: Hub = Depends(hub),
    ):
        check_room(room)
        release = h.acquire_stream(owner)
        return StreamingResponse(
            h.stream(room, after, to, limit, release),
            background=BackgroundTask(release),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/")
    async def board():
        return HTMLResponse(
            BOARD_HTML,
            headers={
                "Content-Security-Policy": (
                    f"default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
                    f"script-src 'sha256-{BOARD_SCRIPT_HASH}'; frame-ancestors 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
            },
        )

    return app


BOARD_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Queens</title>
<style>
body{background:#0d1117;color:#c9d1d9;font:14px/1.4 ui-monospace,monospace;margin:2rem}
h1{font-size:1.2rem}h2{font-size:1rem;color:#58a6ff;margin-top:1.5rem}
.q,.m{border-left:3px solid #30363d;padding:.2rem .8rem;margin:.4rem 0}
.dim{color:#8b949e}
</style></head><body><h1>Queens</h1><div id="queens"></div><h2>Rooms</h2><div id="rooms"></div>
<script>
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!==undefined)e.textContent=x;return e};
async function j(u){const r=await fetch(u,{credentials:"same-origin"});if(!r.ok)throw new Error(u+" "+r.status);return r.json()}
async function tick(){
 try{
  const [{queens},{rooms}]=await Promise.all([j("/v1/queens"),j("/v1/rooms")]);
  const qs=document.getElementById("queens");qs.replaceChildren();
  const byRepo={};
  for(const q of queens)for(const r of (q.repos.length?q.repos:["(no repo)"]))(byRepo[r]??=[]).push(q);
  for(const r of Object.keys(byRepo).sort()){
   qs.append(el("h2",0,r));
   for(const q of byRepo[r]){
    const d=el("div","q");
    d.append(el("b",0,q.queen_id+" "),el("span","dim","["+q.status+"] "+q.owner+" "+q.harness+" "+q.model+" env="+q.env+" branch="+q.branch),
     el("div",0,q.summary),el("div","dim",q.touching.join(", ")));
    qs.append(d);
   }
  }
  const rs=document.getElementById("rooms");rs.replaceChildren();
  for(const r of rooms){
   const d=el("div","m");d.append(el("b",0,r.room),el("span","dim"," queens="+r.queens+" messages="+r.messages));
   if(r.messages){
    try{
     const after=Math.max(0,(r.last_id||0)-5);
     const {messages}=await j("/v1/rooms/"+encodeURIComponent(r.room)+"/messages?after="+after+"&limit=5");
     for(const m of messages)d.append(el("div",0,m.ts+" "+m.from+" ("+m.kind+") "+m.topic+": "+m.body));
    }catch(e){d.append(el("div","dim",String(e)))}
   }
   rs.append(d);
  }
 }catch(e){document.getElementById("queens").textContent=String(e)}
}
tick();setInterval(tick,5000);
</script></body></html>"""

_script = BOARD_HTML.split("<script>")[1].split("</script>")[0]
BOARD_SCRIPT_HASH = base64.b64encode(hashlib.sha256(_script.encode()).digest()).decode()


def run_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    settings: Optional[Settings] = None,
) -> int:
    """Start the Queens hub under Uvicorn."""
    import uvicorn

    cfg = settings or Settings()
    if cfg.allow_dev_auth and cfg.dev_owner and host not in LOOPBACK_HOSTS and not _env_bool("QUEENS_ALLOW_DEV_AUTH", False):
        raise ValueError(
            f"--dev-owner only binds to loopback hosts ({', '.join(sorted(LOOPBACK_HOSTS))}); "
            "set QUEENS_ALLOW_DEV_AUTH=1 to override"
        )
    if not (cfg.trust_xfcc or cfg.auth_verify_url or (cfg.allow_dev_auth and cfg.dev_owner)):
        raise ValueError(
            "no authentication backend configured: pass --trust-xfcc, --auth-verify-url, "
            "or --dev-owner (for local loopback development)"
        )
    uvicorn.run(create_app(cfg), host=host, port=port)
    return 0


app = create_app()
