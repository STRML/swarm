"""Run one swarm member: sleep on Redis Streams, wake a seat (claude, codex, omp, agy, cmd) when addressed.

The member must already have joined the room (`swarm spawn` joins with a capped replay); the worker never re-joins,
so a brief posted before it started is still delivered. Each wake:
  state=working (heartbeat keeps presence alive) -> run seat with new posts on stdin ->
  record tokens/cost -> auto-post output if the seat didn't post -> state=waiting.
Exit 0 on __SHUTDOWN__, coordinator `--kind done`, or stop file; exit 3 when this id is already running.
"""
import contextlib
import glob
import hashlib
import importlib.resources
import json
import os
import re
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
from swarm import isolate, local, rates, store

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
AGY_ARGV_LIMIT = 120_000  # below Linux MAX_ARG_STRLEN (128 KiB) and macOS ARG_MAX
MODEL_POLL_SECS = 1
MODEL_RECHECK_SECS = 15
EXIT_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
STOP_GRACE_SECS = 5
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


class Worker:
    def __init__(self, args, cfg):
        self.agent = args.agent
        self.harness = args.harness
        self.cfg = cfg
        self.seat = swarm_config.seat(cfg, args.harness)
        self.key = session_key(self.harness, self.seat, args.model)
        self.claude_flags = cfg["claude_flags"]
        self.rates = cfg["rates"]
        self.model = args.model
        self.effort = args.effort
        self.workspace = args.workspace
        self.url = getattr(args, "url", None) or store.default_url()
        self.room = getattr(args, "room", None) or store.default_room()
        self.r = store.connect(self.url)
        self.state_dir = os.path.join(store.state_root(), self.room)
        self.coordinator = os.environ.get("SWARM_COORDINATOR", "coordinator")
        self.wait_secs = float(os.environ.get("SWARM_WAIT_SECS", "60"))
        self.heartbeat_secs = float(os.environ.get("SWARM_HEARTBEAT_SECS", "30"))
        self.seat_timeout = float(os.environ.get("SWARM_SEAT_TIMEOUT", "7200"))
        os.makedirs(self.state_dir, exist_ok=True)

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

    def session_path(self):
        return self.path(f"{self.key}.session")

    def session(self):
        try:
            return open(self.session_path()).read().strip()
        except FileNotFoundError:
            return ""

    def save_session(self, sid):
        if sid:
            with open(self.session_path(), "w") as f:
                f.write(sid)

    def drop_session(self):
        try:
            os.remove(self.session_path())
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
        fields = {"state": state, "state_at": store.now_iso()}
        if doing is not None:
            fields["doing"] = doing
        self.r.hset(store.k_member(self.room, self.agent), mapping=fields)
        store.touch_presence(self.r, self.room, self.agent)

    def wait(self):
        """Return (posts for this member, cursor to commit once handled).

        Unrelated posts advance the cursor immediately; posts for this member are committed only after the wake
        completes, so a worker killed mid-wake receives them again on respawn.
        """
        deadline = time.monotonic() + self.wait_secs
        while time.monotonic() < deadline:
            store.touch_presence(self.r, self.room, self.agent)
            delivered, last_seen = store.read_from_cursor(
                self.r, self.room, self.agent, block_ms=store.BLOCK_CHUNK_MS
            )
            delivered = [m for m in delivered if m["kind"] != ECHO or store.is_stop(m)]
            if delivered:
                return delivered, last_seen
            if last_seen:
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

    def catch_up_note(self, reason):
        return f"{reason} Run `swarm tail --room {self.room} -n 20` to catch up.\n\n"

    def has_earlier_turns(self):
        return int(self.r.hget(store.k_member(self.room, self.agent), "turns") or 0) > 0

    def run_seat(self, prompt):
        sid = self.session()
        if not sid and self.has_earlier_turns():
            prompt = self.catch_up_note("Your earlier session is not available.") + prompt
        result = self.invoke(prompt, sid)
        if result.returncode and sid and resume_failed(result.stderr):
            self.drop_session()
            result = self.invoke(self.catch_up_note("Previous session unavailable.") + prompt, "")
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

    def record_turn(self, stdout, resumed):
        parsed = parse_output(stdout)
        self.save_session(parsed["session"] or self.session_after_first_wake())
        self.record_usage(self.turn_usage(parsed, resumed))
        return parsed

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

    def codex_home(self):
        return isolate.codex_home(self) if isolated(self.seat) and self.seat["kind"] == "codex" else swarm_config.codex_home()

    def record_model(self, out_path):
        """Label the card. A failure here must not cost the turn its result."""
        try:
            model = observed_model(out_path, self.codex_home())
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
            result = self.run_seat(self.take_cut_off_note() + self.render(msgs))
        finally:
            stop.set()
        parsed = self.record_turn(result.stdout, resumed)
        if result.returncode:
            self.report_crash(result)
        elif self.replies_on_stdout() or not self.posted_since(head):
            raw = "" if parsed["session"] else result.stdout
            body = (parsed["text"] or raw or "").strip()
            if body == store.SHUTDOWN:
                body = f"`{body}`"
            if not is_silent_reply(body):
                self.post(senders(msgs), body or "(no output)", kind=auto_kind(msgs))
        self.set_state("waiting")

    def stream_head(self):
        last = self.r.xrevrange(store.k_stream(self.room), count=1)
        return last[0][0] if last else "0-0"

    def posted_since(self, head):
        entries = self.r.xrange(store.k_stream(self.room), f"({head}", "+")
        return any(fields.get("from") == self.agent for _, fields in entries)

    def session_after_first_wake(self):
        return self.session() or getattr(self, "_new_sid", "")

    def replies_on_stdout(self):
        return (self.seat["kind"] == "agy" and not swarm_config.writes(self.seat)) or os.environ.get("SWARM_SEAT_REPLY") == "stdout"

    def report_crash(self, result):
        tail = (result.stderr or result.stdout or "").strip()[-800:]
        self.post(
            self.coordinator,
            f"{self.agent}: seat `{self.harness}` exited {result.returncode}.\n{tail}",
            kind="system",
        )
        self.set_state("waiting", doing=f"crashed (exit {result.returncode})")

    def render(self, msgs):
        lines = [f"New posts for you on the swarm board (room {self.room}), oldest first:", ""]
        for m in msgs:
            topic = f" [{m['topic']}]" if m["topic"] else ""
            lines += [f"--- {m['id']} from {m['from']} to {m['to']}{topic}", m["body"], ""]
        lines.append(f"Reply on the board: {self.reply_command()}")
        return "\n".join(lines)

    def reply_command(self):
        body = '"text"' if self.seat["kind"] == "codex" else "-"
        return f"swarm send --room {self.room} --from {self.agent} --to <who> {body}"

    def system_prompt(self):
        text = default_worker_prompt()
        if not text:
            return ""
        return (
            text.replace("{AGENT}", self.agent)
            .replace("{ROOM}", self.room)
            .replace("{COORDINATOR}", self.coordinator)
            .replace("{REPLY}", self.reply_command())
            .replace("{BODY_GUIDE}", (
                "Write long posts in the workspace's .tmp/ folder. Use `--body-file .tmp/post.txt`. "
                "Quote short bodies. Avoid heredocs, pipes, &&, and $(...)."
                if self.seat["kind"] == "codex" else "Pass the body on stdin."
            ))
        )

    # ---- main loop -----------------------------------------------------------

    def run(self):
        self.lock()
        try:
            return self.refuse_if_not_local() or self.loop()
        finally:
            self.unlock()

    def refuse_if_not_local(self):
        """In a local-only room a worker whose seat or model is not local retires at once, with a post saying why."""
        if local.get_mode(self.r, self.room) != "only":
            return None
        problem = local.only_violation(self.cfg, self.room, self.harness, self.model)
        if not problem:
            return None
        self.post(self.coordinator, f"{self.agent}: did not start. {problem}", kind="system")
        self.set_state("retired", doing="refused: the room is local-only")
        return local.EXIT_REFUSED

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
        self.set_state("waiting")
        while not self.should_stop():
            msgs, cursor = self.wait()
            finished = [m for m in msgs if self.ends_swarm(m)]
            if finished:
                self.commit(cursor)
                first_line = (finished[-1]["body"].strip().splitlines() or [""])[0][:200]
                self.set_state("retired", doing=first_line)
                return 0
            if msgs:
                self.wake_safely(msgs)
                self.commit(cursor)
        self.set_state("retired", doing=self.stop_reason())
        return 0

    def ends_swarm(self, msg):
        return store.ends_swarm(msg, self.r.hget(store.k_member(self.room, msg["from"]), "role"))

    def wake_safely(self, msgs):
        try:
            self.wake(msgs)
        except Exception as exc:
            self.report_crash(failed([], 1, f"swarm worker error: {type(exc).__name__}: {exc}"))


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
    if isolated(w.seat):
        env = isolate.clean_env(env, w.seat["kind"])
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


def isolated(seat):
    return swarm_config.is_local(seat) and seat["kind"] in swarm_config.HARNESS_KINDS


def session_key(harness, seat, model):
    """What a session belongs to: its seat, and for a local seat its model too. Session files and the omp session
    directory carry it in their names, so a conversation made on another seat is never looked at, let alone resumed."""
    key = re.sub(r"[^A-Za-z0-9._-]", "_", harness)
    if swarm_config.is_local(seat):
        key += "-" + hashlib.sha1((model or "").encode()).hexdigest()[:10]
    return key


def launcher(w, default):
    """The seat's command prefix: its `launcher`, such as [env, ANTHROPIC_BASE_URL=..., claude], else the bare binary."""
    words = list(w.seat.get("launcher") or [default])
    isolate.refuse_terminator(words, "the seat's launcher")
    return words


def claude_seat(w, prompt, sid):
    flags = shlex.split(os.environ["SWARM_CLAUDE_FLAGS"]) if "SWARM_CLAUDE_FLAGS" in os.environ else w.claude_flags
    isolate.refuse_terminator(flags, "SWARM_CLAUDE_FLAGS" if "SWARM_CLAUDE_FLAGS" in os.environ else "claude_flags")
    if sid:
        session = ["--resume", sid]
    else:
        w._new_sid = str(uuid.uuid4())
        session = ["--session-id", w._new_sid, "--append-system-prompt", w.system_prompt()]
    model = ["--model", w.model] if w.model else []
    effort = ["--effort", w.effort] if w.effort else []
    env = base_env(w, sid)
    tail = []
    if isolated(w.seat):
        endpoint = w.seat["endpoint"]
        flags, user = isolate.split_settings(flags)
        tail = ["--settings", json.dumps(isolate.merge_settings(user, isolate.claude_settings_env(endpoint)))]
        env.update(isolate.claude_process_env(endpoint), CLAUDE_CONFIG_DIR=isolate.claude_home(w))
        isolate.exempt_from_proxy(env, isolate.endpoint_host(endpoint))
    argv = [*launcher(w, "claude"), "-p", "--output-format", "stream-json", "--verbose", *flags, *session, *model, *effort, *tail]
    return argv, prompt, env


def codex_seat(w, prompt, sid):
    model = ["-m", w.model] if w.model else []
    effort = ["-c", f"model_reasoning_effort={w.effort}"] if w.effort else []
    env = base_env(w, sid)
    head = launcher(w, "codex")
    if isolated(w.seat):
        env["CODEX_HOME"] = isolate.prepare_codex_home(w)
        head += isolate.codex_flags(w.seat["endpoint"])
        isolate.exempt_from_proxy(env, isolate.endpoint_host(w.seat["endpoint"]))
    if sid:
        return [*head, "exec", "resume", "--json", "--skip-git-repo-check", *model, *effort, sid, "-"], prompt, env
    argv = [*head, "exec", "--json", "-s", "workspace-write", "--skip-git-repo-check", *model, *effort, "-"]
    return argv, w.system_prompt() + "\n\n" + prompt, env


def omp_seat(w, prompt, sid):
    if swarm_config.is_local(w.seat):
        problem = isolate.omp_model_problem(w.model)
        if problem:
            raise SystemExit(f"a local omp seat's model {w.model!r} {problem}")
    session_dir = w.path(f"{w.key}.omp")
    effort = ["--thinking", w.effort] if w.effort else []
    profile = ["--profile", w.seat["profile"]] if swarm_config.is_local(w.seat) else []
    model = ["--model", w.model] if w.model else []
    head = [*launcher(w, "omp"), *profile, "-p", "--mode", "json", "--session-dir", session_dir, *model, *effort]
    if sid:
        return [*head, "-c", prompt], None, base_env(w, sid)
    w._new_sid = session_dir
    argv = [*head, w.system_prompt() + "\n\n" + prompt]
    return argv, None, base_env(w, sid)


def agy_prompt(text):
    argument = f"--print={text}".replace(chr(0), "?")
    size = len(argument.encode("utf-8"))
    if size > AGY_ARGV_LIMIT:
        raise ValueError(f"agy prompt is too large for one command-line argument ({size} bytes; limit {AGY_ARGV_LIMIT} bytes)")
    return argument


def agy_seat(w, prompt, sid):
    cmd = list(w.seat.get("command") or ["agy"])
    isolate.refuse_terminator(cmd, "the seat's command")
    model = ["--model", w.model] if w.model else []
    if swarm_config.writes(w.seat):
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
            agy_prompt(text),
        ]
        return argv, None, base_env(w, sid)
    text = "\n\n".join([w.system_prompt(), AGY_NOTE, prompt, workspace_snapshot(w.workspace)])
    argv = [
        *cmd,
        "--sandbox",
        "--mode",
        "plan",
        "--disable-slash-commands",
        "--output-format",
        "json",
        *model,
        agy_prompt(text),
    ]
    return argv, None, base_env(w, sid)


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
    """Committed work since base, uncommitted diff, and untracked files, capped at SNAPSHOT_LIMIT bytes."""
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
    data = text.encode("utf-8", "replace")
    if len(data) <= SNAPSHOT_LIMIT:
        return text
    cut = len(data) - SNAPSHOT_LIMIT
    return data[:SNAPSHOT_LIMIT].decode("utf-8", "ignore") + f"\n===== snapshot truncated: {cut} more bytes not shown =====\n"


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


def observed_model(out_path, codex_home):
    """The model a seat reports running: Claude's init event, omp's assistant messages, or Codex's session file."""
    model = ""
    with open(out_path, errors="replace") as lines:
        for obj in json_lines(lines):
            model = reported_model(obj, codex_home) or model
    return model


def reported_model(obj, codex_home):
    kind = obj.get("type")
    if kind == "system" and obj.get("subtype") == "init":
        return obj.get("model")
    if kind == "thread.started":
        return codex_session_model(obj.get("thread_id"), codex_home)
    message = obj.get("message") or {}
    if kind in ("message_start", "turn_end") and message.get("role") == "assistant":
        return message.get("model")
    return None


def codex_session_model(thread_id, home=None):
    """Codex's --json stream names no model; its session file records one per turn."""
    if not thread_id:
        return None
    pattern = os.path.join(glob.escape(home or swarm_config.codex_home()), "sessions", "*", "*", "*", f"rollout-*-{glob.escape(thread_id)}.jsonl")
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
