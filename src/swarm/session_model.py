"""Track an interactive session's active model (Claude Code / Codex) so `swarm board` reflects `/model` switches.

Headless workers already watch their own seat output in `worker.py`. Interactive coordinators and peer sessions
run `swarm` CLI commands as child processes of their harness, so `swarm` can bind the member to its local session
transcript once and read model switches from the transcript tail without hooks, status-line wrappers, or user setup.
"""
import glob
import json
import os
import re
import stat
import subprocess
import sys
from collections import OrderedDict
from dataclasses import dataclass

import redis

from swarm import config as swarm_config
from swarm import store

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
MODEL_MAX_LEN = 128
TAIL_CHUNK_BYTES = 64 * 1024
TAIL_MAX_BYTES = 4 * 1024 * 1024
CACHE_MAX_ENTRIES = 256
MAX_PID_HOPS = 32

CLAUDE_SET_MODEL_RE = re.compile(r"<local-command-stdout>\s*Set model to\s+`([^`]+)`", re.IGNORECASE)
CLAUDE_DEFAULT_WRAP_RE = re.compile(r"^default\s*\((.+)\)$", re.IGNORECASE)
CLAUDE_FAMILY_RE = re.compile(r"^(opus|sonnet|haiku|fable)\s+(\d+(?:[.-]\d+)*)$", re.IGNORECASE)
CLAUDE_FAMILIES = ("opus", "sonnet", "haiku", "fable")

# Maps transcript path -> (st_mtime_ns, st_size, observed_model_or_None).
_TAIL_CACHE = OrderedDict()


@dataclass(frozen=True)
class CallerSession:
    kind: str  # "claude" | "codex"
    session_id: str
    session_dir: str
    session_file: str
    pid: int


def sanitize_model(raw):
    """Return a clean single-line model id, or None for empty, synthetic, or control-char values."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text == "<synthetic>" or len(text) > MODEL_MAX_LEN:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        return None
    return text


def normalize_claude_model(raw):
    """Turn a `/model` stdout display name such as `Opus 5.5` into a model id (`claude-opus-5-5`).

    Exact API model ids (like `claude-opus-5-5`) pass through; bare `default` returns None so the next
    assistant turn's canonical `message.model` wins instead of writing the literal word `default`."""
    text = sanitize_model(raw)
    if not text:
        return None
    if m := CLAUDE_DEFAULT_WRAP_RE.fullmatch(text):
        text = m.group(1).strip()
    if text.lower() == "default":
        return None
    # Drop trailing parenthetical annotations like "(1M context)" or "(with 1M context)".
    stripped = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()
    if stripped:
        text = stripped
    # Drop trailing context bracket suffix such as "[1m]" when normalizing to API model id.
    text = re.sub(r"\[[^\]]+\]$", "", text).strip()
    if not text or text.lower() == "default":
        return None
    if m := CLAUDE_FAMILY_RE.fullmatch(text):
        family, version = m.group(1).lower(), m.group(2).replace(".", "-")
        return f"claude-{family}-{version}"
    lower = text.lower()
    if lower.startswith("claude-") or lower in CLAUDE_FAMILIES:
        return lower
    return sanitize_model(text)


def _iter_lines_reverse(path, max_bytes=TAIL_MAX_BYTES):
    """Yield lines from the end of regular file `path` backwards, reading at most `max_bytes`."""
    try:
        st = os.stat(path)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        return
    pos = st.st_size
    read_total = 0
    carry = b""
    try:
        with open(path, "rb") as f:
            while pos > 0 and read_total < max_bytes:
                step = min(TAIL_CHUNK_BYTES, pos, max_bytes - read_total)
                pos -= step
                f.seek(pos)
                chunk = f.read(step)
                if not chunk:
                    break
                read_total += len(chunk)
                parts = (chunk + carry).split(b"\n")
                carry = parts[0]
                for raw_line in reversed(parts[1:]):
                    if raw_line:
                        yield raw_line.decode("utf-8", errors="replace")
            if pos == 0 and carry:
                yield carry.decode("utf-8", errors="replace")
    except OSError:
        return


def _claude_line_model(line):
    """Extract a model id from one Claude Code transcript JSONL line, or None."""
    has_model = '"model"' in line
    has_set = "Set model to" in line
    if not has_model and not has_set:
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("isSidechain"):
        return None
    kind = obj.get("type")
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    if kind == "assistant" and has_model:
        return sanitize_model(msg.get("model"))
    if kind == "user" and has_set:
        content = msg.get("content")
        if isinstance(content, str):
            m = CLAUDE_SET_MODEL_RE.search(content)
            if m:
                return normalize_claude_model(m.group(1))
    return None


def _codex_line_model(line):
    """Extract a model id from one Codex rollout JSONL line, or None."""
    if '"turn_context"' not in line:
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    if isinstance(obj, dict) and obj.get("type") == "turn_context":
        payload = obj.get("payload")
        if isinstance(payload, dict):
            return sanitize_model(payload.get("model"))
    return None


def transcript_model(path, kind):
    """Return the most recent model recorded in transcript `path`, or None."""
    extractor = _claude_line_model if kind == "claude" else _codex_line_model if kind == "codex" else None
    if extractor is None:
        return None
    for line in _iter_lines_reverse(path):
        model = extractor(line)
        if model:
            return model
    return None


def cached_transcript_model(path, kind):
    """Like `transcript_model`, cached by `(path, kind, st_mtime_ns, st_size)` so unchanged files cost one stat."""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    key = (path, kind)
    sig = (st.st_mtime_ns, st.st_size)
    cached = _TAIL_CACHE.get(key)
    if cached and cached[0] == sig:
        _TAIL_CACHE.move_to_end(key)
        return cached[1]
    model = transcript_model(path, kind)
    _TAIL_CACHE[key] = (sig, model)
    _TAIL_CACHE.move_to_end(key)
    while len(_TAIL_CACHE) > CACHE_MAX_ENTRIES:
        _TAIL_CACHE.popitem(last=False)
    return model


def _linux_ppid(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            tail = f.read().rsplit(b")", 1)[1].split()
        return int(tail[1])
    except (OSError, IndexError, ValueError):
        return 0


def _ps_ppid_map():
    try:
        res = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True, text=True, timeout=1.0, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode != 0:
        return {}
    parents = {}
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parents[int(parts[0])] = int(parts[1])
    return parents


def ancestor_pids(start_pid=None):
    """Yield ancestor PIDs of `start_pid` (nearest parent first, stopping at PID 1 or cycle)."""
    pid = os.getpid() if start_pid is None else start_pid
    seen = {pid}
    first = os.getppid() if start_pid is None else None
    if first and first > 1 and first not in seen:
        seen.add(first)
        yield first
        pid = first

    if sys.platform.startswith("linux"):
        for _ in range(MAX_PID_HOPS):
            ppid = _linux_ppid(pid)
            if ppid <= 1 or ppid in seen:
                return
            seen.add(ppid)
            yield ppid
            pid = ppid
        return

    parents = _ps_ppid_map()
    for _ in range(MAX_PID_HOPS):
        ppid = parents.get(pid, 0)
        if ppid <= 1 or ppid in seen:
            return
        seen.add(ppid)
        yield ppid
        pid = ppid


def _safe_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def find_session_file(kind, session_dir, session_id):
    """Locate the JSONL transcript for `(kind, session_dir, session_id)`, or '' when absent."""
    if not session_dir or not session_id or not SESSION_ID_RE.fullmatch(session_id):
        return ""
    base = os.path.expanduser(session_dir)
    if kind == "claude":
        pattern = os.path.join(glob.escape(base), "projects", "*", f"{glob.escape(session_id)}.jsonl")
        hits = glob.glob(pattern)
        return max(hits, key=_safe_mtime) if hits else ""
    if kind == "codex":
        pattern = os.path.join(
            glob.escape(base), "sessions", "*", "*", "*", f"rollout-*-{glob.escape(session_id)}.jsonl",
        )
        hits = glob.glob(pattern)
        return max(hits, key=_safe_mtime) if hits else ""
    return ""


def is_valid_session_file(path, kind, session_id):
    """Verify `path` is a regular JSONL transcript matching `(kind, session_id)` before reading it."""
    if not path or not session_id or not SESSION_ID_RE.fullmatch(session_id):
        return False
    base = os.path.basename(path)
    if kind == "claude":
        if base != f"{session_id}.jsonl":
            return False
    elif kind == "codex":
        if not (base.startswith("rollout-") and base.endswith(f"-{session_id}.jsonl")):
            return False
    else:
        return False
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


def _claude_session_from_pid(claude_dir, pid):
    path = os.path.join(claude_dir, "sessions", f"{pid}.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    sid = data.get("sessionId")
    if not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(sid):
        return None
    transcript = find_session_file("claude", claude_dir, sid)
    return CallerSession(kind="claude", session_id=sid, session_dir=claude_dir, session_file=transcript, pid=pid)


def detect_caller_session():
    """Detect an interactive Claude Code or Codex parent session for the current CLI process, or None."""
    if os.environ.get("SWARM_AGENT"):
        return None
    if os.environ.get("CLAUDECODE"):
        claude_dir = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
        if os.path.isdir(os.path.join(claude_dir, "sessions")):
            for pid in ancestor_pids():
                session = _claude_session_from_pid(claude_dir, pid)
                if session is not None:
                    return session
    thread_id = os.environ.get("CODEX_THREAD_ID")
    if thread_id and SESSION_ID_RE.fullmatch(thread_id):
        codex_dir = swarm_config.codex_home()
        transcript = find_session_file("codex", codex_dir, thread_id)
        return CallerSession(
            kind="codex", session_id=thread_id, session_dir=codex_dir, session_file=transcript, pid=os.getppid(),
        )
    return None


def harness_matches_kind(harness, kind):
    """Whether a member's harness label is compatible with the detected interactive harness `kind`."""
    if not harness:
        return True
    low = harness.lower()
    if kind == "claude":
        return "claude" in low
    if kind == "codex":
        return "codex" in low
    return False


def _pid_alive(pid_text):
    try:
        pid = int(pid_text)
    except (TypeError, ValueError):
        return False
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _has_live_worker_pid(room, agent):
    path = store.room_file(room, f"{agent}.pid")
    try:
        with open(path, encoding="utf-8") as f:
            first = f.readline().strip()
    except OSError:
        return False
    return _pid_alive(first)


def _session_claimed_by_other(r, room, agent, caller):
    """True when another member in `room` already owns `caller.session_id` or its live `caller.pid`."""
    pid_str = str(caller.pid) if caller.pid else ""
    for key in r.scan_iter(match=store.k_member(room, "*"), count=store.SCAN_COUNT):
        other = key.rsplit(":", 1)[-1]
        if other == agent:
            continue
        conv, spid, skind = r.hmget(key, "conversation", "session_pid", "session_kind")
        if conv and conv == caller.session_id:
            return True
        if caller.kind == "claude" and skind == "claude" and spid and spid == pid_str:
            return True
    return False


def sync_caller_session(
    r,
    room,
    agent,
    *,
    joining=False,
    explicit_model=None,
    explicit_conversation=None,
    explicit_harness=None,
):
    """Bind an interactive caller's Claude/Codex session to `agent` and sync its active model to Redis.

    Never fails a CLI command on local filesystem/process errors and never overwrites a different member's
    model when a coordinator acts on a worker (e.g. `swarm state --as w1 retired`)."""
    try:
        caller = detect_caller_session()
    except Exception:  # noqa: BLE001
        return None
    if caller is None:
        return None
    try:
        room = store.moved_to(r, room)
        member_key = store.k_member(room, agent)
        info = r.hgetall(member_key)
    except redis.RedisError:
        return None
    if not info:
        return None

    harness = explicit_harness if joining else info.get("harness")
    if not harness_matches_kind(harness, caller.kind):
        return None

    same_conv = bool(info.get("conversation")) and info.get("conversation") == caller.session_id
    same_pid = (
        caller.kind == "claude"
        and info.get("session_kind") == "claude"
        and bool(info.get("session_pid"))
        and info.get("session_pid") == str(caller.pid)
    )

    if joining:
        if explicit_conversation and explicit_conversation != caller.session_id:
            return None
        if not same_conv and not same_pid and _session_claimed_by_other(r, room, agent, caller):
            return None
    else:
        if not same_conv and not same_pid:
            if _has_live_worker_pid(room, agent) or _session_claimed_by_other(r, room, agent, caller):
                return None
            existing_conv = info.get("conversation")
            if existing_conv:
                # Allow rebinding only if this member previously belonged to a local session whose PID exited
                # (e.g. coordinator restarted Claude Code in a new window).
                old_pid = info.get("session_pid")
                if not old_pid or _pid_alive(old_pid):
                    return None

    session_file = caller.session_file or find_session_file(caller.kind, caller.session_dir, caller.session_id)
    observed = (
        cached_transcript_model(session_file, caller.kind)
        if is_valid_session_file(session_file, caller.kind, caller.session_id)
        else None
    )

    updates = {}
    if info.get("conversation") != caller.session_id:
        updates["conversation"] = caller.session_id
    if info.get("session_kind") != caller.kind:
        updates["session_kind"] = caller.kind
    if info.get("session_dir") != caller.session_dir:
        updates["session_dir"] = caller.session_dir
    if session_file and info.get("session_file") != session_file:
        updates["session_file"] = session_file
    if caller.pid and info.get("session_pid") != str(caller.pid):
        updates["session_pid"] = str(caller.pid)

    if observed:
        if explicit_model is not None and not joining:
            # Explicit `swarm state --model X` wins now; remember `observed` so only a future switch overwrites X.
            if info.get("session_model") != observed:
                updates["session_model"] = observed
        elif joining:
            # On join, the session's live observed model replaces a missing or stale `--model` flag.
            if info.get("model") != observed:
                updates["model"] = observed
            if info.get("session_model") != observed:
                updates["session_model"] = observed
        elif observed != info.get("session_model"):
            updates["model"] = observed
            updates["session_model"] = observed

    if updates:
        try:
            r.hset(member_key, mapping=updates)
        except redis.RedisError:
            return None
    return observed


def ack_manual_model(r, room, agent):
    """Record the member's current transcript model as `session_model` after an explicit `swarm state --model`.

    Prevents an older transcript entry from overwriting an explicit manual override while still letting a
    subsequent `/model` switch update the member automatically."""
    try:
        room = store.moved_to(r, room)
        member_key = store.k_member(room, agent)
        info = r.hgetall(member_key)
    except redis.RedisError:
        return
    if not info:
        return
    kind = info.get("session_kind")
    sid = info.get("conversation")
    if kind not in ("claude", "codex") or not sid or not SESSION_ID_RE.fullmatch(sid):
        return
    path = info.get("session_file") or ""
    if not is_valid_session_file(path, kind, sid):
        path = find_session_file(kind, info.get("session_dir"), sid)
        if not is_valid_session_file(path, kind, sid):
            return
    observed = cached_transcript_model(path, kind)
    if observed and observed != info.get("session_model"):
        try:
            r.hset(member_key, "session_model", observed)
        except redis.RedisError:
            pass


def _live_claude_session_id(session_dir, pid_text):
    """If Claude Code kept the same PID across `/clear`, return its current `sessionId` (or None)."""
    if not session_dir or not pid_text or not str(pid_text).isdigit():
        return None
    path = os.path.join(os.path.expanduser(session_dir), "sessions", f"{pid_text}.json")
    try:
        st = os.stat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    key = (path, "claude-pid")
    sig = (st.st_mtime_ns, st.st_size)
    cached = _TAIL_CACHE.get(key)
    if cached and cached[0] == sig:
        _TAIL_CACHE.move_to_end(key)
        return cached[1]
    sid = None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("sessionId") if isinstance(data, dict) else None
        if isinstance(raw, str) and SESSION_ID_RE.fullmatch(raw):
            sid = raw
    except (OSError, ValueError):
        sid = None
    _TAIL_CACHE[key] = (sig, sid)
    _TAIL_CACHE.move_to_end(key)
    while len(_TAIL_CACHE) > CACHE_MAX_ENTRIES:
        _TAIL_CACHE.popitem(last=False)
    return sid


def refresh_member_model(r, room, agent, info):
    """Refresh `info['model']` in place (and in Redis) when a bound local transcript changed model.

    Called from live `board.fetch_members` and `store.roster_entry` BEFORE `PRIVATE_FIELDS` are stripped.
    Costs one `stat()` per bound member when unchanged and never resurrects deleted or moved rooms."""
    kind = info.get("session_kind")
    sid = info.get("conversation")
    if kind not in ("claude", "codex") or not sid or not SESSION_ID_RE.fullmatch(sid):
        return None
    sid_changed = False
    if kind == "claude" and info.get("session_pid") and info.get("session_dir"):
        live_sid = _live_claude_session_id(info.get("session_dir"), info.get("session_pid"))
        if live_sid and live_sid != sid:
            sid = live_sid
            sid_changed = True
    path = "" if sid_changed else (info.get("session_file") or "")
    discovered = False
    if not is_valid_session_file(path, kind, sid):
        path = find_session_file(kind, info.get("session_dir"), sid)
        discovered = bool(path)
        if not is_valid_session_file(path, kind, sid):
            return None
    observed = cached_transcript_model(path, kind)
    if not observed or (observed == info.get("session_model") and not sid_changed):
        return None
    updates = {}
    if sid_changed:
        info["conversation"] = sid
        updates["conversation"] = sid
    if discovered or sid_changed:
        info["session_file"] = path
        updates["session_file"] = path
    if observed != info.get("session_model"):
        info["model"] = observed
        info["session_model"] = observed
        updates["model"] = observed
        updates["session_model"] = observed
    if updates:
        try:
            member_key = store.k_member(room, agent)
            if r.exists(member_key):
                r.hset(member_key, mapping=updates)
        except redis.RedisError:
            pass
    return observed
