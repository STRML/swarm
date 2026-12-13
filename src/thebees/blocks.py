"""Recognize fatal seat errors and persist recovery state for the affected seat or pool."""
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
import errno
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
from urllib.parse import quote, unquote

from thebees.store import account_state_root, account_state_roots

INITIAL_DELAY = 15 * 60
MAX_DELAY = 2 * 60 * 60
CODEX_BILLING_DELAY = 5 * 60
CODEX_BILLING_MAX_DELAY = 15 * 60
ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")
LIMIT = re.compile(r"\blimits?\b", re.I)
RESET = re.compile(r"\b(?:reset(?:s|ting)?|try again|retry|available again|window)\b", re.I)
SIGNALS = {
    "billing": re.compile(
        r"\b(?:out of credits|insufficient (?:ai |api )?credits?|credits? (?:balance is too low|exhausted)|"
        r"add credits to continue|(?:top up|recharge) your balance|balance cannot cover|insufficient_quota|"
        r"payment required|billing (?:is disabled|hard limit (?:reached|exceeded)))\b|"
        r"(?:^|\b(?:http|status(?: code)?|api error|error)\s*[:=]?\s*)402\b",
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
        case "turn.failed":
            return error_message(event.get("error"))
        case "task_complete":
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


def agy_error(event):
    return error_message(event.get("error")) if event.get("status") == "ERROR" else None


ERROR_READERS = {"codex": codex_error, "claude": claude_error, "omp": omp_error, "agy": agy_error}
PROGRESS_EVENTS = {
    "codex": ("item.started", "item.updated", "item.completed", "turn.started", "turn.completed"),
    "claude": ("assistant", "user", "stream_event", "result"),
    "omp": ("message_update", "tool_execution_start", "tool_execution_update", "tool_execution_end", "turn_end"),
    "agy": (),
}


def structured_errors(kind, stdout):
    """Extract messages from harness error records since the most recent progress."""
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
        elif event.get("type") in PROGRESS_EVENTS[kind]:
            reasons.clear()
    return tuple(reasons)


def fatal_reason(reason):
    if LIMIT.search(reason) and RESET.search(reason):
        return None
    for code, pattern in SIGNALS.items():
        if pattern.search(reason):
            return Fatal(code, reason)
    return None


def classify(kind, returncode, stdout, stderr):
    if returncode <= 0 or returncode == 124:
        return None
    reasons = structured_errors(kind, stdout)
    return fatal_reason(reasons[-1]) if reasons else None


@dataclass(frozen=True)
class Key:
    scope: str
    name: str
    partition: str = ""

    @property
    def filename(self):
        name = path_component(self.name)
        partition = f"~{path_component(self.partition)}" if self.partition or self.scope == "plan" else ""
        return f"{self.scope}-{name}{partition}.json"

    @property
    def path(self):
        return Path(account_state_root()) / "blocked" / self.filename

    @property
    def paths(self):
        return tuple(Path(root) / "blocked" / self.filename for root in account_state_roots())

    @property
    def description(self):
        if self.scope == "plan":
            return f"seat {self.name} model {self.partition or '(default)'}"
        return f"{self.scope} {self.name}"


def path_component(value):
    return quote(value, safe="").replace("~", "%7E")


def plan_keys(seat):
    prefix = f"plan-{path_component(seat)}~"
    found = {}
    for state_dir in account_state_roots():
        root = Path(state_dir) / "blocked"
        try:
            paths = list(root.glob(f"{prefix}*.json"))
        except OSError:
            continue
        for path in paths:
            key = Key("plan", seat, unquote(path.stem[len(prefix):]))
            found.setdefault(key, None)
    return tuple(found)


@dataclass(frozen=True)
class Mark:
    code: str
    reason: str
    created_at: float
    next_probe_at: float
    delay: float

    @classmethod
    def new(cls, fatal, *, default=INITIAL_DELAY, cap=MAX_DELAY):
        now = time.time()
        delay = initial_delay(default, cap)
        return cls(fatal.code, fatal.reason, now, now + delay, delay)

    def overdue(self):
        return time.time() > self.next_probe_at + self.delay

    def after_failure(self, fatal=None, *, cap=MAX_DELAY):
        delay = min(self.delay * (2 if fatal else 1), cap)
        reason = fatal.reason if fatal and fatal.code == self.code else self.reason
        now = time.time()
        return replace(self, created_at=now if fatal else self.created_at, next_probe_at=now + delay, delay=delay, reason=reason)

    def valid(self, now, mtime):
        return (
            self.code in SIGNALS and isinstance(self.reason, str) and bool(self.reason)
            and all(type(value) in (int, float) and math.isfinite(value)
                    for value in (self.created_at, self.next_probe_at, self.delay))
            and 0 < self.created_at <= now and mtime <= now
            and self.created_at < self.next_probe_at <= now + MAX_DELAY
            and 0 < self.delay <= MAX_DELAY
        )


def initial_delay(default, cap):
    try:
        seconds = float(os.environ.get("THEBEES_BLOCK_PROBE_SECS", default))
    except ValueError:
        return default
    return min(seconds, cap) if math.isfinite(seconds) and seconds > 0 else default


@lru_cache(maxsize=128)
def warn_bad_mark(path):
    print(f"thebees: ignoring invalid or unreadable block mark {path}", file=sys.stderr)


def _read_path(path):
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


def read(key):
    marks = [mark for path in key.paths if (mark := _read_path(path)) is not None]
    if not marks:
        return None
    return max(marks, key=lambda mark: (mark.created_at, mark.next_probe_at))


def active(keys, *, newer_than=0):
    return tuple(
        (key, mark) for key in keys
        if (mark := read(key)) and mark.created_at >= newer_than and not mark.overdue()
    )


def find(keys):
    return max(active(keys), key=lambda item: item[1].next_probe_at, default=None)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def write(key, mark):
    write_json(key.path, asdict(mark))


def recovery_path(key):
    return Path(account_state_root()) / ".headroom" / "codex-recovery" / key.path.name


def codex_recovered_at(key):
    best = 0
    for state_dir in account_state_roots():
        path = Path(state_dir) / ".headroom" / "codex-recovery" / key.path.name
        try:
            with path.open() as stream:
                stamp = float(json.load(stream))
                if math.isfinite(stamp) and stamp > best:
                    best = stamp
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            continue
    return best


SKIP_LEGACY_ERRNOS = (
    errno.ENOENT, errno.ENOTDIR, errno.EISDIR, errno.EACCES, errno.EROFS, errno.EPERM, errno.ELOOP,
)
UNLOCKABLE_LEGACY_ERRNOS = (errno.EACCES, errno.EROFS, errno.EPERM)


def _legacy_mark_exists(path):
    """Whether a legacy block mark exists, treating an unreadable parent as existing so the lock fails closed."""
    try:
        os.lstat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


@contextmanager
def locked(key, purpose="mark", *, blocking=True):
    """Retry locks let other workers update or clear the mark during a turn.

    Every store holding this mark is locked, in `(st_dev, st_ino)` order, so a legacy worker
    still renewing a pre-upgrade mark cannot race a removal that unlinks both copies."""
    opened = {}
    locked = []
    try:
        for idx, path in enumerate(key.paths):
            lock_path = path.with_suffix(f".{purpose}.lock")
            if idx == 0:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            except OSError as exc:
                if idx > 0 and exc.errno in SKIP_LEGACY_ERRNOS:
                    if exc.errno in UNLOCKABLE_LEGACY_ERRNOS and _legacy_mark_exists(path):
                        raise
                    continue
                raise
            try:
                stat = os.fstat(fd)
            except OSError:
                os.close(fd)
                if idx > 0:
                    continue
                raise
            inode = (stat.st_dev, stat.st_ino)
            if inode in opened:
                os.close(fd)
            else:
                opened[inode] = fd
        acquired = True
        for inode in sorted(opened):
            fd = opened[inode]
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                for held in reversed(locked):
                    fd_held = opened.pop(held)
                    with suppress(OSError):
                        fcntl.flock(fd_held, fcntl.LOCK_UN)
                    with suppress(OSError):
                        os.close(fd_held)
                locked.clear()
                acquired = False
                break
            locked.append(inode)
        try:
            yield acquired
        finally:
            for inode in reversed(locked):
                with suppress(OSError):
                    fcntl.flock(opened[inode], fcntl.LOCK_UN)
    finally:
        for fd in opened.values():
            with suppress(OSError):
                os.close(fd)


def record(key, mark, *, replace_before=0, retry_fatal=None, cap=MAX_DELAY):
    with locked(key):
        previous = read(key)
        if previous and previous.created_at >= replace_before and not previous.overdue():
            if retry_fatal is None:
                return previous
            mark = previous.after_failure(retry_fatal, cap=cap)
        write(key, mark)
        return mark


def remove(key, *, expected=None, recovered_at=None):
    with locked(key):
        mark = read(key)
        if expected is not None and mark != expected:
            return False
        if recovered_at is not None:
            with suppress(OSError):
                write_json(recovery_path(key), max(recovered_at, codex_recovered_at(key)))
        if mark is None:
            return False
        removed = False
        for path in key.paths:
            try:
                path.unlink()
                removed = True
            except FileNotFoundError:
                continue
            except OSError as exc:
                if path != key.path and exc.errno in SKIP_LEGACY_ERRNOS:
                    continue
                raise
        return removed


def renew(key, expected, updated):
    with locked(key):
        if read(key) != expected:
            return False
        write(key, updated)
        return True
