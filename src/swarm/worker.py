"""Run one swarm member: sleep on Redis Streams, wake a seat (claude, codex, omp, agy, cmd) when addressed.

The member must already have joined the room (`swarm spawn` joins with a capped replay); the worker never re-joins,
so a brief posted before it started is still delivered. Each wake:
  state=working (heartbeat keeps presence alive) -> run seat with new posts on stdin ->
  record tokens/cost -> auto-post output if the seat didn't post -> state=waiting.
Exit 0 on __SHUTDOWN__, coordinator `--kind done`, or stop file; exit 3 when this id is already running.
"""
import contextlib
from copy import copy
from dataclasses import dataclass
import glob
import importlib.resources
import json
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import redis

from swarm import config as swarm_config
from swarm import blocks, rates, store

AUTO = "auto"
ECHO = store.ECHO
SILENT_REPLY = "NO_REPLY"
# Usage these seats report as a running total for the whole session, so a resumed turn repeats the earlier ones.
SESSION_TOTALS = {"claude": ("cost",), "codex": ("in", "cached", "out"), "agy": ("in", "cached", "out")}
RESUME_FAILED = ("no conversation found", "session not found", "could not resume", "no session")
AGY_NOTE = (
    "You cannot run tools or read files in this seat: do not call any tool. Everything you can see is in "
    "this prompt, including the workspace snapshot at the end. Your whole reply is posted to the board for you."
)
SNAPSHOT_LIMIT = 60_000
MODEL_POLL_SECS = 1
MODEL_RECHECK_SECS = 15
EXIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
STOP_GRACE_SECS = 5
PROBE_TIMEOUT = 120
ACCOUNT_READ_TIMEOUT = 8
STALL_ALERT_TIMEOUT = 10
MACOS_STALL_ALERT = (
    "/usr/bin/osascript", "-e",
    'on run argv\ndisplay notification (item 1 of argv) with title "Swarm stalled"\nend run',
)
PROBE_CLEANUP_TIMEOUT = 4
CLAUDE_USAGE = re.compile(r"^Current (?:session|week \([^)]*\)): \d+% used\b", re.M)
CODEX_WORKSPACE_DEPLETED = "workspace_owner_credits_depleted"
CUT_OFF_NOTE = (
    "Your last turn on these posts was cut off when your worker was stopped. Check what you already did "
    "(commits, pushes, posts) before you repeat any of it.\n\n"
)
BASE_CANDIDATES = ("@{upstream}", "origin/HEAD", "origin/main", "origin/master", "main", "master")


def default_worker_prompt():
    try:
        return importlib.resources.files("swarm").joinpath("prompts", "worker.md").read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError):
        return ""


@dataclass(frozen=True)
class LocalBlock:
    original: blocks.Mark | None
    mark: blocks.Mark | None
    due: float


class Worker:
    def __init__(self, args, cfg):
        self.cfg = cfg
        self.agent = args.agent
        self.harness = args.harness
        self.seat = swarm_config.seat(cfg, args.harness)
        self.block_keys = swarm_config.block_keys(cfg, args.harness, args.model)
        self.block_scan = None
        self.local_blocks = {}
        self.replay_cursor = None
        self.replay_posts = []
        self.probing = False
        self.probe_thread = None
        self.alert_thread = None
        self.next_stall_check = 0
        self.alert_command = cfg["alert_command"] or (MACOS_STALL_ALERT if sys.platform == "darwin" else None)
        self.probe_cancelled = threading.Event()
        self.claude_flags = cfg["claude_flags"]
        self.rates = cfg["rates"]
        self.model = args.model
        self.effort = args.effort
        self.workspace = args.workspace
        self.url = getattr(args, "url", None) or store.default_url()
        self.room = getattr(args, "room", None) or store.default_room()
        self.r = store.connect(self.url)
        self.role = "worker"
        self.state_dir = os.path.join(store.state_root(), self.room)
        self.coordinator = os.environ.get("SWARM_COORDINATOR", "coordinator")
        self.wait_secs = max(0.05, float(os.environ.get("SWARM_WAIT_SECS", "60")))
        self.heartbeat_secs = float(os.environ.get("SWARM_HEARTBEAT_SECS", "30"))
        self.seat_timeout = float(os.environ.get("SWARM_SEAT_TIMEOUT", "7200"))
        os.makedirs(self.state_dir, exist_ok=True)
        self.recovering = os.path.exists(self.path("block-replay"))

    # ---- files: pid lock, session id, stop sentinels -------------------------

    def path(self, name):
        return os.path.join(self.state_dir, f"{self.agent}.{name}")

    def lock(self):
        pid_file = self.path("pid")
        try:
            other = int(open(pid_file).read().strip())
            os.kill(other, 0)
            sys.stderr.write(f"swarm worker: {self.agent} already running as pid {other}\n")
            sys.exit(3)
        except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
            pass
        with open(pid_file, "w") as f:
            f.write(str(os.getpid()))

    def unlock(self):
        try:
            os.remove(self.path("pid"))
        except FileNotFoundError:
            pass

    def session(self):
        try:
            return open(self.path("session")).read().strip()
        except FileNotFoundError:
            return ""

    def save_session(self, sid):
        if sid:
            with open(self.path("session"), "w") as f:
                f.write(sid)

    def drop_session(self):
        try:
            os.remove(self.path("session"))
        except FileNotFoundError:
            pass

    def session_totals(self):
        try:
            saved = json.loads(read_text(self.path("usage")))
            return saved["session"], {f: float(v) for f, v in saved["totals"].items()}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return "", {}

    def turn_usage(self, parsed, resumed):
        """`parsed` with session running totals cut down to this turn's share.

        A session resumed with no saved baseline counts as zero once: its total includes turns already recorded."""
        totals = SESSION_TOTALS.get(self.seat["kind"])
        sid = parsed["session"]
        if not totals or not sid:
            return parsed
        fields = [f for f in totals if parsed[f]]
        saved_sid, known = self.session_totals()
        if saved_sid != sid:
            known = {}
        default = None if sid == resumed != saved_sid else 0
        if default is None and not fields:
            return parsed
        usage = dict(parsed)
        for field in fields:
            share = turn_share(parsed[field], known.get(field, default))
            usage[field] = share if field == "cost" else int(share)
        with open(self.path("usage"), "w") as f:
            json.dump({"session": sid, "totals": {**known, **{f: parsed[f] for f in fields}}}, f)
        return usage

    def should_stop(self):
        return any(os.path.exists(os.path.join(self.state_dir, n)) for n in ("stop-all", f"stop-{self.agent}"))

    # ---- store ---------------------------------------------------------------

    def set_state(self, state, doing=None):
        pipe = self.r.pipeline()
        self.queue_state(pipe, state, doing)
        pipe.execute()

    def queue_state(self, pipe, state, doing):
        now = store.now_iso()
        fields = {"state": state, "state_at": now}
        if doing is not None:
            fields["doing"] = doing
        pipe.hset(store.k_member(self.room, self.agent), mapping=fields)
        pipe.set(store.k_presence(self.room, self.agent), now, ex=store.PRESENCE_TTL)

    def wait(self):
        """Return (posts for this member, cursor to commit once handled).

        Unrelated posts advance the cursor immediately; posts for this member are committed only after the wake
        completes, so a worker killed mid-wake receives them again on respawn.
        """
        deadline = time.monotonic() + self.wait_secs
        while time.monotonic() < deadline:
            store.touch_presence(self.r, self.room, self.agent)
            delivered, last_seen = store.read_from_cursor(
                self.r, self.room, self.agent, block_ms=store.BLOCK_CHUNK_MS, cursor=self.replay_cursor,
            )
            delivered = [m for m in delivered if m["kind"] != ECHO or store.is_stop(m)]
            if delivered:
                return delivered, last_seen
            if last_seen:
                if self.replay_cursor is not None:
                    self.replay_cursor = last_seen
                else:
                    self.commit(last_seen)
        return [], None

    def commit(self, cursor):
        self.r.set(store.k_cursor(self.room, self.agent), cursor)

    def post(self, to, body, kind="msg"):
        self.r.xadd(store.k_stream(self.room), store.make_fields(self.agent, to, body, kind=kind))

    def record_usage(self, usage):
        key = store.k_member(self.room, self.agent)
        pipe = self.r.pipeline()
        pipe.hincrby(key, "tokens_in", usage["in"])
        pipe.hincrby(key, "tokens_cached", usage["cached"])
        pipe.hincrby(key, "tokens_out", usage["out"])
        pipe.hincrby(key, "turns", 1)
        cost = usage["cost"]
        if cost is None:
            cost = self.estimated_cost(usage) or None
            if cost:
                pipe.hset(key, "cost_estimated", "1")
        if cost is not None:
            pipe.hincrbyfloat(key, "cost_usd", cost)
        pipe.execute()

    def estimated_cost(self, usage):
        """List price of a turn whose seat reports tokens but no cost, or None for a local or unknown model."""
        if self.seat.get("local"):
            return None
        model = self.r.hget(store.k_member(self.room, self.agent), "model") or self.model
        rate = rates.lookup(model, self.rates)
        return rate and rates.cost(rate, usage["in"], usage["cached"], usage["out"])

    # ---- one wake ------------------------------------------------------------

    def heartbeat(self, done):
        while not done.wait(self.heartbeat_secs):
            with contextlib.suppress(redis.RedisError):
                store.touch_presence(self.r, self.room, self.agent)

    def run_seat(self, prompt):
        sid = self.session()
        result = self.invoke(prompt, sid)
        if result.returncode and sid and not self.fatal(result) and resume_failed(result.stderr):
            self.drop_session()
            note = f"Your previous session could not be resumed. Run `swarm --room {self.room} tail -n 20` to catch up.\n\n"
            result = self.invoke(note + prompt, "")
        return result

    def invoke(self, prompt, sid):
        argv, stdin, env = SEATS[self.seat["kind"]](self, prompt, sid)
        try:
            with tempfile.TemporaryDirectory(prefix="swarm-seat-") as folder:
                return self.run_watched(argv, stdin, env, folder)
        except OSError as exc:
            return failed(argv, 127, f"could not start the seat: {type(exc).__name__}: {exc}")

    def run_watched(self, argv, stdin, env, folder):
        """Run the seat with its streams in files, so a big prompt or a grandchild holding a pipe cannot hang us.

        The model the seat reports reaches the board while it works. The seat is killed after SWARM_SEAT_TIMEOUT
        seconds without output, and whatever it printed until then is kept."""
        paths = {name: os.path.join(folder, name) for name in ("stdin", "stdout", "stderr")}
        with open(paths["stdin"], "w") as f:
            f.write(stdin or "")
        done = threading.Event()
        watcher = threading.Thread(target=self.watch_model, args=(paths["stdout"], done), daemon=True)
        with open(paths["stdin"]) as sin, open(paths["stdout"], "w") as sout, open(paths["stderr"], "w") as serr:
            proc = None
            try:
                with exit_signals_held():
                    proc = subprocess.Popen(
                        argv, stdin=sin, stdout=sout, stderr=serr, env=env, cwd=self.workspace, start_new_session=True
                    )
                watcher.start()
                idle = self.wait_until_idle(proc, [paths["stdout"], paths["stderr"]])
            except (SystemExit, KeyboardInterrupt):
                if proc:
                    stop(proc)
                with contextlib.suppress(Exception):  # nothing may replace the exit
                    self.keep_cut_off_turn(read_text(paths["stdout"]))
                raise
            finally:
                if proc:
                    kill(proc)
                done.set()
                if watcher.is_alive():
                    watcher.join()
        stdout, stderr = read_text(paths["stdout"]), read_text(paths["stderr"])
        self.record_model(paths["stdout"])
        if idle:
            return subprocess.CompletedProcess(argv, 124, stdout, self.idle_message() + stderr[-500:])
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)

    def keep_cut_off_turn(self, stdout):
        """Save what a stopped turn printed, so the respawned worker resumes it and knows the turn may be half done."""
        with open(self.path("cut-off"), "w"):
            pass
        self.record_turn(stdout, self.session())

    def record_turn(self, stdout, resumed, *, save=True):
        parsed = parse_output(stdout)
        if save:
            self.save_session(parsed["session"] or self.created_session())
        self.record_usage(self.turn_usage(parsed, resumed))
        return parsed

    def created_session(self):
        if self.seat["kind"] == "omp":
            folder = self.path("omp")
            if next(glob.iglob(os.path.join(folder, "**", "*.jsonl"), recursive=True), None):
                return folder
        return ""

    def take_cut_off_note(self):
        try:
            os.remove(self.path("cut-off"))
        except FileNotFoundError:
            return ""
        return CUT_OFF_NOTE

    def idle_message(self):
        return f"seat printed nothing for {self.seat_timeout:.0f}s (SWARM_SEAT_TIMEOUT)\n"

    def wait_until_idle(self, proc, outputs):
        """Wait for the seat to exit. True when it wrote nothing to `outputs` for the whole limit."""
        limit = self.seat_timeout
        poll = min(5, limit / 4) if limit > 0 else 5
        seen, last_output = output_size(outputs), time.monotonic()
        while True:
            try:
                proc.wait(timeout=poll)
                return False
            except subprocess.TimeoutExpired:
                pass
            size, now = output_size(outputs), time.monotonic()
            if size != seen:
                seen, last_output = size, now
            elif limit > 0 and now - last_output >= limit:
                return True

    def watch_model(self, out_path, done):
        delay = MODEL_POLL_SECS
        while not done.wait(delay):
            if self.record_model(out_path):
                delay = MODEL_RECHECK_SECS

    def record_model(self, out_path):
        """Label the card. A failure here must not cost the turn its result."""
        try:
            model = observed_model(out_path)
            if model:
                self.r.hset(store.k_member(self.room, self.agent), "model", model)
            return model
        except (redis.RedisError, OSError, AttributeError, TypeError):
            return ""

    def wake(self, msgs):
        self.set_state("working", doing="")
        head = self.stream_head()
        resumed = self.session()
        stop = threading.Event()
        threading.Thread(target=self.heartbeat, args=(stop,), daemon=True).start()
        try:
            prompt = self.take_cut_off_note() + self.render(msgs)
            started_at = time.time()
            result = self.run_seat(prompt)
        finally:
            stop.set()
        if fatal := self.fatal(result):
            self.remember_fatal(fatal)
            try:
                self.record_turn(result.stdout, resumed, save=bool(resumed))
            except (OSError, ValueError, redis.RedisError) as exc:
                print(f"swarm worker: cannot record blocked turn: {exc}", file=sys.stderr)
            return False
        if not result.returncode:
            self.clear_blocks(started_at)
        parsed = self.record_turn(result.stdout, resumed)
        if result.returncode:
            self.report_crash(result)
        elif self.replies_on_stdout() or not self.posted_since(head):
            raw = "" if parsed["session"] else result.stdout
            body = (parsed["text"] or raw or "").strip()
            if not is_silent_reply(body):
                self.post(senders(msgs), body or "(no output)", kind=auto_kind(msgs))
        self.set_state("waiting")
        return None if result.returncode and self.recovering else True

    def fatal(self, result):
        return blocks.classify(self.seat["kind"], result.returncode, result.stdout, result.stderr)

    def remember_fatal(self, fatal):
        auth, billing, plan = self.block_keys
        key = {"auth": auth, "billing": billing, "plan": plan}[fatal.code]
        default, cap = self.probe_timing(fatal.code)
        mark = blocks.Mark.new(fatal, default=default, cap=cap)
        local = self.local_blocks.get(key)
        original = local.original if local else None
        try:
            renewed = original is not None and local.mark is None and blocks.renew(key, original, mark)
            if not renewed:
                blocks.record(key, mark)
        except OSError:
            self.keep_local_block(key, original, mark)
        else:
            self.local_blocks.pop(key, None)
        self.preserve_replay()
        try:
            with open(self.path("cut-off"), "w"):
                pass
        except OSError as exc:
            print(f"swarm worker: cannot save cut-off note: {exc}", file=sys.stderr)

    def preserve_replay(self):
        if self.recovering:
            return
        self.recovering = True
        with contextlib.suppress(OSError):
            with open(self.path("block-replay"), "a"):
                pass

    def clear_blocks(self, started_at):
        for key in self.block_keys:
            mark = blocks.read(key)
            if mark and mark.created_at < started_at:
                with contextlib.suppress(OSError):
                    blocks.remove(key, expected=mark)

    def stream_head(self):
        last = self.r.xrevrange(store.k_stream(self.room), count=1)
        return last[0][0] if last else "0-0"

    def posted_since(self, head):
        entries = self.r.xrange(store.k_stream(self.room), f"({head}", "+")
        return any(fields.get("from") == self.agent for _, fields in entries)

    def replies_on_stdout(self):
        return (self.seat["kind"] == "agy" and not swarm_config.writes(self.seat)) or os.environ.get("SWARM_SEAT_REPLY") == "stdout"

    def report_crash(self, result):
        structured = blocks.structured_errors(self.seat["kind"], result.stdout)
        details = structured[-1] if structured else ""
        tail = (result.stderr or (result.stdout if not structured else "") or "").strip()[-800:]
        report = "\n".join(dict.fromkeys(filter(None, (details, tail))))
        self.post(
            self.coordinator,
            f"{self.agent}: seat `{self.harness}` exited {result.returncode}.\n{report}",
            kind="system",
        )
        self.set_state("waiting", doing=f"crashed (exit {result.returncode})")

    def render(self, msgs):
        lines = [f"New posts for you on the swarm board (room {self.room}), oldest first:", ""]
        for m in msgs:
            topic = f" [{m['topic']}]" if m["topic"] else ""
            lines += [f"--- {m['id']} from {m['from']} to {m['to']}{topic}", m["body"], ""]
        lines.append(f"Reply on the board: swarm --room {self.room} send --from {self.agent} --to <who> -")
        return "\n".join(lines)

    def system_prompt(self):
        text = default_worker_prompt()
        if not text:
            return ""
        return (
            text.replace("{AGENT}", self.agent)
            .replace("{ROOM}", self.room)
            .replace("{COORDINATOR}", self.coordinator)
        )

    # ---- main loop -----------------------------------------------------------

    def run(self):
        self.lock()
        try:
            return self.loop()
        finally:
            self.probe_cancelled.set()
            for thread in (self.probe_thread, self.alert_thread):
                if thread:
                    thread.join(timeout=PROBE_CLEANUP_TIMEOUT + 1)
            self.unlock()

    def stop_reason(self):
        for name in (f"stop-{self.agent}", "stop-all"):
            path = os.path.join(self.state_dir, name)
            try:
                text = open(path).read().strip()
            except OSError:
                continue
            return (text.splitlines() or ["stopped"])[0][:200]
        return "stopped"

    def loop(self):
        while not self.should_stop():
            self.check_stall()
            found = self.current_block()
            try:
                finished = self.wait_blocked(*found) if found else self.wait_ready()
                if finished:
                    return self.retire(finished)
            except redis.RedisError:
                if not found and self.block_scan is None and not self.recovering:
                    raise
                time.sleep(min(1, self.wait_secs))
        with contextlib.suppress(redis.RedisError):
            self.set_state("retired", doing=self.stop_reason())
        return 0

    def check_stall(self):
        now = time.monotonic()
        if not self.alert_command or now < self.next_stall_check or (self.alert_thread and self.alert_thread.is_alive()):
            return
        self.next_stall_check = now + self.wait_secs
        try:
            episode = store.stalled_room(self.r, self.room, self.cfg["stall_minutes"])
            if not episode or not store.claim_stall_alert(self.r, self.room, episode[0]):
                return
        except redis.RedisError:
            return
        latest, reasons = episode
        lines = [f"Swarm room {self.room} stalled after a worker failure at {store.iso_from_ms(store.ms_of(latest))}."]
        for agent, reason in sorted(reasons.items()):
            lines.append(f"{agent}: {store.terminal_text(reason).strip()[:400]}")
        self.alert_thread = threading.Thread(target=self.send_stall_alert, args=("\n".join(lines),))
        self.alert_thread.start()

    def send_stall_alert(self, message):
        command = self.alert_command
        env = dict(os.environ, SWARM_ALERT_TEXT=message)
        argv = (*command, message) if command is MACOS_STALL_ALERT else command
        try:
            with isolated_process(
                argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            ) as proc:
                if not self.wait_for_alert(proc, message):
                    return
                if not proc.returncode:
                    return
                detail = f"exited {proc.returncode}"
        except FileNotFoundError:
            detail = f"missing command {command[0]}"
        except subprocess.TimeoutExpired:
            detail = f"timeout after {STALL_ALERT_TIMEOUT} seconds"
        except OSError as exc:
            detail = str(exc)
        body = f"{self.agent}: stall alert command failed ({detail})."
        fields = store.make_fields(self.agent, self.coordinator, body, kind="system", topic=store.STALL_ALERT_TOPIC)
        with contextlib.suppress(redis.RedisError):
            self.r.xadd(store.k_stream(self.room), fields)

    def wait_for_alert(self, proc, message):
        deadline = time.monotonic() + STALL_ALERT_TIMEOUT
        payload = message.encode()
        while not self.probe_cancelled.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, STALL_ALERT_TIMEOUT)
            try:
                proc.communicate(payload, timeout=min(remaining, 0.1))
                return True
            except subprocess.TimeoutExpired:
                payload = None
        return False

    def wait_ready(self):
        if self.block_scan is not None:
            pipe = self.r.pipeline()
            body = f"{self.agent}: {self.harness} unblocked."
            pipe.xadd(store.k_stream(self.room), store.make_fields(self.agent, self.coordinator, body, kind="system"))
            self.queue_state(pipe, "waiting", doing="")
            pipe.execute()
            self.block_scan = None
        else:
            state = self.r.hget(store.k_member(self.room, self.agent), "state")
            if state == "blocked":
                self.preserve_replay()
            if state != "waiting":
                self.set_state("waiting")
        msgs, cursor = self.wait()
        if finished := next((m for m in reversed(msgs) if self.ends_swarm(m)), None):
            self.commit(cursor)
            return finished
        if msgs and self.current_block() is None:
            self.handle_posts(msgs, cursor)
        return None

    def handle_posts(self, msgs, cursor):
        outcome = self.wake_safely(self.replay_posts + msgs)
        if outcome is None:
            self.replay_posts.extend(msgs)
            self.replay_cursor = cursor
            return
        self.replay_posts.clear()
        self.replay_cursor = None
        if outcome:
            self.commit(cursor)
            self.recovering = False
            with contextlib.suppress(OSError):
                os.unlink(self.path("block-replay"))

    def retire(self, finished):
        first_line = (finished["body"].strip().splitlines() or [""])[0][:200]
        self.set_state("retired", doing=first_line)
        return 0

    def wait_blocked(self, key, mark):
        if self.block_scan is None:
            self.announce_block(key, mark)
        store.touch_presence(self.r, self.room, self.agent)
        msgs, seen = store.read_from_cursor(
            self.r, self.room, self.agent, cursor=self.block_scan,
            block_ms=int(1000 * min(store.BLOCK_CHUNK_MS / 1000, self.wait_secs)),
            kinds=("done",),
        )
        if seen:
            self.block_scan = seen
        finished = next((m for m in reversed(msgs) if self.ends_swarm(m)), None)
        if not finished and not self.should_stop():
            self.maybe_probe(key, mark)
        return finished

    def announce_block(self, key, mark):
        self.preserve_replay()
        member_key = store.k_member(self.room, self.agent)
        state, doing, role = self.r.hmget(member_key, "state", "doing", "role")
        self.role = role or "worker"
        cursor = self.r.get(store.k_cursor(self.room, self.agent)) or "0-0"
        pipe = self.r.pipeline()
        if (state, doing) != ("blocked", mark.reason):
            retry = store.iso_from_ms(int(mark.next_probe_at * 1000))
            body = f"{self.agent}: {self.harness} blocked ({mark.code}, {key.description}). {mark.reason}"
            if key in self.local_blocks:
                body += " The block mark was not saved."
            body += f" Next probe at {retry}. To retry manually, run swarm unblock {self.harness}."
            pipe.xadd(store.k_stream(self.room), store.make_fields(self.agent, self.coordinator, body, kind="blocked"))
        self.queue_state(pipe, "blocked", doing=mark.reason)
        pipe.execute()
        self.block_scan = cursor

    def current_block(self):
        for key in self.block_keys:
            disk = blocks.read(key)
            local = self.local_blocks.get(key)
            if local is not None:
                if disk == local.original or (disk is None and key.path.is_file()):
                    if local.mark is not None:
                        return key, local.mark
                    continue
                self.local_blocks.pop(key, None)
            if disk is not None:
                return key, disk
        return None

    def keep_local_block(self, key, original, mark):
        due = time.monotonic() + mark.delay if mark else 0
        self.local_blocks[key] = LocalBlock(original, mark, due)

    def maybe_probe(self, key, mark):
        local = self.local_blocks.get(key)
        due = time.monotonic() >= local.due if local else time.time() >= mark.next_probe_at
        if not due or (self.probe_thread and self.probe_thread.is_alive()):
            return
        target = self.probe_local if local else self.probe_saved
        self.probe_thread = threading.Thread(target=target, args=(key, local or mark))
        self.probe_thread.start()

    def probe_local(self, key, local):
        result = self.probe_result(key, local.mark)
        if self.local_blocks.get(key) == local:
            self.keep_local_block(key, local.original, result)

    def probe_saved(self, key, expected):
        with contextlib.ExitStack() as stack:
            try:
                acquired = stack.enter_context(blocks.locked(key, "probe", blocking=False))
            except OSError as exc:
                self.keep_local_block(key, expected, expected)
                print(f"swarm worker: cannot lock probe mark for {key.name}: {exc}", file=sys.stderr)
                self.probe_local(key, self.local_blocks[key])
                return
            if not acquired or blocks.read(key) != expected:
                return
            result = self.probe_result(key, expected)
            try:
                if result is None:
                    blocks.remove(key, expected=expected)
                elif result != expected:
                    blocks.renew(key, expected, result)
            except OSError as exc:
                self.keep_local_block(key, expected, result)
                print(f"swarm worker: cannot update probe mark for {key.name}: {exc}", file=sys.stderr)

    def probe_timing(self, code):
        if code == "billing" and self.seat["kind"] == "codex":
            return blocks.CODEX_BILLING_DELAY, blocks.CODEX_BILLING_MAX_DELAY
        return blocks.INITIAL_DELAY, blocks.MAX_DELAY

    def probe_result(self, key, mark):
        if self.probe_cancelled.is_set():
            return mark
        _, cap = self.probe_timing(mark.code)
        try:
            result = self.run_probe(key, mark)
        except (OSError, SystemExit) as exc:
            print(f"swarm worker: probe for {key.name} failed: {exc}", file=sys.stderr)
            return mark.after_failed_probe(cap=cap)
        if result is None:
            return mark
        if isinstance(result, blocks.Fatal):
            return mark.after_failed_probe(result, cap=cap)
        return mark.after_failed_probe(self.fatal(result), cap=cap) if result.returncode else None

    def run_probe(self, key, mark):
        with tempfile.TemporaryDirectory(prefix="swarm-probe-") as folder:
            workspace = os.path.join(folder, "work")
            os.mkdir(workspace)
            kind = self.seat["kind"]
            if kind == "claude" and mark.code == "auth":
                return self.probe_claude_auth(workspace)
            if kind == "codex" and mark.code == "billing":
                verdict = self.probe_codex_billing(workspace, mark.reason)
                if verdict is not None or self.probe_cancelled.is_set():
                    return verdict
            return self.probe_turn(workspace, key)

    def probe_codex_billing(self, workspace, billing_reason):
        argv = [*seat_launcher(self, "codex"), "app-server"]
        try:
            with isolated_process(
                argv, cwd=workspace, env=probe_env(self), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            ) as proc:
                status = read_codex_usage(proc, self.probe_cancelled)
        except OSError:
            return None
        if status is None:
            return None
        reached, allowed = status
        if reached == CODEX_WORKSPACE_DEPLETED:
            return blocks.Fatal("billing", billing_reason)
        if allowed is True and reached is None:
            return failed(argv, 0, "")
        return failed(argv, 1, "Codex account reports ordinary usage is unavailable.")

    def probe_claude_auth(self, workspace):
        argv = [*seat_launcher(self, "claude"), "-p", "/usage", "--setting-sources", "", "--strict-mcp-config"]
        result = self.run_probe_command(argv, "", probe_env(self), workspace)
        if result is None:
            return None
        if not result.returncode and CLAUDE_USAGE.search(result.stdout):
            return result
        if login := re.search(r"(?im)^.*(?:not logged in|please run /login).*$", result.stdout):
            return blocks.Fatal("auth", login.group().strip())
        return failed(argv, result.returncode or 1, "Claude did not report usage.")

    def probe_turn(self, workspace, key):
        if key.scope == "plan":
            entry = {"model": key.partition or None, "effort": self.effort}
        else:
            entry = swarm_config.probe_model(self.cfg, self.role, self.harness)
        seat = copy(self)
        seat.probing = True
        seat.model = swarm_config.resolve_model(self.cfg, self.harness, entry.get("model"))
        seat.effort = entry.get("effort")
        seat.state_dir = seat.workspace = workspace
        argv, stdin, env = SEATS[self.seat["kind"]](seat, "Reply OK.", "")
        return self.run_probe_command(argv, stdin, without_swarm_env(env), workspace)

    def run_probe_command(self, argv, stdin, env, workspace):
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors, tempfile.TemporaryFile() as prompt:
            prompt.write((stdin or "").encode())
            prompt.seek(0)
            with isolated_process(argv, cwd=workspace, env=env, stdin=prompt, stdout=output, stderr=errors) as proc:
                deadline = time.monotonic() + PROBE_TIMEOUT
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        output.seek(0)
                        errors.seek(0)
                        return subprocess.CompletedProcess(
                            argv, proc.returncode, output.read().decode(errors="replace"), errors.read().decode(errors="replace"),
                        )
                    if self.probe_cancelled.wait(0.1):
                        return None
            return failed(argv, 124, "block probe timed out")

    def ends_swarm(self, msg):
        return store.ends_swarm(msg, self.r.hget(store.k_member(self.room, msg["from"]), "role"))

    def wake_safely(self, msgs):
        try:
            return self.wake(msgs)
        except Exception as exc:
            try:
                self.report_crash(failed([], 1, f"swarm worker error: {type(exc).__name__}: {exc}"))
            except redis.RedisError:
                if not self.recovering:
                    raise
            return None if self.recovering else True


@contextlib.contextmanager
def isolated_process(argv, **options):
    proc = subprocess.Popen(argv, start_new_session=True, **options)
    try:
        yield proc
    finally:
        signal_group(proc, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=PROBE_CLEANUP_TIMEOUT)
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


def codex_probe_messages(stream, cancelled):
    deadline = time.monotonic() + ACCOUNT_READ_TIMEOUT
    buf = b""
    while not cancelled.is_set() and (remaining := deadline - time.monotonic()) > 0:
        if not select.select([stream], [], [], min(0.1, remaining))[0]:
            continue
        chunk = os.read(stream.fileno(), 16384)
        if not chunk:
            break
        *lines, buf = (buf + chunk).split(b"\n")
        if len(buf) > 1_048_576:
            break
        yield from json_lines(line.decode(errors="replace") for line in lines)


def read_codex_usage(proc, cancelled):
    replies = codex_probe_messages(proc.stdout, cancelled)

    def send(*requests):
        proc.stdin.write("".join(json.dumps(request) + "\n" for request in requests).encode())
        proc.stdin.flush()

    send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "swarm", "version": "1"}}})
    initialized = next((reply for reply in replies if reply.get("id") == 1), {})
    if "result" not in initialized or "error" in initialized:
        return None
    send({"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"})
    reply = next((reply for reply in replies if reply.get("id") == 2), {})
    result = blocks.object_or_empty(reply.get("result"))
    limits = blocks.object_or_empty(result.get("rateLimits"))
    reached = limits.get("rateLimitReachedType")
    allowed = result.get("ordinaryUsageAllowed")
    if "error" in reply or "rateLimitReachedType" not in limits:
        return None
    if reached == CODEX_WORKSPACE_DEPLETED:
        return reached, allowed
    if type(allowed) is bool and (reached is None or isinstance(reached, str)):
        return reached, allowed
    return None


def auto_kind(msgs):
    """When a seat posts nothing itself, the worker posts its final text with kind 'auto'.
    If every message in the wake was already auto/echo, the reply is 'echo' so two non-posting seats stop."""
    return ECHO if all(m["kind"] in (AUTO, ECHO) for m in msgs) else AUTO


def is_silent_reply(text):
    """True when a seat explicitly opted out of replying on the board."""
    return (text or "").strip() == SILENT_REPLY


# ---- seats: (worker, prompt, session_id) -> (argv, stdin, env) ---------------

def base_env(w, sid):
    extra_dirs = [os.path.dirname(sys.executable)]
    if os.environ.get("SWARM_BIN"):
        extra_dirs.insert(0, os.path.dirname(os.path.abspath(os.environ["SWARM_BIN"])))
    raw_path = os.pathsep.join([*extra_dirs, os.environ.get("PATH", "")])
    # Strip terminal-multiplexer shims and env vars so headless seats don't inherit interactive hooks.
    path = os.pathsep.join(p for p in raw_path.split(os.pathsep) if p and "/cmux-cli-shims" not in p)
    env = {k: v for k, v in os.environ.items() if not k.startswith("CMUX_")}
    env.update(
        SWARM_AGENT=w.agent,
        SWARM_SESSION=sid,
        SWARM_ROOM=w.room,
        SWARM_REDIS_URL=getattr(w, "url", store.default_url()),
        PATH=path,
        CLAUDECODE="",
        CLAUDE_CODE_ENTRYPOINT="",
    )
    return env


def without_swarm_env(env):
    return {name: value for name, value in env.items() if not name.startswith("SWARM_")}


def probe_env(w):
    return without_swarm_env(base_env(w, ""))


def seat_launcher(w, kind):
    return list(w.seat.get("launcher") or [kind])


def claude_seat(w, prompt, sid):
    flags = shlex.split(os.environ["SWARM_CLAUDE_FLAGS"]) if "SWARM_CLAUDE_FLAGS" in os.environ else w.claude_flags
    if getattr(w, "probing", False):
        session = ["--no-session-persistence"]
        flags = ["--setting-sources", "", "--strict-mcp-config", "--tools", ""]
    elif sid:
        session = ["--resume", sid]
    else:
        session = ["--session-id", str(uuid.uuid4()), "--append-system-prompt", w.system_prompt()]
    model = ["--model", w.model] if w.model else []
    effort = ["--effort", w.effort] if w.effort else []
    argv = seat_launcher(w, "claude") + ["-p", "--output-format", "stream-json", "--verbose", *session, *model, *effort, *flags]
    return argv, prompt, base_env(w, sid)


def codex_seat(w, prompt, sid):
    launch = seat_launcher(w, "codex")
    model = ["-m", w.model] if w.model else []
    effort = ["-c", f"model_reasoning_effort={w.effort}"] if w.effort else []
    if getattr(w, "probing", False):
        argv = [*launch, "exec", "--json", "-s", "read-only", "--skip-git-repo-check", *model, *effort, "-"]
        return argv, prompt, base_env(w, sid)
    if sid:
        argv = [*launch, "exec", "resume", "--json", "--skip-git-repo-check", *model, *effort, sid, "-"]
        return argv, prompt, base_env(w, sid)
    argv = [*launch, "exec", "--json", "-s", "workspace-write", "--skip-git-repo-check", *model, *effort, "-"]
    return argv, w.system_prompt() + "\n\n" + prompt, base_env(w, sid)


def omp_seat(w, prompt, sid):
    session_dir = w.path("omp")
    effort = ["--thinking", w.effort] if w.effort else []
    if getattr(w, "probing", False):
        model = ["--model", w.model] if w.model else []
        return ["omp", "-p", "--mode", "json", "--no-session", *model, *effort, prompt], None, base_env(w, sid)
    if sid:
        return ["omp", "-p", "--mode", "json", "--session-dir", session_dir, *effort, "-c", prompt], None, base_env(w, sid)
    model = ["--model", w.model] if w.model else []
    argv = ["omp", "-p", "--mode", "json", "--session-dir", session_dir, *model, *effort, w.system_prompt() + "\n\n" + prompt]
    return argv, None, base_env(w, sid)


def agy_seat(w, prompt, sid):
    cmd = list(w.seat.get("command") or ["agy"])
    if swarm_config.writes(w.seat):
        model = ["--model", w.model] if w.model else []
        resume = ["--resume", sid] if sid else []
        text = prompt if sid else w.system_prompt() + "\n\n" + prompt
        argv = [
            *cmd,
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--output-format",
            "json",
            *resume,
            *model,
            f"--print={text}",
        ]
        return argv, None, base_env(w, sid)
    model = ["-m", w.model] if w.model else []
    text = "\n\n".join([w.system_prompt(), AGY_NOTE, prompt, workspace_snapshot(w.workspace)])
    return cmd + model, text, base_env(w, sid)


def cmd_seat(w, prompt, sid):
    cmd = w.seat.get("command") or shlex.split(os.environ["SWARM_SEAT_CMD"])
    return list(cmd), prompt, base_env(w, sid)


SEATS = {
    "claude": claude_seat,
    "codex": codex_seat,
    "omp": omp_seat,
    "agy": agy_seat,
    "cmd": cmd_seat,
}


# ---- read-only workspace snapshot (for tool-less seats like agy) -------------

def git(workspace, *args):
    try:
        res = subprocess.run(["git", "-C", workspace, *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def snapshot_base(workspace):
    """Commit the member's work starts from: SWARM_BASE, else merge-base with the first ref that resolves."""
    head = (git(workspace, "rev-parse", "HEAD") or "").strip()
    for ref in filter(None, (os.environ.get("SWARM_BASE"),) + BASE_CANDIDATES):
        base = (git(workspace, "merge-base", "HEAD", ref) or "").strip()
        if base and base != head:
            return base
    return None


def committed_work(workspace):
    base = snapshot_base(workspace)
    if base:
        return f"----- commits since {base[:12]} -----\n" + (git(workspace, "log", "-p", "--reverse", f"{base}..HEAD") or "")
    shown = git(workspace, "show", "HEAD")
    return f"----- last commit -----\n{shown}" if shown else ""


def workspace_snapshot(workspace):
    """Committed work since base, uncommitted diff, and untracked files, capped at SNAPSHOT_LIMIT."""
    if not workspace or not os.path.isdir(workspace):
        return ""
    parts = [f"===== workspace {workspace} =====", committed_work(workspace)]
    diff = git(workspace, "diff", "HEAD")
    if diff:
        parts.append("----- uncommitted (git diff HEAD) -----\n" + diff)
    listed = git(workspace, "ls-files", "--others", "--exclude-standard")
    for name in (listed.split() if listed is not None else sorted(os.listdir(workspace))):
        parts.append(file_block(workspace, name))
    return truncate("\n".join(p for p in parts if p))


def truncate(text):
    if len(text) <= SNAPSHOT_LIMIT:
        return text
    cut = len(text) - SNAPSHOT_LIMIT
    return text[:SNAPSHOT_LIMIT] + f"\n===== snapshot truncated: {cut} more characters not shown =====\n"


def file_block(workspace, name):
    path = os.path.join(workspace, name)
    try:
        with open(path, errors="replace") as f:
            return f"----- {name} -----\n{f.read()}"
    except (IsADirectoryError, FileNotFoundError, PermissionError):
        return ""


# ---- JSON output & token usage parsing ---------------------------------------

def json_objects(text):
    return json_lines((text or "").split("\n"))


def json_lines(lines):
    for line in lines:
        line = line.strip()
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def usage_tokens(usage):
    """(fresh in, cache reads, out). Claude and agy separate cache reads; Codex counts them inside input."""
    embedded_cached = usage.get("cached_input_tokens") or 0
    fresh = (usage.get("input_tokens") or 0) - embedded_cached + (usage.get("cache_creation_input_tokens") or 0)
    cached = (usage.get("cache_read_input_tokens") or 0) + (usage.get("cache_read_tokens") or 0) + embedded_cached
    return fresh, cached, usage.get("output_tokens") or 0


def output_size(paths):
    return sum(os.path.getsize(p) for p in paths)


def signal_group(proc, sig):
    # macOS answers PermissionError when the seat exited a moment ago.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def kill(proc):
    """Kill a running seat and everything it started."""
    if proc.poll() is None:
        signal_group(proc, signal.SIGKILL)
        proc.wait()


def stop(proc):
    """Ask a running seat to exit, then kill whatever it leaves behind."""
    if proc.poll() is not None:
        return
    signal_group(proc, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=STOP_GRACE_SECS)
    signal_group(proc, signal.SIGKILL)
    proc.wait()


@contextlib.contextmanager
def exit_signals_held():
    """Deliver a stop signal only once the block is done, so a seat that is starting has an owner to kill it."""
    held = []
    usual = {}
    for sig in (*EXIT_SIGNALS, signal.SIGINT):
        if signal.getsignal(sig) not in (signal.SIG_IGN, signal.SIG_DFL):
            usual[sig] = signal.signal(sig, lambda signum, _frame: held.append(signum))
    try:
        yield
    finally:
        for sig, handler in usual.items():
            signal.signal(sig, handler)
        if held:
            signal.raise_signal(held[0])


def exit_on_signal(signum, _frame):
    """Unwind instead of dying on the spot, so the seat is killed and the pid lock is released."""
    for sig in EXIT_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    sys.exit(128 + signum)


def read_text(path):
    with open(path, errors="replace") as f:
        return f.read()


def observed_model(out_path):
    """The model a seat reports running: Claude's init event, omp's assistant messages, or Codex's session file."""
    model = ""
    with open(out_path, errors="replace") as lines:
        for obj in json_lines(lines):
            model = reported_model(obj) or model
    return model


def reported_model(obj):
    kind = obj.get("type")
    if kind == "system" and obj.get("subtype") == "init":
        return obj.get("model")
    if kind == "thread.started":
        return codex_session_model(obj.get("thread_id"))
    message = obj.get("message") or {}
    if kind in ("message_start", "turn_end") and message.get("role") == "assistant":
        return message.get("model")
    return None


def codex_session_model(thread_id):
    """Codex's --json stream names no model; its session file records one per turn."""
    if not thread_id:
        return None
    pattern = os.path.join(glob.escape(swarm_config.codex_home()), "sessions", "*", "*", "*", f"rollout-*-{glob.escape(thread_id)}.jsonl")
    model = None
    for path in glob.glob(pattern):
        model = last_turn_model(path) or model
    return model


def last_turn_model(path):
    """Read line by line: the file holds the whole session, and a busy worker reads it every few seconds."""
    model = None
    with open(path, errors="replace") as lines:
        for obj in json_lines(line for line in lines if '"turn_context"' in line):
            if obj.get("type") == "turn_context":
                model = (obj.get("payload") or {}).get("model") or model
    return model


def omp_turn(obj):
    message = obj.get("message") or {}
    return message if obj.get("type") == "turn_end" and message.get("role") == "assistant" else None


def final_text(obj):
    if obj.get("type") == "result" and isinstance(obj.get("result"), str):
        return obj["result"]
    if isinstance(obj.get("response"), str) and obj.get("conversation_id"):
        return obj["response"]
    item = obj.get("item") or {}
    if obj.get("type") == "item.completed" and item.get("type") == "agent_message":
        return item.get("text") or ""
    turn = omp_turn(obj)
    if turn:
        return "".join(part.get("text", "") for part in turn.get("content") or [] if part.get("type") == "text")
    return ""


def usage_of(obj):
    if isinstance(obj.get("usage"), dict):
        cost = obj.get("total_cost_usd")
        return (*usage_tokens(obj["usage"]), None if cost is None else float(cost))
    usage = (omp_turn(obj) or {}).get("usage")
    if not isinstance(usage, dict):
        return None
    fresh = (usage.get("input") or 0) + (usage.get("cacheWrite") or 0)
    cost = (usage.get("cost") or {}).get("total")
    return fresh, usage.get("cacheRead") or 0, usage.get("output") or 0, None if cost is None else float(cost)


def parse_output(text):
    out = {"session": "", "in": 0, "cached": 0, "out": 0, "cost": None, "text": ""}
    for obj in json_objects(text):
        out["session"] = obj.get("session_id") or obj.get("thread_id") or obj.get("conversation_id") or out["session"]
        out["text"] = final_text(obj) or out["text"]
        usage = usage_of(obj)
        if usage:
            running = obj.get("type") == "turn.completed"
            for field, value in zip(("in", "cached", "out"), usage):
                out[field] = value if running else out[field] + value
            if usage[3] is not None:
                out["cost"] = usage[3] if "total_cost_usd" in obj else (out["cost"] or 0) + usage[3]
    return out


def turn_share(total, before):
    """This turn's part of a running total. A total below the baseline means the seat started counting again."""
    if before is None:
        return 0
    return total - before if total >= before else total


def failed(argv, code, message):
    return subprocess.CompletedProcess(argv, code, stdout="", stderr=message)


def resume_failed(stderr):
    text = (stderr or "").lower()
    return any(s in text for s in RESUME_FAILED)


def senders(msgs):
    return ",".join(dict.fromkeys(m["from"] for m in msgs))


def run_worker(args):
    for sig in EXIT_SIGNALS:
        if signal.getsignal(sig) != signal.SIG_IGN:  # nohup
            signal.signal(sig, exit_on_signal)
    cfg = swarm_config.load()
    swarm_config.seat(cfg, args.harness)
    return Worker(args, cfg).run()
