"""Recognize fatal seat errors and persist recovery state for the affected seat or pool."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import fcntl
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.parse import quote

from swarm.store import state_root

INITIAL_DELAY = 15 * 60
MAX_DELAY = 2 * 60 * 60
TAIL_LINES = 8
ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")
LIMIT = re.compile(r"\b(?:usage|rate|message|request)[ -]limit\b", re.I)
RESET = re.compile(r"\b(?:reset(?:s|ting)?|try again|retry|available again)\b.{0,48}\d", re.I)
SIGNALS = {
    "billing": re.compile(
        r"\b(?:out of credits|insufficient credits|credits? (?:balance is too low|exhausted)|"
        r"add credits to continue|payment required|billing (?:is disabled|hard limit (?:reached|exceeded)))\b",
        re.I,
    ),
    "plan": re.compile(
        r"\b(?:(?:plan|subscription) (?:does not include|does not support|doesn.t include|is disabled)|"
        r"(?:not (?:available|included|supported)|unavailable) (?:on|in|with) (?:your |the )"
        r"(?:current )?(?:subscription|plan)|upgrade your (?:plan|subscription) to (?:continue|use))\b",
        re.I,
    ),
    "auth": re.compile(
        r"\b(?:not logged in|please (?:run /login|log in|sign in)|authentication (?:failed|required)|"
        r"invalid (?:api key|access token|credentials)|(?:access|oauth) token (?:has )?expired|"
        r"401\s+unauthorized)\b|(?:^|\b(?:http|status(?: code)?|api error|error)\s*[:=]?\s*)401\b",
        re.I,
    ),
}


@dataclass(frozen=True)
class Fatal:
    code: str
    reason: str


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def error_message(value):
    text = value if isinstance(value, str) else object_or_empty(value).get("message")
    return ANSI_COLOR.sub("", text).strip() if isinstance(text, str) else ""


def codex_error(event):
    match event.get("type"):
        case "error":
            return error_message(event.get("message"))
        case "turn.failed" | "task_complete":
            return error_message(event["error"]) if "error" in event else None
        case "event_msg":
            payload = object_or_empty(event.get("payload"))
            if payload.get("type") == "task_complete" and "error" in payload:
                return error_message(payload["error"])
    return None


def claude_error(event):
    if event.get("type") != "result" or event.get("is_error") is not True:
        return None
    errors = event.get("errors")
    if isinstance(errors, list):
        details = "\n".join(filter(None, map(error_message, errors)))
        if details:
            return details
    return error_message(event.get("result"))


def omp_error(event):
    message = object_or_empty(event.get("message"))
    if event.get("type") == "turn_end" and message.get("role") == "assistant" and message.get("stopReason") == "error":
        return error_message(message.get("errorMessage"))
    return None


ERROR_READERS = {"codex": codex_error, "claude": claude_error, "omp": omp_error}


def structured_errors(kind, stdout):
    """Extract messages only from the harness's error events, preserving event order."""
    reader = ERROR_READERS.get(kind)
    if reader is None:
        return ()
    reasons = []
    for line in (stdout or "").splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        message = reader(event)
        if message is not None:
            reasons.append(message)
    return tuple(reasons)


def fatal_reason(reason):
    if LIMIT.search(reason) and RESET.search(reason):
        return None
    for code, pattern in SIGNALS.items():
        if pattern.search(reason):
            return Fatal(code, reason)
    return None


def classify(kind, returncode, stdout, stderr):
    if not returncode:
        return None
    reasons = structured_errors(kind, stdout)
    if not reasons and returncode > 0 and returncode not in (124, 127) and kind in ERROR_READERS:
        tail = ANSI_COLOR.sub("", stderr or "").splitlines()[-TAIL_LINES:]
        reasons = tuple(line.strip() for line in tail if not line.lstrip().startswith(("{", "[")))
    return next((fatal for reason in reversed(reasons) if (fatal := fatal_reason(reason))), None)


@dataclass(frozen=True)
class Key:
    scope: str
    name: str

    @property
    def path(self):
        name = quote(self.name, safe="")
        return Path(state_root()) / "blocked" / f"{self.scope}-{name}.json"


def keys_for(seat, pool):
    return Key("seat", seat), Key("pool", pool)


@dataclass(frozen=True)
class Mark:
    code: str
    reason: str
    created_at: float
    next_probe_at: float
    delay: float

    @classmethod
    def new(cls, fatal):
        now = time.time()
        delay = initial_delay()
        return cls(fatal.code, fatal.reason, now, now + delay, delay)

    def overdue(self):
        return time.time() > self.next_probe_at + self.delay

    def after_failed_probe(self):
        delay = min(self.delay * 2, MAX_DELAY)
        return replace(self, next_probe_at=time.time() + delay, delay=delay)

    def valid(self, now, mtime):
        return (
            self.code in SIGNALS and isinstance(self.reason, str) and bool(self.reason)
            and all(type(value) in (int, float) and math.isfinite(value)
                    for value in (self.created_at, self.next_probe_at, self.delay))
            and 0 < self.created_at <= now and mtime <= now
            and self.created_at < self.next_probe_at <= now + MAX_DELAY
            and 0 < self.delay <= MAX_DELAY
        )


def initial_delay():
    try:
        seconds = float(os.environ.get("SWARM_BLOCK_PROBE_SECS", INITIAL_DELAY))
    except ValueError:
        return INITIAL_DELAY
    return min(seconds, MAX_DELAY) if math.isfinite(seconds) and seconds > 0 else INITIAL_DELAY


@lru_cache(maxsize=128)
def warn_bad_mark(path):
    print(f"swarm: ignoring invalid or unreadable block mark {path}", file=sys.stderr)


def read(key):
    path = key.path
    try:
        with path.open(encoding="utf-8") as stream:
            mtime = os.fstat(stream.fileno()).st_mtime
            mark = Mark(**json.load(stream))
        if mark.valid(time.time(), mtime):
            return mark
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        pass
    warn_bad_mark(path)
    return None


def find(seat, pool):
    return next(((key, mark) for key in keys_for(seat, pool) if (mark := read(key))), None)


def write(key, mark):
    path = key.path
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(asdict(mark), stream)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


@contextmanager
def locked(key, purpose="mark", *, blocking=True):
    """Probes use a separate lock so turns and manual unblock can update a mark during the probe."""
    path = key.path
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path.with_suffix(f".{purpose}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def record(key, fatal):
    with locked(key):
        mark = read(key)
        if mark is None:
            mark = Mark.new(fatal)
            write(key, mark)
    return mark


def remove(key, *, expected=None):
    with locked(key):
        mark = read(key)
        if mark is None or (expected is not None and mark != expected):
            return False
        key.path.unlink()
        return True


def reschedule(key, expected, fatal=None):
    with locked(key):
        if read(key) != expected:
            return
        updated = expected.after_failed_probe()
        if fatal is not None and expected.code == fatal.code:
            updated = replace(updated, reason=fatal.reason)
        write(key, updated)
