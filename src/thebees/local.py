"""Local inference seats: a health probe, slots shared by every room, and a per-room mode.

A seat with `local: true` runs on hardware you own. Its pool has `capacity` slots across all rooms; a seat scores
100 * free / capacity while its probe answers. A room's mode (`thebees --room R local [prefer|only|off]`) decides how
much a spawn prefers them: unset uses them for the roles and hours in the config, prefer takes one whenever it is
up and free, only refuses everything else. thebees enforces the seat and model it starts, not what a harness does
inside a turn.
"""
import concurrent.futures
import datetime
import http.client
import json
import os
import sys
import threading
import urllib.error
import urllib.request

from thebees import config as thebees_config
from thebees import store

PROBE_TIMEOUT = 2
MODES = ("prefer", "only")
EXIT_REFUSED = 5


class Refused(Exception):
    """A spawn or a worker start that the room's local mode forbids."""


# ---- configuration -----------------------------------------------------------------------------

def seat_names(cfg):
    return sorted(name for name, entry in cfg["seats"].items() if thebees_config.is_local(entry))


def pools(cfg):
    return sorted({thebees_config.pool(cfg, name) for name in seat_names(cfg)})


def capacity(cfg, name):
    return cfg["seats"][name].get("capacity", 1)


def models_for(cfg, seat):
    return [m["model"] for m in cfg["models"] if seat in m["seats"]]


def model_entry(cfg, seat, model):
    return next((m for m in cfg["models"] if seat in m["seats"] and thebees_config.model_matches(m["model"], model)), {})


def in_window(local_cfg, now):
    """Whether `now` (local wall clock) falls in the configured hours or days. No hours and no days means always."""
    if not local_cfg["hours"] and not local_cfg["days"]:
        return True
    if now.weekday() in local_cfg["days"]:
        return True
    minute = now.hour * 60 + now.minute
    return any(
        start <= minute < end if start < end else minute >= start or minute < end
        for start, end in local_cfg["hours"]
    )


def window_open(local_cfg, now):
    """Whether local seats are open to their roles outright. With neither hours nor days they are open unless `below`
    is set, which makes every time outside the window so local seats join only when the cloud runs low."""
    if not local_cfg["hours"] and not local_cfg["days"]:
        return local_cfg["below"] is None
    return in_window(local_cfg, now)


def default_offer(cfg, role, now):
    """(may use local seats, cloud score at or below which it may) for a room with no mode set."""
    local_cfg = cfg["local"]
    if role not in local_cfg["roles"]:
        return False, None
    if window_open(local_cfg, now):
        return True, None
    return local_cfg["below"] is not None, local_cfg["below"]


# ---- probe, slots and scores ---------------------------------------------------------------------

def probe_timeout(cfg, name):
    value = cfg["seats"][name].get("probe_timeout")
    return float(PROBE_TIMEOUT if value is None else value)


def failure_reason(exc, timeout=PROBE_TIMEOUT):
    cause = getattr(exc, "reason", exc)
    if isinstance(cause, TimeoutError):
        return f"timed out after {timeout:g}s"
    if isinstance(cause, ConnectionRefusedError):
        return "connection refused"
    return str(cause) or type(cause).__name__


def probe_once(url, timeout=PROBE_TIMEOUT):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout):
            return True, ""
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return False, failure_reason(exc, timeout=timeout)


def probe(url, timeout=PROBE_TIMEOUT):
    """(up, why not): up when the URL answers 2xx within `timeout` seconds, name lookup included.

    The lookup has no timeout of its own, so the request runs in a thread that is given up on at the deadline.
    Proxy settings are ignored."""
    answer = []
    thread = threading.Thread(target=lambda: answer.append(probe_once(url, timeout=timeout)), daemon=True)
    thread.start()
    thread.join(timeout)
    return answer[0] if answer else (False, f"timed out after {timeout:g}s")


def probe_all(cfg):
    """{seat: (up, why not)}, asking each distinct (URL, timeout) once, together. A seat without a probe counts as up."""
    specs = {
        name: (cfg["seats"][name].get("probe"), probe_timeout(cfg, name))
        for name in seat_names(cfg)
    }
    distinct = sorted({spec for spec in specs.values() if spec[0]})
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(distinct))) as executor:
        answers = dict(zip(distinct, executor.map(lambda spec: probe(spec[0], timeout=spec[1]), distinct)))
    return {name: answers[spec] if spec[0] else (True, "") for name, spec in specs.items()}


def pool_usage(r, cfg, skip=None):
    """Live workers per pool across all rooms: present, not retired, and `skip` (room, agent) left out."""
    used = {}
    for key in r.scan_iter(match=store.k_member("*", "*"), count=store.SCAN_COUNT):
        room, agent = key.rsplit(":", 2)[1:]
        member = r.hgetall(key)
        if (room, agent) == skip or member.get("state") == "retired" or not member.get("harness"):
            continue
        if r.exists(store.k_presence(room, agent)):
            name = thebees_config.pool(cfg, member["harness"])
            used[name] = used.get(name, 0) + 1
    return used


def seat_row(cfg, name, taken, answer):
    pool_name, size = thebees_config.pool(cfg, name), capacity(cfg, name)
    up, why = answer
    free = max(0, size - taken)
    bonus = (cfg.get("local") or {}).get("bonus", 0.0)
    reasons = ([] if up else [why or "down"]) + ([f"pool {pool_name} full ({taken}/{size})"] if not free else [])
    return {
        "seat": name,
        "pool": pool_name,
        "capacity": size,
        "used": taken,
        "free": free,
        "up": up,
        "reason": "; ".join(reasons),
        "score": bonus + 100 * free / size if up and free else None,
        "models": models_for(cfg, name),
    }


def status(r, cfg, skip=None):
    """One row per local seat: pool, slots, probe result and score (None when excluded)."""
    names = seat_names(cfg)
    if not names:
        return []
    answers, used = probe_all(cfg), pool_usage(r, cfg, skip)
    return [seat_row(cfg, name, used.get(thebees_config.pool(cfg, name), 0), answers[name]) for name in names]


def scores_of(rows):
    return {row["seat"]: row["score"] for row in rows if row["score"] is not None}


# ---- the room's mode -------------------------------------------------------------------------------

def get_mode(r, room):
    """None, 'prefer' or 'only'. A value this version does not know is 'only', so a typo never opens the room."""
    value = r.hget(store.k_meta(room), "local_mode")
    if not value:
        return None
    return value if value == "prefer" else "only"


def set_mode(r, room, mode):
    if mode in (None, "off"):
        r.hdel(store.k_meta(room), "local_mode")
    else:
        r.hset(store.k_meta(room), "local_mode", mode)


def unavailable(rows):
    return "; ".join(f"{row['seat']}: {row['reason']}" for row in rows if row["score"] is None)


def no_seats_note(cfg):
    return f"no local seats are configured in {thebees_config.config_path()}; mark a seat `local: true`"


def only_violation(cfg, room, seat_name, model):
    """Why a seat and model may not start in a local-only room, or None. Used by spawn and again by the worker."""
    off = f"thebees --room {room} local off"
    entry = cfg["seats"].get(seat_name)
    if not entry or not thebees_config.is_local(entry):
        return f"room {room} is local-only, so seat {seat_name} (not a local seat) is not allowed; `{off}` lifts it"
    listed = models_for(cfg, seat_name)
    if model and any(thebees_config.model_matches(entry_model, model) for entry_model in listed):
        return None
    allowed = ", ".join(listed) or "none are listed in the config"
    return f"room {room} is local-only, so seat {seat_name} needs one of its listed models ({allowed}); got {model or 'none'}"


def pick_only(cfg, args, rows, *, needs_tools=False):
    """The seat a local-only room gives this spawn, or Refused."""
    if args.harness:
        return pick_named(cfg, args, rows)
    if not rows:
        raise Refused(f"room {args.room} is local-only but {no_seats_note(cfg)}, or `thebees --room {args.room} local off`")
    allowed = sorted({model for row in rows for model in row["models"]})
    if args.model and not any(thebees_config.model_matches(m, args.model) for m in allowed):
        raise Refused(f"room {args.room} is local-only and no local seat lists model {args.model}; allowed: {', '.join(allowed)}")
    prefer = thebees_config.prefer_for(cfg, args.role, getattr(args, "lens_label", None))
    seat = thebees_config.choose_local(cfg, args.role, scores_of(rows), args.model, needs_tools=needs_tools, prefer=prefer)
    if not seat:
        if needs_tools and thebees_config.choose_local(cfg, args.role, scores_of(rows), args.model, prefer=prefer):
            raise Refused(f"room {args.room} is local-only and no available local seat has tools")
        raise Refused(f"room {args.room} is local-only and no local seat is available ({unavailable(rows)})")
    return {**seat, "model": args.model or seat["model"], "effort": args.effort or seat["effort"]}


def offer_scores(cfg, role, now, prefer, r, *, skip=None, model_override=None):
    """`(local_scores, local_below, prefer_only_seats)` offered in unset room mode."""
    allowed, below = default_offer(cfg, role, now)
    if r is None:
        return None, below, None
    if allowed:
        return scores_of(status(r, cfg, skip)), below, None
    effective_prefer = None if model_override else prefer
    pref_locals = thebees_config.prefer_local_seats(cfg, effective_prefer, role=role)
    if not pref_locals:
        return None, below, None
    all_local = scores_of(status(r, cfg, skip))
    offered = {k: v for k, v in all_local.items() if k in pref_locals}
    return offered, None, pref_locals


def may_pick(cfg, args, mode, now):
    """Whether this spawn could end on a local seat, so it must hold the pool locks."""
    if not pools(cfg):
        return False
    if mode:
        return True
    if args.harness:
        return thebees_config.is_local(cfg["seats"].get(args.harness) or {})
    if not getattr(args, "model", None):
        prefer = thebees_config.prefer_for(cfg, args.role, getattr(args, "lens_label", None))
        if thebees_config.prefer_local_seats(cfg, prefer, role=args.role):
            return True
    return default_offer(cfg, args.role, now)[0]


def check_named(r, cfg, args):
    """A local seat named with --harness still needs a free slot and an answering probe."""
    if not thebees_config.is_local(cfg["seats"].get(args.harness) or {}):
        return
    row = next(row for row in status(r, cfg, skip=(args.room, args.agent)) if row["seat"] == args.harness)
    if row["score"] is None:
        raise Refused(f"seat {args.harness} is not available ({row['reason']})")


def pick_named(cfg, args, rows):
    problem = only_violation(cfg, args.room, args.harness, args.model)
    if problem:
        raise Refused(problem)
    row = next(row for row in rows if row["seat"] == args.harness)
    if row["score"] is None:
        raise Refused(f"room {args.room} is local-only and seat {args.harness} is not available ({row['reason']})")
    return {
        "harness": args.harness,
        "model": args.model,
        "effort": args.effort or model_entry(cfg, args.harness, args.model).get("effort"),
    }


def fallback_note(room, cfg, rows, chosen):
    why = unavailable(rows) if rows else no_seats_note(cfg)
    return f"thebees spawn: room {room} prefers local seats but none is available ({why}); using cloud seat {chosen['harness']}\n"


# ---- the `thebees local` command -------------------------------------------------------------------------

def clock(minutes):
    return f"{minutes // 60:02}:{minutes % 60:02}"


def default_report(cfg, now):
    local_cfg = cfg["local"]
    return {
        "roles": local_cfg["roles"],
        "hours": [f"{clock(start)}-{clock(end)}" for start, end in local_cfg["hours"]],
        "days": [thebees_config.DAYS[day] for day in sorted(local_cfg["days"])],
        "below": local_cfg["below"],
        "in_window": window_open(local_cfg, now),
    }


def worker_pid(room, agent):
    try:
        pid = int(open(store.room_file(room, f"{agent}.pid")).read().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    return pid


def cloud_workers(r, cfg, room):
    """Running workers on cloud seats. An open session has no worker process, so it is not listed."""
    found = []
    for key in r.scan_iter(match=store.k_member(room, "*"), count=store.SCAN_COUNT):
        agent = key.rsplit(":", 1)[-1]
        member = r.hgetall(key)
        seat = member.get("harness")
        if not seat or member.get("state") == "retired" or thebees_config.is_local(cfg["seats"].get(seat) or {}):
            continue
        pid = worker_pid(room, agent)
        if pid and r.exists(store.k_presence(room, agent)):
            found.append({"agent": agent, "seat": seat, "pid": pid})
    return sorted(found, key=lambda worker: worker["agent"])


def print_report(report, room):
    line = store.terminal_line
    print(f"room {line(room)}: local mode {report['mode'] or 'unset'}")
    default = report["default"]
    when = ", ".join(filter(None, [
        f"hours {' '.join(default['hours'])}" if default["hours"] else "",
        f"days {' '.join(default['days'])}" if default["days"] else "",
        f"or below {default['below']:g} cloud headroom" if default["below"] is not None else "",
    ]))
    state = "inside" if default["in_window"] else "outside"
    print(f"unset mode: roles {', '.join(default['roles']) or 'none'}" + (f"; {when} (now {state})" if when else ""))
    if not report["seats"]:
        print("no local seats configured")
        return
    print("\t".join(("SEAT", "POOL", "USED", "FREE", "SCORE", "STATUS", "MODELS")))
    for row in report["seats"]:
        status = "up" if row["up"] else f"down ({row['reason']})"
        if row["up"] and not row["free"]:
            status = f"up, {row['reason']}"
        score = "-" if row["score"] is None else f"{row['score']:.0f}"
        print("\t".join((
            line(row["seat"]), line(row["pool"]), f"{row['used']}/{row['capacity']}", str(row["free"]),
            score, line(status), line(", ".join(row["models"])),
        )))


def print_cloud_workers(workers, room):
    if not workers:
        return
    print(f"Cloud workers still running in room {store.terminal_line(room)} (local-only does not stop them):")
    for worker in workers:
        print(f"  {store.terminal_line(worker['agent'])} ({store.terminal_line(worker['seat'])}): thebees --room {room} stop {worker['agent']}")


def cmd_local(r, args):
    cfg = thebees_config.load()
    if args.mode:
        if not args.room_given:
            sys.stderr.write("thebees local: --room is required to set a mode (it never falls back to the default room)\n")
            return 2
        set_mode(r, args.room, args.mode)
    report = {
        "room": args.room,
        "mode": get_mode(r, args.room),
        "seats": status(r, cfg),
        "default": default_report(cfg, datetime.datetime.now()),
        "cloud_workers": cloud_workers(r, cfg, args.room),
    }
    if args.json:
        print(json.dumps(report))
        return 0
    print_report(report, args.room)
    if args.mode == "only":
        print_cloud_workers(report["cloud_workers"], args.room)
    return 0
