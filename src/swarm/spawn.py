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
import tempfile
import time

import redis

from swarm import config as swarm_config
from swarm import blocks, lenses, local, session_model, store
from swarm import headroom as swarm_headroom

PICKER_TIMEOUT = 20
LOCK_LIFE = 120  # a spawn's locks outlive the most it can do under them: the wait below, the picker and the probes
LOCK_WAIT = 50  # all the locks of one spawn together, so waiting never eats into a lock's life
SCORE_ATTEMPTS = 3
READ = object()  # pick_seat reads the room's mode itself unless it is handed the one read under the lock


class NeedScores(Exception):
    """The room's mode, read under the lock, needs quota scores that were not read first. Nothing was joined."""


class LockBusy(Exception):
    """Another spawn held a lock for longer than this one would wait. Nothing was joined."""


class SpawnValidationError(Exception):
    """Invalid spawn flag or capability combination (CLI exits 2)."""


def picker_scores(cfg):
    """The picker's last output line as a dict, or a failed picker: it timed out, exited non-zero or printed no JSON object."""
    try:
        out = subprocess.run(list(cfg["picker"]), capture_output=True, text=True, check=True, timeout=PICKER_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"swarm spawn: picker {cfg['picker']} took over {PICKER_TIMEOUT}s; pass --harness or fix it")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"swarm spawn: picker {cfg['picker']} exited {exc.returncode}; pass --harness or fix it")
    lines = out.stdout.strip().splitlines()
    try:
        scores = json.loads(lines[-1]) if lines else None
    except ValueError:
        scores = None
    if not isinstance(scores, dict):
        shown = lines[-1][:40] if lines else "nothing"
        raise SystemExit(f"swarm spawn: picker {cfg['picker']} must print a JSON object of scores as its last line, not {shown!r}")
    return scores


def headroom(cfg, role=None, *, model_override=None, needs_tools=False):
    """Every score that reaches a pick, from the picker or the built-in meters, checked by one validator."""
    if cfg["picker"]:
        scores = picker_scores(cfg)
    elif cfg.get("headroom") is None:
        return {}
    else:
        scores = swarm_headroom.scores(
            cfg,
            swarm_headroom.seats_in_band(cfg, role, model_override=model_override, needs_tools=needs_tools),
        )
    return swarm_config.clean_scores(scores, sys.stderr.write)


class RoomLoad(dict):
    """Live members per quota pool, live working/panel vendor counts by pool, and track writer vendors."""

    def __init__(self, *args, vendors=None, track_vendors=None, panel_vendors=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.vendors = vendors if vendors is not None else {}
        self.track_vendors = track_vendors if track_vendors is not None else set()
        self.panel_vendors = panel_vendors if panel_vendors is not None else {}


def room_load(r, cfg, room, agent, track=None):
    """Live members per quota pool, live working/panel members per vendor/pool, and vendors that wrote on `track`.

    Everything comes from the single member scan (no extra Redis reads under the spawn lock)."""
    load = RoomLoad()
    for key in r.scan_iter(match=store.k_member(room, "*")):
        name = key.rsplit(":", 1)[-1]
        member = r.hgetall(key)
        if name == agent:
            continue
        writer = swarm_config.is_writer_member(cfg, member)
        if track and member.get("track") == track and writer:
            member_vendor = swarm_config.vendor(cfg, member.get("harness"), member.get("model"))
            if member_vendor:
                load.track_vendors.add(member_vendor)
        if member.get("state") == "retired" or not member.get("harness"):
            continue
        if not r.exists(store.k_presence(room, name)):
            continue
        seat_pool = swarm_config.pool(cfg, member["harness"])
        load[seat_pool] = load.get(seat_pool, 0) + 1
        if writer and member.get("state") == "working":
            member_vendor = swarm_config.vendor(cfg, member["harness"], member.get("model"))
            if member_vendor:
                by_pool = load.vendors.setdefault(member_vendor, {})
                by_pool[seat_pool] = by_pool.get(seat_pool, 0) + 1
        if (
            member.get("role") != "coordinator"
            and swarm_config.is_readonly_role(cfg, member.get("role"))
            and (member.get("track") or "") == (track or "")
        ):
            member_vendor = swarm_config.vendor(cfg, member["harness"], member.get("model"))
            if member_vendor:
                by_pool = load.panel_vendors.setdefault(member_vendor, {})
                by_pool[seat_pool] = by_pool.get(seat_pool, 0) + 1
    return load


def prefetch_scores(cfg, args, r):
    """Quota scores for an automatic pick, read before any lock is taken, so a slow meter or picker never holds one.

    None when this spawn names its seat, or its room is local-only, where the picker never runs. A room whose mode changes
    before the lock is taken is handled by the caller: it leaves the locks and reads the scores again."""
    if args.harness or local.get_mode(r, args.room) == "only":
        return None
    needs_tools = bool(getattr(args, "lens_needs_tools", False))
    return headroom(cfg, args.role, model_override=args.model, needs_tools=needs_tools)


def pick_auto(cfg, args, r, now, mode, scores):
    """The role band and headroom pick. Local seats join it as the room's mode and the config's hours allow."""
    skip = (args.room, args.agent)
    load = room_load(r, cfg, args.room, args.agent, track=getattr(args, "track", None))
    vendor_load = getattr(load, "vendors", None)
    track_vendors = getattr(load, "track_vendors", None)
    panel_vendors = getattr(load, "panel_vendors", None)
    needs_tools = bool(getattr(args, "lens_needs_tools", False))
    if mode == "prefer":
        rows = local.status(r, cfg, skip)
        chosen = swarm_config.choose_local(cfg, args.role, local.scores_of(rows), args.model, needs_tools=needs_tools)
        if chosen:
            return chosen
        chosen = swarm_config.choose(
            cfg, args.role, scores, load, model_override=args.model,
            vendor_load=vendor_load, track_vendors=track_vendors,
            panel_vendors=panel_vendors, needs_tools=needs_tools,
        )
        sys.stderr.write(local.fallback_note(args.room, cfg, rows, chosen))
        return chosen
    allowed, below = local.default_offer(cfg, args.role, now)
    offered = local.scores_of(local.status(r, cfg, skip)) if allowed else None
    return swarm_config.choose(
        cfg, args.role, scores, load, offered, below, args.model, model_override=args.model,
        vendor_load=vendor_load, track_vendors=track_vendors,
        panel_vendors=panel_vendors, needs_tools=needs_tools,
    )


def pick_seat(cfg, args, r, now=None, mode=READ, scores=None):
    now = now or datetime.datetime.now()
    mode = local.get_mode(r, args.room) if mode is READ else mode
    needs_tools = bool(getattr(args, "lens_needs_tools", False))
    if args.harness and needs_tools:
        seat_cfg = swarm_config.seat(cfg, args.harness)
        if not swarm_config.has_tools(seat_cfg):
            label = getattr(args, "lens_label", None) or "active"
            raise SpawnValidationError(
                f"swarm spawn: seat {args.harness!r} has no filesystem/shell tools, which lens {label!r} requires"
            )
    if mode == "only":
        seat = local.pick_only(cfg, args, local.status(r, cfg, skip=(args.room, args.agent)), needs_tools=needs_tools)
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
        if scores is None:
            raise NeedScores
        chosen = pick_auto(cfg, args, r, now, mode, scores)
        seat = {
            "harness": chosen["harness"],
            "model": args.model or chosen["model"],
            "effort": args.effort or chosen["effort"],
        }
    model = swarm_config.resolve_model(cfg, seat["harness"], seat["model"])
    if args.harness:
        if found := blocks.find(swarm_config.block_keys(cfg, args.harness, model)):
            key, mark = found
            raise SystemExit(
                f"swarm spawn: {key.description} blocked: {mark.reason}. "
                f"To retry manually, run swarm unblock {args.harness}."
            )
    return {**seat, "model": model}


@contextlib.contextmanager
def held(r, key, deadline, label):
    """One lock, waited for until the shared deadline. A lock that expired by the time it is released is not an error:
    the work under it is done, and failing here would leave a joined member with no worker."""
    lock = r.lock(key, timeout=LOCK_LIFE)
    if not lock.acquire(blocking_timeout=max(0.05, deadline - time.monotonic())):
        raise LockBusy(label)
    try:
        yield
    finally:
        with contextlib.suppress(redis.exceptions.LockError):
            lock.release()


@contextlib.contextmanager
def spawn_locks(r, cfg, args, now):
    """The room's spawn lock, then the room's mode read once inside it, then one lock per local pool in name order, so two
    rooms cannot both take a last slot. Yields the mode. A spawn that cannot end on a local seat leaves the pools alone."""
    deadline = time.monotonic() + LOCK_WAIT
    with held(r, store.k_spawn_lock(args.room), deadline, f"room {args.room}"):
        mode = local.get_mode(r, args.room)
        pools = local.pools(cfg) if local.may_pick(cfg, args, mode, now) else []
        with contextlib.ExitStack() as stack:
            for pool in pools:
                stack.enter_context(held(r, store.k_pool_lock(pool), deadline, f"pool {pool}"))
            yield mode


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


def join_or_rejoin(r, args, seat, *, preserve_stop=False):
    """First spawn replays every post naming the member, and the newest SPAWN_BACKLOG group and `all` posts.

    A respawn keeps the existing cursor so work resumes where it stopped, clears any leftover stop sentinel, and
    advances replay_floor past earlier stop signals. With `preserve_stop=True` (used by failover), any stop
    sentinel and existing replay_floor are kept so an in-flight `swarm stop` or `swarm done` is never lost."""
    if not preserve_stop:
        clear_stop_sentinel(args.room, args.agent)
    auto_seat = not getattr(args, "harness", None) and not getattr(args, "model", None)
    lens_label = getattr(args, "lens_label", None) or ""
    lens_needs_tools = bool(getattr(args, "lens_needs_tools", False))
    no_snapshot = bool(getattr(args, "no_snapshot", False))
    member = store.k_member(args.room, args.agent)
    if r.exists(member):
        fields = {
            "role": args.role,
            "track": args.track,
            "harness": seat["harness"],
            "model": seat["model"],
            "workspace": args.workspace,
            "state": "waiting",
        }
        if not preserve_stop:
            last = r.xrevrange(store.k_stream(args.room), count=1)
            fields["replay_floor"] = last[0][0] if last else "0-0"
        if auto_seat:
            fields["auto_seat"] = "1"
        if lens_label:
            fields["lens"] = lens_label
        if lens_needs_tools:
            fields["lens_needs_tools"] = "1"
        if no_snapshot:
            fields["no_snapshot"] = "1"
        previous_seat, failure_id = r.hmget(member, "harness", "failure_id")
        pipe = r.pipeline()
        pipe.hset(member, mapping={k: v for k, v in fields.items() if v})
        drop = ["verified", *store.FAILURE_FIELDS, *store.SESSION_FIELDS]
        if not auto_seat:
            drop.append("auto_seat")
        if not lens_needs_tools:
            drop.append("lens_needs_tools")
        if not no_snapshot:
            drop.append("no_snapshot")
        pipe.hdel(member, *drop)
        if failure_id or previous_seat != seat["harness"]:
            pipe.hdel(member, "doing")
        pipe.execute()
        if not seat["model"]:
            r.hdel(member, "model")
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
    extra = {}
    if auto_seat:
        extra["auto_seat"] = "1"
    if lens_label:
        extra["lens"] = lens_label
    if lens_needs_tools:
        extra["lens_needs_tools"] = "1"
    if no_snapshot:
        extra["no_snapshot"] = "1"
    if extra:
        r.hset(member, mapping=extra)


def post_brief(r, args):
    if not args.brief:
        return
    text = sys.stdin.read() if args.brief == "-" else open(args.brief).read()
    r.xadd(store.k_stream(args.room), store.make_fields(args.frm, "@" + args.agent, text.strip(), topic="brief"))


def launch_worker(args, seat, *, extra_env=None):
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
    if extra_env:
        env.update(extra_env)
    with open(log, "a") as out:
        proc = subprocess.Popen(
            argv,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    return proc, log


def start_worker(args, seat):
    proc, log = launch_worker(args, seat)
    return proc.pid, log


def _write_lens_file(room, agent, body):
    """Atomically write `<state_dir>/<room>/<agent>.lens` after seat selection succeeds."""
    directory = state_dir(room)
    dest = os.path.join(directory, f"{agent}.lens")
    fd, tmp_path = tempfile.mkstemp(prefix=f".{agent}.lens.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
        os.replace(tmp_path, dest)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _resolve_spawn_options(cfg, args, r):
    """Resolve --lens, --role inheritance/promotion, and --no-snapshot before score prefetch.

    Returns None on success or an error message (caller prints to stderr and exits 2).
    """
    lens_spec = getattr(args, "lens", None)
    resolved_lens = None
    if lens_spec:
        try:
            resolved_lens = lenses.resolve_lens(lens_spec)
        except lenses.LensError as exc:
            return str(exc)

    existing = r.hgetall(store.k_member(args.room, args.agent))
    if not existing:
        lens_label = resolved_lens.label if resolved_lens else ""
        lens_needs_tools = resolved_lens.needs_tools if resolved_lens else False
        lens_body = resolved_lens.body if resolved_lens else None
        if args.role is None:
            args.role = resolved_lens.min_role if resolved_lens else "worker"
        no_snapshot = bool(getattr(args, "no_snapshot", False))
    else:
        if resolved_lens:
            lens_label = resolved_lens.label
            lens_needs_tools = resolved_lens.needs_tools
            lens_body = resolved_lens.body
            if args.role is None:
                args.role = resolved_lens.min_role
        else:
            lens_label = existing.get("lens") or ""
            lens_needs_tools = existing.get("lens_needs_tools") == "1"
            lens_body = None
            if args.role is None:
                args.role = existing.get("role") or "worker"
        no_snapshot = bool(getattr(args, "no_snapshot", False)) or (existing.get("no_snapshot") == "1")

    if (resolved_lens or lens_label) and not swarm_config.is_readonly_role(cfg, args.role):
        return (
            f"--lens cannot be used with writing role {args.role!r}; "
            "use a read-only role such as 'verifier' or 'verifier-lite'"
        )

    if resolved_lens and resolved_lens.min_role == "verifier" and args.role == "verifier-lite":
        if not swarm_config.is_readonly_role(cfg, "verifier"):
            return (
                f"lens {resolved_lens.label!r} promotes 'verifier-lite' to 'verifier', "
                "but role 'verifier' is configured as a writing role (set writes: false)"
            )
        args.role = "verifier"
        if getattr(args, "harness", None) or getattr(args, "model", None):
            sys.stderr.write(
                f"swarm spawn: lens {resolved_lens.label!r} requires role 'verifier'; "
                "promoted from 'verifier-lite' (explicit --harness/--model override respected)\n"
            )
        else:
            sys.stderr.write(
                f"swarm spawn: lens {resolved_lens.label!r} requires role 'verifier'; "
                "promoted from 'verifier-lite'\n"
            )

    args.lens_label = lens_label
    args.lens_needs_tools = lens_needs_tools
    args.no_snapshot = no_snapshot
    args.lens_body = lens_body
    return None


def pick_and_join(cfg, args, r, now):
    """Pick and join under the locks, so parallel spawns see each other and spread across seats. The scores come first, outside
    every lock; if the mode read under the lock turns out to need scores that were skipped, leave the locks and read them."""
    for _ in range(SCORE_ATTEMPTS):
        scores = prefetch_scores(cfg, args, r)
        try:
            with spawn_locks(r, cfg, args, now) as mode:
                seat = pick_seat(cfg, args, r, now, mode, scores)
                swarm_config.seat(cfg, seat["harness"])
                lens_body = getattr(args, "lens_body", None)
                if lens_body is not None:
                    _write_lens_file(args.room, args.agent, lens_body)
                join_or_rejoin(r, args, seat)
            return seat
        except NeedScores:
            continue
    raise NeedScores


def failover_pick_and_join(cfg, args, r, now, current_seat):
    """Pick another seat for a blocked role-spawned member using the spawn path and its locks.

    Scores are prefetched outside every lock. Returns (seat, old_member) if another seat won and Redis
    was updated, or (None, None) when the pick is the same seat or no seat qualifies."""
    for _ in range(SCORE_ATTEMPTS):
        scores = prefetch_scores(cfg, args, r)
        try:
            with spawn_locks(r, cfg, args, now) as mode:
                try:
                    seat = pick_seat(cfg, args, r, now, mode, scores)
                except (SystemExit, local.Refused, SpawnValidationError):
                    return None, None
                if seat["harness"] == current_seat:
                    return None, None
                swarm_config.seat(cfg, seat["harness"])
                member_key = store.k_member(args.room, args.agent)
                old_member = r.hgetall(member_key)
                join_or_rejoin(r, args, seat, preserve_stop=True)
                r.hset(member_key, "failover_at", str(time.time()))
            return seat, old_member
        except NeedScores:
            continue
    raise NeedScores


def run_spawn(args):
    if not getattr(args, "room_given", False):
        sys.stderr.write("swarm spawn: --room is required (joining replays the room's broadcasts)\n")
        return 2
    refuse_if_sandboxed()
    refuse_if_running(args.room, args.agent)
    cfg = swarm_config.load()
    r = store.connect(args.url)
    if err := _resolve_spawn_options(cfg, args, r):
        sys.stderr.write(f"swarm spawn: {err}\n")
        return 2
    now = datetime.datetime.now()
    try:
        seat = pick_and_join(cfg, args, r, now)
    except SpawnValidationError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    except local.Refused as exc:
        sys.stderr.write(f"swarm spawn: {exc}\n")
        return local.EXIT_REFUSED
    except LockBusy as exc:
        sys.stderr.write(f"swarm spawn: another spawn holds the lock for {exc} and did not let go within {LOCK_WAIT}s; nothing was joined, run it again\n")
        return 1
    except NeedScores:
        sys.stderr.write(f"swarm spawn: the mode of room {args.room} kept changing; nothing was joined, run it again\n")
        return 1
    post_brief(r, args)
    session_model.sync_caller_session(r, args.room, args.frm)
    pid, log = start_worker(args, seat)
    out = {
        "agent": args.agent,
        "harness": seat["harness"],
        "model": seat["model"],
        "pid": pid,
        "log": log,
    }
    if getattr(args, "lens_label", None):
        out["lens"] = args.lens_label
    print(json.dumps(out))
    return 0
