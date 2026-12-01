"""Spawn one swarm member: pick a seat, join the room, post its brief, launch a detached worker.

Exits 3 when that member's worker is already running; a member whose worker died is respawned with its
cursor kept. Exits 4 before joining anyone when run inside a macOS sandbox (children cannot drop Seatbelt).
Exits 5 before joining anyone when the room's local mode forbids every seat the spawn could use.
"""
import contextlib
import ctypes
import datetime
import json
import os
import subprocess
import sys

from swarm import config as swarm_config
from swarm import headroom as swarm_headroom
from swarm import local, store

PICKER_TIMEOUT = 20  # safely under the 60s spawn lock timeout


def headroom(cfg, role=None):
    if not cfg["picker"]:
        if cfg.get("headroom") is None:
            return {}
        return swarm_headroom.scores(cfg, swarm_headroom.seats_in_band(cfg, role))
    try:
        out = subprocess.run(list(cfg["picker"]), capture_output=True, text=True, check=True, timeout=PICKER_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"swarm spawn: picker {cfg['picker']} took over {PICKER_TIMEOUT}s; pass --harness or fix it")
    return json.loads(out.stdout.strip().splitlines()[-1])


def room_load(r, cfg, room, agent):
    """Live members per quota pool in this room (excluding the member being respawned)."""
    load = {}
    for key in r.scan_iter(match=store.k_member(room, "*")):
        name = key.rsplit(":", 1)[-1]
        member = r.hgetall(key)
        if name == agent or member.get("state") == "retired" or not member.get("harness"):
            continue
        if not r.exists(store.k_presence(room, name)):
            continue
        seat_pool = swarm_config.pool(cfg, member["harness"])
        load[seat_pool] = load.get(seat_pool, 0) + 1
    return load


def prefetch_scores(cfg, args, r):
    """Quota scores for an automatic pick, read before the locks are taken so a slow meter or picker never holds them.

    None when this spawn names its seat, or its room's mode may not need them (only never runs the picker)."""
    if args.harness or local.get_mode(r, args.room) in ("only", "prefer"):
        return None
    return headroom(cfg, args.role)


def pick_auto(cfg, args, r, now, scores=None):
    """The role band and headroom pick. Local seats join it as the room's mode and the config's hours allow."""
    mode, skip = local.get_mode(r, args.room), (args.room, args.agent)
    load = room_load(r, cfg, args.room, args.agent)
    if mode == "prefer":
        rows = local.status(r, cfg, skip)
        chosen = swarm_config.choose_local(cfg, args.role, local.scores_of(rows), args.model)
        if chosen:
            return chosen
        chosen = swarm_config.choose(cfg, args.role, scores if scores is not None else headroom(cfg, args.role), load)
        sys.stderr.write(local.fallback_note(args.room, cfg, rows, chosen))
        return chosen
    allowed, below = local.default_offer(cfg, args.role, now)
    offered = local.scores_of(local.status(r, cfg, skip)) if allowed else None
    known = scores if scores is not None else headroom(cfg, args.role)
    return swarm_config.choose(cfg, args.role, known, load, offered, below, args.model)


def pick_seat(cfg, args, r, now=None, scores=None):
    now = now or datetime.datetime.now()
    if local.get_mode(r, args.room) == "only":
        seat = local.pick_only(cfg, args, local.status(r, cfg, skip=(args.room, args.agent)))
    elif args.harness:
        local.check_named(r, cfg, args)
        entry = {} if args.model else swarm_config.band_model(cfg, args.role, args.harness)
        seat = {
            "harness": args.harness,
            "model": args.model or entry.get("model"),
            "effort": args.effort or entry.get("effort"),
        }
    elif args.model and "*" in args.model:
        raise SystemExit(f"swarm spawn: --model '{args.model}' needs --harness, because only codex seats resolve '*'")
    else:
        chosen = pick_auto(cfg, args, r, now, scores)
        seat = {
            "harness": chosen["harness"],
            "model": args.model or chosen["model"],
            "effort": args.effort or chosen["effort"],
        }
    return {**seat, "model": swarm_config.resolve_model(cfg, seat["harness"], seat["model"])}


@contextlib.contextmanager
def spawn_locks(r, cfg, args, now):
    """The room's spawn lock, then one lock per local pool in name order, so two rooms cannot both take a last slot.

    A spawn that cannot end on a local seat leaves the pools alone."""
    pool_keys = []
    if local.may_pick(cfg, args, local.get_mode(r, args.room), now):
        pool_keys = [store.k_pool_lock(pool) for pool in local.pools(cfg)]
    keys = [store.k_spawn_lock(args.room), *pool_keys]
    with contextlib.ExitStack() as stack:
        for key in keys:
            stack.enter_context(r.lock(key, timeout=60, blocking_timeout=60))
        yield


def state_dir(room):
    path = os.path.join(store.state_root(), room)
    os.makedirs(path, exist_ok=True)
    return path


def sandboxed():
    """True inside a macOS Seatbelt sandbox. Children inherit it and cannot drop it."""
    if sys.platform != "darwin":
        return False
    return ctypes.CDLL("/usr/lib/libSystem.B.dylib").sandbox_check(os.getpid(), None, 0) != 0


def refuse_if_sandboxed():
    if not sandboxed():
        return
    sys.stderr.write(
        "swarm spawn: running inside a sandbox, which every member would inherit; nothing was spawned. "
        "Re-run swarm spawn with the sandbox disabled.\n"
    )
    sys.exit(4)


def refuse_if_running(room, agent):
    try:
        pid = int(open(os.path.join(state_dir(room), f"{agent}.pid")).read().strip())
        os.kill(pid, 0)
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        return
    sys.stderr.write(f"swarm spawn: {agent} is already running in room={room} (pid {pid})\n")
    sys.exit(3)


def clear_stop_sentinel(room, agent):
    try:
        os.remove(os.path.join(state_dir(room), f"stop-{agent}"))
    except FileNotFoundError:
        pass


def join_or_rejoin(r, args, seat):
    """First spawn replays every post naming the member, and the newest SPAWN_BACKLOG group and `all` posts.

    A respawn keeps the existing cursor so work resumes where it stopped, clears any leftover stop sentinel, and
    advances replay_floor past earlier stop signals."""
    clear_stop_sentinel(args.room, args.agent)
    if r.exists(store.k_member(args.room, args.agent)):
        last = r.xrevrange(store.k_stream(args.room), count=1)
        fields = {
            "role": args.role,
            "track": args.track,
            "harness": seat["harness"],
            "model": seat["model"],
            "workspace": args.workspace,
            "replay_floor": last[0][0] if last else "0-0",
            "state": "waiting",
        }
        r.hset(store.k_member(args.room, args.agent), mapping={k: v for k, v in fields.items() if v})
        r.hdel(store.k_member(args.room, args.agent), "verified")
        if not seat["model"]:
            r.hdel(store.k_member(args.room, args.agent), "model")
        if args.group:
            r.sadd(store.k_groups(args.room, args.agent), *args.group)
        store.touch_presence(r, args.room, args.agent)
        return
    store.join_member(
        r,
        args.room,
        args.agent,
        replay=True,
        backlog=store.SPAWN_BACKLOG,
        groups=args.group,
        role=args.role,
        track=args.track,
        harness=seat["harness"],
        model=seat["model"],
        workspace=args.workspace,
    )


def post_brief(r, args):
    if not args.brief:
        return
    text = sys.stdin.read() if args.brief == "-" else open(args.brief).read()
    r.xadd(store.k_stream(args.room), store.make_fields(args.frm, "@" + args.agent, text.strip(), topic="brief"))


def start_worker(args, seat):
    log = os.path.join(state_dir(args.room), f"{args.agent}.log")
    argv = [
        sys.executable, "-m", "swarm",
        "--url", args.url,
        "--room", args.room,
        "worker", args.agent, seat["harness"],
    ]
    for flag, value in (("--model", seat["model"]), ("--effort", seat["effort"]), ("--workspace", args.workspace)):
        if value:
            argv += [flag, value]
    env = dict(os.environ, SWARM_REDIS_URL=args.url, SWARM_ROOM=args.room, SWARM_COORDINATOR=args.frm)
    if args.base:
        env["SWARM_BASE"] = args.base
    with open(log, "a") as out:
        proc = subprocess.Popen(
            argv,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    return proc.pid, log


def run_spawn(args):
    if not getattr(args, "room_given", False):
        sys.stderr.write("swarm spawn: --room is required (joining replays the room's broadcasts)\n")
        return 2
    refuse_if_sandboxed()
    refuse_if_running(args.room, args.agent)
    cfg = swarm_config.load()
    r = store.connect(args.url)
    # Pick and join under one per-room lock so parallel spawns see each other and spread across seats.
    now = datetime.datetime.now()
    scores = prefetch_scores(cfg, args, r)
    try:
        with spawn_locks(r, cfg, args, now):
            seat = pick_seat(cfg, args, r, now, scores)
            swarm_config.seat(cfg, seat["harness"])
            join_or_rejoin(r, args, seat)
    except local.Refused as exc:
        sys.stderr.write(f"swarm spawn: {exc}\n")
        return local.EXIT_REFUSED
    post_brief(r, args)
    pid, log = start_worker(args, seat)
    print(json.dumps({
        "agent": args.agent,
        "harness": seat["harness"],
        "model": seat["model"],
        "pid": pid,
        "log": log,
    }))
    return 0
