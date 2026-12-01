"""Built-in headroom: how much of each seat's quota will go unused, and `swarm headroom tee` to feed it.

A seat's score is the share of its long window left unused at reset at a usual pace:
free% - daily_pct * days left. Short windows only gate: any window with under floor_pct free makes the seat
"throttled". A seat with no data scores null. Each seat reads a meter, chosen by `meter:` or by its kind:

  claude   the status line JSON that `swarm headroom tee` cached for the seat's config directory
  codex    the newest rate_limits in $CODEX_HOME/sessions
  agy      `agy -p /quota`, cached for five minutes
  command  {command: [...]} prints one JSON number, null or "throttled"

Local seats (`local: true`) score by free slots instead; see swarm.local.
"""
import calendar
import concurrent.futures
import contextlib
import datetime
import glob
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

from swarm import config as swarm_config
from swarm import blocks, local, store

DEFAULT_DAILY = 14.0
DEFAULT_FLOOR = 5.0
LONG_HOURS = 24.0
AGY_CACHE_SECS = 300
AGY_TIMEOUT = 10
AGY_FAIL_SECS = 120
COMMAND_TIMEOUT = 10
COMMAND_FAIL_SECS = 120
FAILED = "failed"  # what a meter that failed scores: behind every other seat, never a number
MIN_WINDOW_HOURS = 1 / 60
MAX_WINDOW_HOURS = 24 * 365 * 10
MAX_RESET_SKEW_SECS = 10 * 365 * 86400
METER_DEADLINE = 12  # all meters together, well under the 60s spawn lock
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
CODEX_TAIL_BYTES = 1_000_000
CODEX_FILES = 5
CLAUDE_WINDOWS = (("five_hour", 5.0), ("seven_day", 168.0))
AGY_POOL = "Gemini Models"
AGY_WINDOWS = {"Weekly Limit Remaining": 168.0, "Five Hour Limit Remaining": 5.0}
KIND_METERS = {"claude": "claude", "codex": "codex", "agy": "agy"}
HARNESSES = ("claude", "codex", "omp", "agy")
DETECT_TIMEOUT = 1
DETECT_BYTES = 1_000_000
LOCAL_SERVERS = (
    ("LM Studio", 1234),
    ("Ollama", 11434),
    ("llama.cpp", 8080),
    ("mlx-serve", 11234),
    ("oMLX", 8012),
    ("oMLX", 8000),
)
ACCOUNT_RE = re.compile(r"[^A-Za-z0-9._-]")
AGY_LOCKS = {}
LIVE_PROCS = set()
REGISTRY_LOCK = threading.Lock()
LATE_JOIN_SECS = 3


# ---- scores ---------------------------------------------------------------------------------------

def finite(value):
    """A real number: not a bool, NaN or infinity, which JSON lets through."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


class Unreadable(ValueError):
    """A value a meter reported that is there and cannot be read. That is a failed meter, never a window not started."""


def reading_of(period, keys):
    """The first of `keys` that holds a value, as a float: None when none does, Unreadable when it is not a finite number."""
    for key in keys:
        value = period.get(key)
        if value is None:
            continue
        if not finite(value):
            raise Unreadable(f"{key} is {str(value)[:40]!r}, not a number")
        return float(value)
    return None


def window(period, length_h, now=None):
    """One window as a dict, or None for no data. A reset that has passed rolls forward by whole windows and reads as fresh.

    A period that is missing, or has no used percent, or a window of no sensible length is no data. A value that is there
    and cannot be read (a used percent or a reset that is not a finite number or is absurd, or a period that is not a
    table) raises Unreadable. A reset that is missing or null is a window that has not started."""
    if period is None:
        return None
    if not isinstance(period, dict):
        raise Unreadable(f"a window that is {str(period)[:40]!r}, not a table")
    if not finite(length_h) or not MIN_WINDOW_HOURS <= length_h <= MAX_WINDOW_HOURS:
        return None
    now = time.time() if now is None else now
    used = reading_of(period, ("used_percentage", "used_percent", "utilization"))
    if used is None:
        return None
    reset = reading_of(period, ("resets_at",))
    if reset is not None and abs(reset - now) > MAX_RESET_SKEW_SECS:
        raise Unreadable(f"resets_at {reset:g} is not a time near now")
    used = min(max(used, 0.0), 100.0)
    rolled = reset is not None and reset <= now
    if rolled:
        span = length_h * 3600.0
        reset += (math.floor((now - reset) / span) + 1) * span
        used = 0.0
    left_h = length_h if reset is None else (reset - now) / 3600.0
    return {"used": used, "length_h": length_h, "left_h": left_h, "resets_at": reset, "rolled": rolled}


def score(entry, daily, floor):
    """Unused-at-reset of the long window (0.0 without one), "throttled", or None without data."""
    if entry.get("throttled") or entry.get("limit_reached"):
        return "throttled"
    windows = entry["windows"]
    if not windows:
        return None
    if min(100.0 - w["used"] for w in windows) < floor:
        return "throttled"
    longs = [w for w in windows if w["length_h"] >= LONG_HOURS]
    if not longs:
        return 0.0
    longest = max(longs, key=lambda w: w["length_h"])
    left = longest["length_h"] if longest["rolled"] else longest["left_h"]
    return (100.0 - longest["used"]) - daily / 24.0 * left


def weighted(value, weight):
    """A seat's priority: positive headroom scales by the weight, negative scales worse by its inverse."""
    if not isinstance(value, (int, float)) or weight == 1:
        return value
    return value * weight if value >= 0 else value / weight


# ---- meters: each returns {"windows": [...], "age_s": n, "note": "", "limit_reached": x} -------------------------

def cache_dir():
    return os.path.join(store.state_root(), ".headroom")


def normalize_account(name):
    """The name a cache is saved and read under: path-safe, without the leading dot of `.claude-work`."""
    return ACCOUNT_RE.sub("-", str(name).lstrip(".")) or "claude"


def account_from_dir(path):
    return normalize_account(os.path.basename(path.rstrip("/")))


def claude_account(seat_cfg):
    """The account a claude meter reads: `account:`, else the seat launcher's CLAUDE_CONFIG_DIR, else the caller's."""
    if seat_cfg.get("account"):
        return normalize_account(seat_cfg["account"])
    for part in seat_cfg.get("launcher") or []:
        if part.startswith("CLAUDE_CONFIG_DIR="):
            return account_from_dir(part.partition("=")[2])
    return account_from_dir(os.environ.get("CLAUDE_CONFIG_DIR") or "claude")


def claude_cache_path(account):
    return os.path.join(cache_dir(), "claude", f"{account}.json")


def missing(note):
    """A meter that has no data, such as one that was never set up: it scores null."""
    return {"windows": [], "note": note}


def broken(note):
    """A meter that failed, timed out or printed junk: it scores FAILED, behind every other seat."""
    return {"windows": [], "note": note, "failed": True}


def named_window(key, period, length_h, now):
    try:
        return window(period, length_h, now)
    except Unreadable as exc:
        raise Unreadable(f"{key}: {exc}") from None


def read_claude(seat_cfg, now):
    path = claude_cache_path(claude_account(seat_cfg))
    try:
        age = now - os.path.getmtime(path)
        with open(path) as f:
            limits = json.load(f).get("rate_limits")
    except OSError:
        return missing(f"no status line cache at {path}; wrap your status line with `swarm headroom tee`")
    except (ValueError, AttributeError):
        return broken(f"unreadable status line cache {path}")
    if limits is not None and not isinstance(limits, dict):
        return broken(f"status line cache {path} has rate_limits that are not a table")
    windows = [w for key, hours in CLAUDE_WINDOWS if (w := named_window(key, (limits or {}).get(key), hours, now))]
    return {"windows": windows, "age_s": age, "note": "" if windows else "no rate_limits in the status line cache"}


def find(obj, key):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for item in obj:
            found = find(item, key)
            if found is not None:
                return found
    return None


def tail_lines(path):
    """The lines of a file's last CODEX_TAIL_BYTES, never the whole file."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - CODEX_TAIL_BYTES))
        lines = f.read().splitlines()
    return lines[1:] if size > CODEX_TAIL_BYTES else lines


def codex_readings(path):
    """(timestamp, rate_limits) for every reading in the last CODEX_TAIL_BYTES of one rollout."""
    out = []
    for raw in tail_lines(path):
        if b'"rate_limits"' not in raw:
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        limits = find(event, "rate_limits")
        if isinstance(limits, dict):
            out.append((str(event.get("timestamp") or "") if isinstance(event, dict) else "", limits))
    return out


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def codex_windows(limits, now):
    named = {}
    for key, default_minutes in (("primary", 300), ("secondary", 10080)):
        period = limits.get(key)
        minutes = period.get("window_minutes") if isinstance(period, dict) else None
        named[key] = named_window(key, period, (minutes if finite(minutes) and minutes > 0 else default_minutes) / 60.0, now)
    return {key: w for key, w in named.items() if w}


def readable_windows(limits, now):
    try:
        return codex_windows(limits, now)
    except Unreadable:
        return {}


def limit_is_current(reached, own):
    """Whether a reached limit still holds, judged only by `own`, the usable windows of the reading that reports it.

    A named limit stands until its own window has rolled, and with no usable window of its own it stands until a newer
    reading clears it. Any other limit stands until every window of its reading has rolled, or while it has none."""
    if not reached:
        return False
    if reached in ("primary", "secondary"):
        return reached not in own or not own[reached]["rolled"]
    return not (own and all(w["rolled"] for w in own.values()))


def reading_time(stamp, modified):
    try:
        date = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return date.replace(tzinfo=date.tzinfo or datetime.timezone.utc).timestamp()
    except (ValueError, OverflowError, OSError):
        return modified


def read_codex(now, *, recovered_at=0, home=None):
    """The newest reading by its own timestamp across the newest rollouts, not by file time: a resumed older rollout must not
    hide a newer one. An out-of-credits reading has no windows and throttles the seat whatever older windows say, and a later
    reading without it recovers. The bars come from the newest reading that has windows."""
    home = home or swarm_config.codex_home()
    pattern = os.path.join(home, "sessions", "*", "*", "*", "*.jsonl")
    readings = []
    for path in sorted(glob.glob(pattern), key=mtime, reverse=True)[:CODEX_FILES]:
        try:
            readings += [(stamp, mtime(path), limits) for stamp, limits in codex_readings(path)]
        except OSError:
            continue
    if not readings:
        return missing(f"no rate_limits in recent Codex sessions under {home}")
    readings.sort(key=lambda reading: (reading[0], reading[1]))
    stamp, modified, latest = readings[-1]
    reached = str(latest.get("rate_limit_reached_type") or "")
    if "credits_depleted" in reached and recovered_at > reading_time(stamp, modified):
        return missing("credit access recovered; waiting for an updated Codex reading")
    try:
        own, unreadable = codex_windows(latest, now), None
    except Unreadable as exc:
        own, unreadable = {}, exc
    bars = own or next((w for w in (readable_windows(limits, now) for _, _, limits in reversed(readings[:-1])) if w), {})
    entry = {"windows": list(bars.values()), "age_s": now - max(mtime_ for _, mtime_, _ in readings), "note": ""}
    if "credits_depleted" in reached:
        return {**entry, "note": "out of credits", "throttled": True}
    if unreadable:
        raise unreadable
    if limit_is_current(reached, own):
        entry["limit_reached"] = reached
        entry["note"] = f"rate limit reached ({reached})"
    if not entry["windows"] and not entry.get("limit_reached"):
        return missing(f"no usable windows in the newest Codex rate_limits under {home}")
    return entry


def agy_epoch(text):
    """The reset time, or None for a window that has not started (agy prints 1970). A time that cannot be read is Unreadable."""
    try:
        return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")) or None
    except ValueError:
        raise Unreadable(f"reset {text[:40]!r} is not a time like 2026-12-04T00:00:00Z") from None


def run_bounded(argv, timeout, **options):
    """Run a command with no stdin and kill its whole process group at the timeout, so a child that keeps the output
    pipes open cannot outlive it. Raises subprocess.TimeoutExpired, or OSError when it cannot start."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            encoding="utf-8", errors="replace", start_new_session=True, **options)
    with REGISTRY_LOCK:
        LIVE_PROCS.add(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=2)
        raise
    finally:
        with REGISTRY_LOCK:
            LIVE_PROCS.discard(proc)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def kill_group(proc):
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def kill_live():
    """Kill every meter command still running, so one that missed the deadline leaves no process behind."""
    with REGISTRY_LOCK:
        procs = list(LIVE_PROCS)
    for proc in procs:
        kill_group(proc)


def agy_lock(command):
    with REGISTRY_LOCK:
        return AGY_LOCKS.setdefault(tuple(command), threading.Lock())


def agy_cache_paths(command):
    """(quota cache, failure marker) for one agy command, so seats that run different agys never share a reading."""
    key = hashlib.sha1("\0".join(command).encode()).hexdigest()[:16]
    return os.path.join(cache_dir(), f"agy-quota-{key}.tsv"), os.path.join(cache_dir(), f"agy-failed-{key}")


def agy_quota_text(command, now):
    """(agy's quota table, age in seconds) from the cache while it is under five minutes old, else asked for again.

    One thread asks at a time for each command, so several seats that run one agy start one `agy` between them, and a failure is remembered for
    AGY_FAIL_SECS so a hung agy does not make every seat and every run wait. ("", 0) when agy cannot say."""
    cache, failed = agy_cache_paths(command)
    with agy_lock(command):
        age = now - mtime(cache)
        if age < AGY_CACHE_SECS:
            with contextlib.suppress(OSError):
                with open(cache, encoding="utf-8", errors="replace") as f:
                    return f.read(), age
        if now - mtime(failed) < AGY_FAIL_SECS:
            return "", 0
        try:
            with tempfile.TemporaryDirectory() as folder:
                out = run_bounded([*command, "-p", "/quota"], AGY_TIMEOUT, cwd=folder)
        except (OSError, subprocess.TimeoutExpired):
            return remember_failure(failed), 0
        if out.returncode or "Remaining" not in out.stdout:
            return remember_failure(failed), 0
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            temp = f"{cache}.{os.getpid()}"
            with open(temp, "w", encoding="utf-8") as f:
                f.write(out.stdout)
            os.replace(temp, cache)
        except OSError:
            pass
        return out.stdout, 0


def remember_failure(path):
    with contextlib.suppress(OSError):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()
    return ""


def read_agy(seat_cfg, pool, now):
    command = list(seat_cfg.get("command") or ["agy"])
    text, age = agy_quota_text(command, now)
    windows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or parts[0] != pool or parts[1] not in AGY_WINDOWS:
            continue
        if not parts[2].rstrip("%").isdigit():
            raise Unreadable(f"{parts[1]} is {parts[2][:20]!r}, not a percent")
        windows.append(window(
            {"used_percent": 100 - int(parts[2].rstrip("%")), "resets_at": agy_epoch(parts[3])}, AGY_WINDOWS[parts[1]], now
        ))
    windows = [w for w in windows if w]
    if windows:
        return {"windows": windows, "age_s": age, "note": ""}
    note = f"`agy -p /quota` gave no {pool} windows"
    if now - mtime(agy_cache_paths(command)[1]) < AGY_FAIL_SECS:
        note += f"; a failed agy is remembered for {AGY_FAIL_SECS}s before it is asked again"
    return broken(note)


def meter_marker(command):
    return os.path.join(cache_dir(), "meter-failed-" + hashlib.sha1("\0".join(command).encode()).hexdigest()[:16])


def run_command(command):
    """(score, note) from a meter command's last output line: a JSON number, null or "throttled". A note means it failed."""
    junk = "not a number, null or \"throttled\""
    try:
        out = run_bounded(list(command), COMMAND_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"meter {command[0]} did not run: {type(exc).__name__}"
    lines = out.stdout.strip().splitlines()
    if out.returncode or not lines:
        return None, f"meter {command[0]} exited {out.returncode}" + ("" if lines else " with no output")
    try:
        value = json.loads(lines[-1])
    except ValueError:
        return None, f"meter {command[0]} printed {lines[-1][:40]!r}, {junk}"
    if value is None or value == "throttled" or finite(value):
        return value if value is None or isinstance(value, str) else float(value), ""
    return None, f"meter {command[0]} printed {lines[-1][:40]!r}, {junk}"


def read_command(command, now):
    """(score, note, failed). A command that failed is not run again for COMMAND_FAIL_SECS."""
    marker = meter_marker(command)
    if now - mtime(marker) < COMMAND_FAIL_SECS:
        return None, f"meter {command[0]} failed recently; it is remembered for {COMMAND_FAIL_SECS}s before it is run again", True
    value, note = run_command(command)
    if note:
        remember_failure(marker)
    return value, note, bool(note)


# ---- readings ---------------------------------------------------------------------------------------

def meter_of(seat_cfg):
    """(meter name, argument) for a seat: its `meter:` key, else the meter of its kind, else none."""
    meter = seat_cfg.get("meter") or KIND_METERS.get(seat_cfg["kind"])
    if isinstance(meter, dict):
        (name, argument), = meter.items()
        return name, argument
    return meter, None


def settings(cfg):
    section = cfg.get("headroom") or {}
    return section.get("daily_pct", DEFAULT_DAILY), section.get("floor_pct", DEFAULT_FLOOR)


def summarize(entry, meter, value, note="", failed=False):
    windows = entry.get("windows", [])
    return {
        "meter": meter,
        "score": FAILED if failed else value,
        "failed": failed,
        "rolled": any(w["rolled"] for w in windows),
        "age_s": entry.get("age_s"),
        "note": note or entry.get("note", ""),
        "windows": [{k: w[k] for k in ("length_h", "used", "left_h", "rolled")} for w in windows],
    }


def failed_reading(meter, note):
    return summarize({}, meter, None, note, failed=True)


def finish(meter, entry, value):
    """The reading for a computed score. A score that is not a finite number is a failed meter."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and not math.isfinite(value):
        return failed_reading(meter, "meter score is not a finite number")
    return summarize(entry, meter, value)


def codex_meter(cfg, name, now):
    seat_cfg = cfg["seats"][name]
    pool = blocks.Key("pool", swarm_config.pool(cfg, name))
    home = next((part.partition("=")[2] for part in (seat_cfg.get("launcher") or ()) if part.startswith("CODEX_HOME=")), None)
    return read_codex(now, recovered_at=blocks.codex_recovered_at(pool), home=home)


def read_cloud(cfg, name, now):
    seat_cfg = cfg["seats"][name]
    meter, argument = meter_of(seat_cfg)
    daily, floor = settings(cfg)
    weight = seat_cfg.get("weight", 1)
    if meter == "command":
        value, note, failed = read_command(argument, now)
        return failed_reading(meter, note) if failed else finish(meter, {}, weighted(value, weight))
    entry = {
        "claude": lambda: read_claude(seat_cfg, now),
        "codex": lambda: codex_meter(cfg, name, now),
        "agy": lambda: read_agy(seat_cfg, argument or AGY_POOL, now),
    }.get(meter, lambda: missing("no meter configured"))()
    if entry.get("failed"):
        return failed_reading(meter, entry["note"])
    return finish(meter, entry, weighted(score(entry, daily, floor), weight))


def read_local(row):
    return {**summarize({}, "local", row["score"], row["reason"]),
            "capacity": row["capacity"], "used": row["used"], "free": row["free"]}


def read_safely(cfg, name, now):
    """One seat's reading. Whatever its meter does, the other seats are unaffected."""
    try:
        return read_cloud(cfg, name, now)
    except Unreadable as exc:
        return failed_reading(meter_of(cfg["seats"][name])[0], f"unreadable value in the reading: {exc}"[:160])
    except Exception as exc:  # noqa: BLE001
        return failed_reading(meter_of(cfg["seats"][name])[0], f"meter failed: {type(exc).__name__}: {exc}"[:120])


def read_clouds(cfg, now, seats=None):
    """{seat: reading} for the cloud seats (only `seats`, when given), read together under one deadline.

    A meter that is late is a failed meter."""
    names = [name for name, seat_cfg in cfg["seats"].items()
             if not swarm_config.is_local(seat_cfg) and (seats is None or name in seats)]
    results = {}

    def read(name):
        results[name] = read_safely(cfg, name, now)

    threads = [threading.Thread(target=read, args=(name,), daemon=True) for name in names]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + METER_DEADLINE
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    behind = [name for name, thread in zip(names, threads) if thread.is_alive()]
    if behind:
        kill_live()
        for thread in threads:
            thread.join(LATE_JOIN_SECS)
    late = f"meter did not answer within {METER_DEADLINE}s"
    return {name: failed_reading(meter_of(cfg["seats"][name])[0], late) if name in behind else results[name] for name in names}


def readings(cfg, r=None):
    """{seat: reading} for every seat. Local seats need `r` to count their pool's workers."""
    now = time.time()
    rows = {row["seat"]: row for row in local.status(r, cfg)} if r is not None else {}
    clouds = read_clouds(cfg, now)
    out = {}
    for name, seat_cfg in cfg["seats"].items():
        if name in clouds:
            out[name] = {"kind": seat_cfg["kind"], **clouds[name]}
        elif name in rows:
            out[name] = {"kind": seat_cfg["kind"], **read_local(rows[name])}
        else:
            out[name] = {"kind": seat_cfg["kind"], **summarize({}, "local", None, "Redis is not reachable, so free slots are unknown")}
    return out


def seats_in_band(cfg, role):
    """The seats a pick for the role can choose from: cloud seats that serve a model in its band and may take its work, or
    None when the role has no usable band (read every seat)."""
    band = cfg["roles"].get(role)
    if not band or not all(isinstance(band.get(key), (int, float)) for key in ("min", "max")):
        return None
    return {seat for model in cfg["models"] if band["min"] <= model["index"] <= band["max"]
            for seat in model["seats"] if swarm_config.eligible(cfg, band, seat)}


def scores(cfg, seats=None):
    """{seat: score} for the cloud seats, in the format a `picker` prints. Local seats are scored by swarm.local."""
    return {name: reading["score"] for name, reading in read_clouds(cfg, time.time(), seats).items()}


# ---- tee ---------------------------------------------------------------------------------------------

def save_status_line(account, raw):
    """Keep the `rate_limits` of a status line JSON, and nothing else of it, readable by the owner only.

    Anything without rate_limits, or a failed write, changes nothing."""
    try:
        limits = (json.loads(raw) or {}).get("rate_limits")
        if not isinstance(limits, dict):
            return
        path = claude_cache_path(account)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        temp = f"{path}.{os.getpid()}"
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"rate_limits": limits}, f)
        os.replace(temp, path)
    except Exception:  # noqa: BLE001  nothing about saving may stop the wrapped command
        pass


def run_child(command, raw):
    """Run the wrapped status line command with `raw` on its stdin and hand it any stop signal this process gets.

    A signal that arrives before the command exists is kept and delivered as soon as it does."""
    child, early = None, []

    def forward(signum, _frame):
        if child:
            child.send_signal(signum)
        else:
            early.append(signum)

    previous = {sig: signal.signal(sig, forward) for sig in FORWARDED_SIGNALS}
    try:
        try:
            child = subprocess.Popen(command, stdin=subprocess.PIPE)
        except OSError as exc:
            sys.stderr.write(f"swarm headroom tee: cannot run {command[0]}: {exc.strerror}\n")
            return 127
        while early:
            child.send_signal(early.pop(0))
        child.communicate(raw)
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run_tee(args):
    if not args.tail:
        sys.stderr.write("swarm headroom tee: give your status line command after `--`, as in `swarm headroom tee -- sh -c 'cship'`\n")
        return 2
    raw = sys.stdin.buffer.read()
    with contextlib.suppress(Exception):
        save_status_line(normalize_account(args.account) if args.account else claude_account({}), raw)
    return run_child(args.tail, raw)


# ---- detect --------------------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def server_models(port):
    """Model ids from an OpenAI-style /v1/models on 127.0.0.1, or None when nothing sensible answers.

    A redirect is not followed: this only looks at what listens on the local port."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    try:
        with opener.open(f"http://127.0.0.1:{port}/v1/models", timeout=DETECT_TIMEOUT) as response:
            body = json.loads(response.read(DETECT_BYTES))
    except (OSError, http.client.HTTPException, ValueError):
        return None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return None
    return [item["id"] for item in data if isinstance(item, dict) and isinstance(item.get("id"), str)]


def detect_servers(servers):
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(servers))) as executor:
        found = list(executor.map(lambda server: server_models(server[1]), servers))
    return [{"name": name, "port": port, "up": models is not None, "models": models or []}
            for (name, port), models in zip(servers, found)]


def claude_config_dirs(home):
    try:
        names = os.listdir(home)
    except OSError:
        return []
    return sorted(n for n in names if (n == ".claude" or n.startswith(".claude-")) and os.path.isdir(os.path.join(home, n)))


def detect(home=None, servers=LOCAL_SERVERS):
    """What this machine offers, read only: harnesses on PATH, Claude config dir names, Codex files, local servers."""
    home = home or os.environ.get("SWARM_HOME") or os.path.expanduser("~")
    codex_home = swarm_config.codex_home()
    return {
        "harnesses": {name: shutil.which(name) is not None for name in HARNESSES},
        "claude_config_dirs": claude_config_dirs(home),
        "codex": {"home": os.path.isdir(codex_home), "catalog": os.path.isfile(os.path.join(codex_home, "models_cache.json"))},
        "local_servers": detect_servers(list(servers)),
    }


def print_detect(report):
    print("harnesses: " + ", ".join(f"{name} {'yes' if found else 'no'}" for name, found in report["harnesses"].items()))
    print("claude config dirs: " + (", ".join(report["claude_config_dirs"]) or "none"))
    codex = report["codex"]
    print(f"codex: home {'yes' if codex['home'] else 'no'}, model catalog {'yes' if codex['catalog'] else 'no'}")
    up = [server for server in report["local_servers"] if server["up"]]
    for server in up:
        print(f"local server: {server['name']} on port {server['port']}: {', '.join(server['models']) or 'no models listed'}")
    if not up:
        print("local servers: none answered on 127.0.0.1")


# ---- the command -----------------------------------------------------------------------------------------

def ago(seconds):
    if seconds is None:
        return "-"
    seconds = int(seconds)
    return f"{seconds // 60}m" if seconds < 7200 else f"{seconds // 3600}h"


def until(hours):
    minutes = int(hours * 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h" if minutes < 48 * 60 else f"{minutes // 1440}d"


def describe_windows(reading):
    parts = []
    for w in reading["windows"]:
        label = f"{w['length_h']:g}h" if w["length_h"] < 24 else f"{round(w['length_h'] / 24)}d"
        parts.append(f"{label} {w['used']:.0f}% used, resets {until(w['left_h'])}" + (" (rolled)" if w["rolled"] else ""))
    return "; ".join(parts)


def score_text(value):
    if value is None:
        return "-"
    return value if isinstance(value, str) else f"{value:.0f}"


def print_table(seats):
    line = store.terminal_line
    print("\t".join(("SEAT", "KIND", "METER", "SCORE", "AGE", "WINDOWS", "NOTE")))
    for name, reading in seats.items():
        detail = describe_windows(reading) or (f"{reading['used']}/{reading['capacity']} slots used" if "capacity" in reading else "")
        print("\t".join(line(text) for text in (
            name, reading["kind"], reading["meter"] or "-", score_text(reading["score"]), ago(reading["age_s"]), detail or "-",
            reading["note"] or "-",
        )))


def pick(cfg, role, r):
    """The seat a spawn would choose for `role` now, from the same scores, with no room load and no room mode."""
    from swarm import spawn
    allowed, below = local.default_offer(cfg, role, datetime.datetime.now())
    offered = local.scores_of(local.status(r, cfg)) if allowed and r is not None else None
    return swarm_config.choose(cfg, role, spawn.headroom(cfg, role), None, offered, below)


def connect_if_local(args, cfg):
    if not local.seat_names(cfg):
        return None
    try:
        return store.connect(args.url)
    except Exception:  # noqa: BLE001
        return None


def run(args):
    if args.action == "tee":
        return run_tee(args)
    if args.action == "detect":
        report = detect()
        print(json.dumps(report)) if args.json else print_detect(report)
        return 0
    cfg = swarm_config.load()
    r = connect_if_local(args, cfg)
    if args.pick:
        print(json.dumps(pick(cfg, args.pick, r)))
        return 0
    seats = readings(cfg, r)
    if args.scores:
        print(json.dumps({name: reading["score"] for name, reading in seats.items()}))
        return 0
    for name, marks in swarm_config.blocks_for(cfg).items():
        reasons = "; ".join(dict.fromkeys(mark.reason for _, mark in marks))
        seats[name]["note"] = f"blocked: {reasons}"
    daily, floor = settings(cfg)
    if args.json:
        print(json.dumps({"daily_pct": daily, "floor_pct": floor, "seats": seats}))
        return 0
    print_table(seats)
    print(f"(pace {daily:g}%/day, floor {floor:g}%; the score is the share of the long window unused at reset)")
    return 0
