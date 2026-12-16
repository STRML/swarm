"""End-to-end: the messaging and inspection `thebees` CLI as subprocesses against real local Redis (db 15 by default)."""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from thebees import store
try:
    from tests.inproc_cli import run_cli_inproc
    from tests.test_worker_e2e import URL, ThebeesE2E, redis_up
except ModuleNotFoundError:
    from inproc_cli import run_cli_inproc
    from test_worker_e2e import URL, ThebeesE2E, redis_up

DEADLINE = 20  # seconds; only a broken CLI ever gets near it
DEAD_URL = "redis://127.0.0.1:1/15"


class LineStream:
    """Lines of a live process's stdout, readable with a deadline while the process keeps running."""

    def __init__(self, proc):
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._pump, args=(proc.stdout,), daemon=True)
        self.reader.start()

    def _pump(self, pipe):
        with pipe:
            for line in pipe:
                self.lines.put(line.rstrip("\n"))

    def take(self, count):
        end = time.monotonic() + DEADLINE
        got = []
        while len(got) < count:
            try:
                got.append(self.lines.get(timeout=max(0, end - time.monotonic())))
            except queue.Empty:
                raise AssertionError(f"expected {count} lines, got {len(got)} before the deadline: {got}") from None
        return got


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class CliE2E(ThebeesE2E):
    def setUp(self):
        super().setUp()
        # An inherited PYTHONUNBUFFERED would hide a missing flush in `watch`.
        self.env.pop("PYTHONUNBUFFERED", None)
        self.env["PYTHONIOENCODING"] = "utf-8"
        self.streams = []

    def tearDown(self):
        super().tearDown()
        for stream in self.streams:
            stream.reader.join(timeout=5)
        self.assertEqual(list(self.r.scan_iter(match=f"*{self.room}*")), [], "leaked keys")

    # -- process helpers ----------------------------------------------------

    def cli(self, *argv, stdin="", **env):
        return run_cli_inproc(
            argv,
            stdin=stdin,
            env={**self.env, **env},
            timeout=DEADLINE,
        )

    def run_thebees(self, *args, stdin="", rc=0):
        res = self.cli("--url", URL, "--room", self.room, *args, stdin=stdin)
        self.assertEqual(res.returncode, rc, f"thebees {' '.join(args)}\n{res.stdout}{res.stderr}")
        return res

    def start(self, *args):
        with open(os.path.join(self.tmp, f"proc-{len(self.procs)}.err"), "w") as err:
            proc = subprocess.Popen(
                [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=err,
                encoding="utf-8",
                env=self.env,
            )
        self.procs.append(proc)
        return proc

    def follow(self, *args):
        proc = self.start(*args)
        stream = LineStream(proc)
        self.streams.append(stream)
        return proc, stream

    def finish(self, proc):
        out, _ = proc.communicate(timeout=DEADLINE)
        return proc.returncode, out

    def wait_until(self, predicate, what):
        end = time.monotonic() + DEADLINE
        while not predicate():
            self.assertLess(time.monotonic(), end, f"timed out waiting for {what}")
            time.sleep(0.01)

    # -- room helpers -------------------------------------------------------

    def send(self, body, *flags, frm="boss"):
        res = self.run_thebees("--json", "send", "--from", frm, *flags, body)
        return json.loads(res.stdout)["id"]

    def join(self, agent, *flags):
        self.run_thebees("join", "--as", agent, *flags)

    def seed(self, *bodies, topic="", to="all"):
        """Append messages straight to the stream, atomically and without touching presence or cursors."""
        pipe = self.r.pipeline(transaction=True)
        for body in bodies:
            pipe.xadd(store.k_stream(self.room), store.make_fields("boss", to, body, topic=topic))
        return pipe.execute()

    def json_lines(self, *args, rc=0):
        res = self.run_thebees("--json", *args, rc=rc)
        return [json.loads(line) for line in res.stdout.splitlines()]

    def ids(self, *args, rc=0):
        return [m["id"] for m in self.json_lines(*args, rc=rc)]

    def stored(self, room=None):
        return [fields for _, fields in self.r.xrange(store.k_stream(room or self.room))]

    def cursor(self, agent):
        return self.r.get(store.k_cursor(self.room, agent))

    def present(self, agent):
        return bool(self.r.exists(store.k_presence(self.room, agent)))

    def side_state(self):
        """Every key of the room except the stream, with its value: cursors, presence, members, groups."""
        read = {"string": self.r.get, "hash": self.r.hgetall, "set": self.r.smembers}
        return {
            key: read[self.r.type(key)](key)
            for key in self.r.scan_iter(match=f"*{self.room}*")
            if key != store.k_stream(self.room)
        }


class SendE2E(CliE2E):
    AWKWARD = "line one\n  $(rm -rf nope) `ticks` \"quotes\" 'single' \\n literal\nünïcode ✓"

    def test_dash_body_reads_stdin_byte_for_byte_apart_from_outer_whitespace(self):
        res = self.run_thebees("send", "--from", "a", "-", stdin=f"\n{self.AWKWARD}\n\n")
        [(msg_id, fields)] = self.r.xrange(store.k_stream(self.room))
        self.assertEqual(fields, store.make_fields("a", "all", self.AWKWARD))
        self.assertEqual(res.stdout, f"sent {msg_id} to room={self.room} to=all\n")
        self.assertTrue(self.present("a"))

    def test_omitted_body_reads_piped_stdin(self):
        self.run_thebees("send", "--from", "a", "--to", "b", stdin="piped body\n")
        self.assertEqual(self.stored(), [store.make_fields("a", "b", "piped body")])

    def test_argument_body_wins_over_piped_stdin(self):
        self.run_thebees("send", "--from", "a", "from argv", stdin="from stdin")
        self.assertEqual([m["body"] for m in self.stored()], ["from argv"])

    def test_body_file_delivers_literal_utf8_from_the_working_directory(self):
        path = os.path.join(self.tmp, "literal body")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"\n{self.AWKWARD}\n")
        result = subprocess.run(
            [sys.executable, "-m", "thebees", "send", "--from", "a", "--body-file", "literal body"],
            cwd=self.tmp, input="ignored stdin", capture_output=True, text=True, env=self.env, timeout=DEADLINE,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([m["body"] for m in self.stored()], [self.AWKWARD])

    def test_body_file_rejects_links_outside_paths_and_more_than_one_mib(self):
        workspace = os.path.join(self.tmp, "workspace")
        os.mkdir(workspace)
        outside = os.path.join(self.tmp, "outside")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("scratch fixture")
        os.symlink(outside, os.path.join(workspace, "symlink"))
        os.link(outside, os.path.join(workspace, "hardlink"))
        os.symlink(self.tmp, os.path.join(workspace, "parent-link"))
        with open(os.path.join(workspace, "too-big"), "wb") as f:
            f.truncate(1024 * 1024 + 1)
        for path in (outside, "../outside", "symlink", "hardlink", "parent-link/outside", "too-big"):
            with self.subTest(path=path):
                result = subprocess.run(
                    [sys.executable, "-m", "thebees", "send", "--from", "a", "--body-file", path],
                    cwd=workspace, input="", capture_output=True, text=True, env=self.env, timeout=DEADLINE,
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.stored(), [])

    def test_policy_verbs_require_url_before_the_verb_and_full_flags(self):
        verbs = {
            "send": ("--from", "a", "fixture"), "poll": ("--as", "a"),
            "wait": ("--as", "a", "--timeout", "0"), "state": ("--as", "a", "working"),
            "tail": (), "roster": (),
        }
        for verb, args in verbs.items():
            for flag in ("--url", "--u"):
                with self.subTest(verb=verb, flag=flag):
                    result = self.cli(verb, *args, flag, DEAD_URL)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("unrecognized arguments", result.stderr)
        result = self.cli("send", "--fr", "a", "fixture")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.stored(), [])

    def test_body_file_refuses_nonregular_oversized_and_conflicting_inputs(self):
        fifo = os.path.join(self.tmp, "fifo")
        os.mkfifo(fifo)
        large = os.path.join(self.tmp, "over-limit")
        with open(large, "wb") as f:
            f.truncate(1024 * 1024 + 1)
        for path, args, error in (
            (fifo, (), "regular file"),
            (large, (), "too large"),
            (large, ("inline",), "not allowed with argument"),
            (large, ("-",), "not allowed with argument"),
        ):
            with self.subTest(path=path, args=args):
                result = subprocess.run(
                    [sys.executable, "-m", "thebees", "send", "--from", "a", "--body-file", os.path.basename(path), *args],
                    cwd=self.tmp, input="", capture_output=True, text=True, env=self.env, timeout=DEADLINE,
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(error, result.stderr)
                self.assertEqual(self.stored(), [])

    def test_operator_send_refuses_stop_signals_and_coordinator_completion(self):
        self.join("coordinator", "--role", "coordinator")
        for argv, stdin, guidance in (
            (("send", "--from", "worker", store.SHUTDOWN), "", "thebees stop"),
            (("send", "--from", "worker", "-"), f" {store.SHUTDOWN}\n", "thebees stop"),
            (("send", "--from", "coordinator", "--kind", "done", "finished"), "", "thebees done"),
        ):
            with self.subTest(argv=argv):
                result = self.cli(*argv, stdin=stdin)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(guidance, result.stderr)
        self.assertEqual(self.stored(), [])

    def test_worker_verbs_require_a_room_without_falling_back_to_main(self):
        for argv in (
            ("send", "--from", "worker", "fixture"), ("poll", "--as", "worker"),
            ("state", "--as", "worker", "waiting"), ("tail",), ("roster",),
            ("wait", "--as", "worker", "--timeout", "0"),
        ):
            with self.subTest(argv=argv):
                result = self.cli("--url", DEAD_URL, *argv, THEBEES_AGENT="worker", THEBEES_ROOM="")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("THEBEES_ROOM", result.stderr)

    def test_worker_send_cannot_stop_members_or_spoof_a_sender(self):
        self.join("coordinator", "--role", "coordinator")
        cases = (
            (("--from", "verifier", "--kind", "verdict", "PASS"), "", "THEBEES_AGENT"),
            (("--from", "coordinator", "--kind", "done", "finished"), "", "THEBEES_AGENT"),
            (("--from", "worker", "--to", "coordinator", store.SHUTDOWN), "", "stop"),
            (("--from", "worker", "--reply-to", "1-0", "-"), f"  {store.SHUTDOWN}\n", "stop"),
            (("--from", "worker"), store.SHUTDOWN, "stop"),
        )
        for args, stdin, reason in cases:
            with self.subTest(args=args):
                result = self.cli("send", *args, stdin=stdin, THEBEES_AGENT="worker")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(reason, result.stderr)
        result = self.cli("send", "--from", "coordinator", "--kind", "done", "finished", THEBEES_AGENT="coordinator")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        with open(os.path.join(self.tmp, "body"), "w") as body_file:
            body_file.write(f"  {store.SHUTDOWN}\n")
        result = subprocess.run(
            [sys.executable, "-m", "thebees", "send", "--from", "worker", "--body-file", "body"],
            cwd=self.tmp, input="", capture_output=True, text=True, env=dict(self.env, THEBEES_AGENT="worker"),
            timeout=DEADLINE,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("stop", result.stderr)
        self.assertEqual(self.stored(), [])
        good = self.cli("send", "--room", self.room, "--from", "verifier", "--kind", "verdict", "PASS",
                        THEBEES_AGENT="verifier", THEBEES_ROOM=self.room + "-profile-override")
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual([(row["from"], row["kind"]) for row in self.stored()], [("verifier", "verdict")])

    def test_worker_cannot_read_or_change_state_as_another_member(self):
        self.join("coordinator", "--role", "coordinator")
        cursor = self.cursor("coordinator")
        self.send("unread", "--to", "coordinator")
        for args, reason in (
            (("poll", "--as=coordinator"), "THEBEES_AGENT"),
            (("wait", "--as", "coordinator", "--timeout", "1"), "THEBEES_AGENT"),
            (("state", "--as", "coordinator", "retired"), "THEBEES_AGENT"),
        ):
            with self.subTest(args=args):
                result = self.cli(*args, THEBEES_AGENT="worker")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(reason, result.stderr)
        self.assertEqual(self.cursor("coordinator"), cursor)
        self.assertNotEqual(self.member("coordinator").get("state"), "retired")
        self.assertFalse(self.member("worker").get("state"))
        good = self.cli("state", "--as", "worker", "waiting", THEBEES_AGENT="worker")
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(self.member("worker").get("state"), "waiting")

    def test_topic_reply_to_and_question_kind_reach_readers(self):
        parent = self.send("parent")
        child = self.send("why?", "--topic", "api", "--reply-to", parent, "--kind", "question", "--to", "dev,qa")
        self.assertEqual(
            self.json_lines("history")[1],
            {"id": child, "from": "boss", "to": "dev,qa", "topic": "api",
             "reply_to": parent, "kind": "question", "body": "why?"},
        )
        plain = self.run_thebees("history").stdout
        self.assertIn(f"{child}  boss -> dev,qa [api] (re {parent})\n  why?\n", plain)

    def test_unknown_mention_warns_on_stderr_and_still_delivers(self):
        res = self.run_thebees("send", "--from", "a", "--to", "@ghost", "hello")
        self.assertIn(f"warning: no agent or group '@ghost' in room={self.room}", res.stderr)
        self.assertNotIn("warning", res.stdout)
        self.join("ghost", "--replay")
        self.assertEqual([m["body"] for m in self.json_lines("poll", "--as", "ghost")], ["hello"])

    def test_known_agent_and_group_mentions_do_not_warn(self):
        self.join("dev", "--group", "backend")
        res = self.run_thebees("send", "--from", "a", "--to", "@dev,@backend,@nobody", "hi")
        self.assertEqual(res.stderr.count("no agent or group"), 1, res.stderr)
        self.assertIn("'@nobody'", res.stderr)

    def test_empty_body_exits_2_and_writes_nothing(self):
        cases = {
            "empty argument": (("",), ""),
            "dash with empty stdin": (("-",), ""),
            "whitespace-only stdin": (("-",), "   \n\n"),
            "omitted with empty stdin": ((), ""),
        }
        for name, (body_args, stdin) in cases.items():
            with self.subTest(name):
                res = self.run_thebees("send", "--from", "a", *body_args, stdin=stdin, rc=2)
                self.assertIn("empty body", res.stderr)
                self.assertEqual(res.stdout, "")
                self.assertEqual(list(self.r.scan_iter(match=f"*{self.room}*")), [])

    def test_worker_reserved_kinds_exit_2_and_write_nothing(self):
        for kind in store.WORKER_KINDS:
            with self.subTest(kind):
                res = self.run_thebees("send", "--from", "a", "--kind", kind, "x", rc=2)
                self.assertIn("reserved", res.stderr)
                self.assertEqual(self.stored(), [])


class PollWaitE2E(CliE2E):
    def test_poll_delivers_once_then_exits_10(self):
        self.join("w1")
        sent = self.send("work", "--to", "w1")
        self.assertEqual(self.ids("poll", "--as", "w1"), [sent])
        self.assertEqual(self.cursor("w1"), sent)
        self.assertEqual(self.run_thebees("poll", "--as", "w1", rc=10).stdout, "(no new messages)\n")
        self.assertEqual(self.run_thebees("--json", "poll", "--as", "w1", rc=10).stdout, "")

    def test_poll_topic_narrows_delivery_and_consumes_the_rest(self):
        self.join("w1")
        self.send("no topic")
        wanted = self.send("wanted", "--topic", "api")
        last = self.send("other", "--topic", "ui")
        self.assertEqual(self.ids("poll", "--as", "w1", "--topic", "api"), [wanted])
        self.assertEqual(self.cursor("w1"), last)
        self.run_thebees("poll", "--as", "w1", rc=10)

    def test_wait_blocks_until_a_second_process_sends(self):
        waiter = self.start("--json", "wait", "--as", "w1", "--timeout", "60")
        self.wait_until(lambda: self.present("w1"), "wait to register presence")
        noise = self.send("not yours", "--to", "someone-else")
        self.wait_until(lambda: self.cursor("w1") == noise, "wait to read past the unrelated post")
        self.assertIsNone(waiter.poll(), "wait returned for a post addressed to someone else")

        wanted = self.send("yours", "--to", "w1")
        rc, out = self.finish(waiter)
        self.assertEqual(rc, 0)
        self.assertEqual([json.loads(line)["id"] for line in out.splitlines()], [wanted])
        self.assertEqual(self.cursor("w1"), wanted)

    def test_wait_filters_keep_it_blocked_until_a_match(self):
        parent, other_parent = self.seed("parent", "other parent", to="nobody")
        cases = {
            "topic": (("--topic", "api"), ("--topic", "ui"), ("--topic", "api")),
            "reply-to": (("--reply-to", parent), ("--reply-to", other_parent), ("--reply-to", parent)),
            "kind": (("--kind", "done,question"), ("--kind", "msg"), ("--kind", "done")),
            "kind, second of the list": (("--kind", "done,question"), ("--kind", "msg"), ("--kind", "question")),
            "kind and topic": (
                ("--kind", "question", "--topic", "api"),
                ("--kind", "question", "--topic", "ui"),
                ("--kind", "question", "--topic", "api"),
            ),
            "both": (
                ("--topic", "api", "--reply-to", parent),
                ("--topic", "api", "--reply-to", other_parent),
                ("--topic", "api", "--reply-to", parent),
            ),
        }
        waiters = []
        for name, (filters, miss, hit) in cases.items():
            agent = "w-" + name.replace(",", "").replace(" ", "-")
            self.join(agent)
            waiters.append((name, agent, miss, hit, self.start("--json", "wait", "--as", agent, "--timeout", "60", *filters)))
        for name, agent, miss, hit, waiter in waiters:
            with self.subTest(name):
                skipped = self.send("miss", "--to", agent, *miss)
                self.wait_until(lambda a=agent, s=skipped: self.cursor(a) == s, "wait to read past the filtered post")
                self.assertIsNone(waiter.poll(), "wait returned for a filtered post")
                wanted = self.send("hit", "--to", agent, *hit)
                rc, out = self.finish(waiter)
                self.assertEqual(rc, 0)
                self.assertEqual([json.loads(line)["id"] for line in out.splitlines()], [wanted])

    def test_wait_kind_rejects_an_empty_kind(self):
        self.join("w1")
        for bad in ("", "done,", ",done", "done blocked"):
            with self.subTest(bad):
                self.run_thebees("wait", "--as", "w1", "--timeout", "0.2", "--kind", bad, rc=2)

    def test_wait_timeout_exits_10_after_blocking_for_the_timeout(self):
        self.join("w1")
        started = time.monotonic()
        res = self.run_thebees("wait", "--as", "w1", "--timeout", "0.8", rc=10)
        self.assertGreaterEqual(time.monotonic() - started, 0.8)
        self.assertEqual(res.stdout, "(timeout, no messages)\n")
        self.assertEqual(self.run_thebees("--json", "wait", "--as", "w1", "--timeout", "0.2", rc=10).stdout, "")

    def test_shutdown_exits_11_through_topic_and_reply_to_filters(self):
        commands = {
            "poll --topic": ("poll", "--topic", "api"),
            "wait --topic": ("wait", "--timeout", "10", "--topic", "api"),
            "wait --reply-to": ("wait", "--timeout", "10", "--reply-to", "1-0"),
            "wait --kind": ("wait", "--timeout", "10", "--kind", "question"),
            "wait both": ("wait", "--timeout", "10", "--topic", "api", "--reply-to", "1-0"),
        }
        for index, name in enumerate(commands):
            self.join(f"w{index}")
        stop = self.r.xadd(store.k_stream(self.room),
                           store.make_fields("boss", "all", store.SHUTDOWN, topic="ui", reply_to="2-0"))
        for index, (name, command) in enumerate(commands.items()):
            with self.subTest(name):
                self.assertEqual(self.ids(*command, "--as", f"w{index}", rc=11), [stop])

    def test_shutdown_wakes_a_blocked_filtered_wait(self):
        waiter = self.start("wait", "--as", "w1", "--timeout", "60", "--topic", "api")
        self.wait_until(lambda: self.present("w1"), "wait to register presence")
        self.seed(store.SHUTDOWN)
        rc, out = self.finish(waiter)
        self.assertEqual(rc, 11)
        self.assertIn(store.SHUTDOWN, out)

    def test_shutdown_for_another_agent_is_not_delivered(self):
        self.join("w1")
        self.run_thebees("stop", "w2")
        self.run_thebees("poll", "--as", "w1", rc=10)


class WatchE2E(CliE2E):
    def test_plain_watch_streams_each_batch_while_still_running(self):
        [context] = self.seed("context")
        proc, out = self.follow("watch", "-n", "1")
        self.assertEqual(out.take(2), [f"{context}  boss", "  context"])
        for batch in (("one", "two", "three"), ("four",)):
            ids = self.seed(*batch)
            expected = [line for mid, body in zip(ids, batch) for line in (f"{mid}  boss", f"  {body}")]
            self.assertEqual(out.take(len(expected)), expected)
        self.assertIsNone(proc.poll())

    def test_json_watch_streams_posts_from_the_cli_and_any_recipient(self):
        [context] = self.seed("context")
        proc, out = self.follow("--json", "watch", "-n", "1")
        self.assertEqual(json.loads(out.take(1)[0])["id"], context)
        private = self.send("for dev only", "--to", "dev")
        self.assertEqual(
            json.loads(out.take(1)[0]),
            {"id": private, "from": "boss", "to": "dev", "topic": "", "reply_to": "",
             "kind": "msg", "body": "for dev only"},
        )
        self.assertIsNone(proc.poll())

    def test_watch_topic_filters_context_and_live_posts(self):
        [older] = self.seed("older api", topic="api")
        self.seed("newer ui", topic="ui")
        proc, out = self.follow("--json", "watch", "-n", "1", "--topic", "api")
        self.assertEqual(json.loads(out.take(1)[0])["id"], older)
        self.seed("live ui", topic="ui")
        self.seed("live untagged")
        [live] = self.seed("live api", topic="api")
        self.assertEqual(json.loads(out.take(1)[0])["id"], live)
        self.assertIsNone(proc.poll())

    def test_watch_leaves_cursors_presence_and_roster_untouched(self):
        self.join("dev", "--group", "backend")
        self.join("away")
        self.r.delete(store.k_presence(self.room, "away"))
        self.seed("context")
        before = self.side_state()

        proc, out = self.follow("--json", "watch", "-n", "1")
        out.take(1)
        self.seed("directed", to="@dev")
        out.take(1)
        self.assertEqual(self.side_state(), before)
        proc.kill()
        proc.wait(timeout=DEADLINE)
        self.assertEqual(self.side_state(), before)


class InspectE2E(CliE2E):
    def test_thread_rebuilds_the_whole_branching_tree_from_any_member(self):
        root = self.send("root")
        left = self.send("left", "--reply-to", root)
        stranger = self.send("unrelated root")
        right = self.send("right", "--reply-to", root)
        left_leaf = self.send("left leaf", "--reply-to", left)
        self.send("unrelated reply", "--reply-to", stranger)
        right_leaf = self.send("right leaf", "--reply-to", right)
        deepest = self.send("deepest", "--reply-to", left_leaf)
        tree = [root, left, right, left_leaf, right_leaf, deepest]
        for member in tree:
            with self.subTest(member=member):
                self.assertEqual(self.ids("thread", member), tree)

    def test_thread_with_a_missing_parent_starts_at_the_orphan(self):
        orphan = self.send("orphan", "--reply-to", "1-0")
        child = self.send("child", "--reply-to", orphan)
        self.send("sibling orphan", "--reply-to", "1-0")
        self.assertEqual(self.ids("thread", child), [orphan, child])

    def test_thread_unknown_id_exits_1(self):
        self.send("root")
        res = self.run_thebees("thread", "1-0", rc=1)
        self.assertIn(f"message 1-0 not in room {self.room}", res.stderr)
        self.assertEqual(res.stdout, "")

    def test_inbox_peeks_directed_posts_and_questions_without_moving_the_cursor(self):
        self.join("dev", "--group", "backend")
        direct = self.send("direct", "--to", "dev")
        self.send("broadcast chatter")
        group = self.send("group", "--to", "@backend", "--topic", "api")
        shared = self.send("shared", "--to", "qa,dev")
        self.send("for qa", "--to", "qa")
        question = self.send("anyone?", "--kind", "question")
        self.send("qa only?", "--to", "qa", "--kind", "question")
        self.send("my own", "--to", "@backend", frm="dev")
        cursor = self.cursor("dev")
        expected = [direct, group, shared, question]

        self.assertEqual(self.ids("inbox", "--as", "dev"), expected)
        self.assertEqual(
            self.run_thebees("inbox", "--as", "dev").stdout.splitlines(),
            [
                f"@ {direct}  boss: direct",
                f"@ {group}  boss [api]: group",
                f"@ {shared}  boss: shared",
                f"Q {question}  boss: anyone?",
            ],
        )
        self.assertEqual(self.cursor("dev"), cursor)
        polled = self.json_lines("poll", "--as", "dev")
        self.assertEqual(
            [m["body"] for m in polled], ["direct", "broadcast chatter", "group", "shared", "anyone?"]
        )

    def test_inbox_is_empty_once_polled(self):
        self.join("dev")
        self.send("direct", "--to", "dev")
        self.run_thebees("poll", "--as", "dev")
        self.assertIn("inbox empty", self.run_thebees("inbox", "--as", "dev").stdout)
        self.assertEqual(self.run_thebees("--json", "inbox", "--as", "dev").stdout, "")

    def test_inbox_peeks_the_same_capped_replay_as_poll(self):
        direct = self.send("early brief", "--to", "@dev")
        self.run_thebees("stop", "dev")
        self.send("old question", "--kind", "question")
        old_group = self.seed("old group", to="@backend")[0]
        groups = self.seed(*(f"group {n}" for n in range(19)), to="@backend")
        current_question = self.send("recent question", "--kind", "question")
        store.join_member(self.r, self.room, "dev", replay=True, backlog=20, groups=("backend",))
        live = self.send("live group", "--to", "@backend")
        self.assertEqual(self.r.hget(store.k_member(self.room, "dev"), "backlog_floor"), old_group)

        expected = [direct, *groups, current_question, live]
        self.assertEqual(self.ids("inbox", "--as", "dev"), expected)
        self.assertEqual(self.cursor("dev"), "0-0")
        self.assertEqual(self.ids("poll", "--as", "dev"), expected)

    def test_spawn_backlog_floor_stops_reading_after_the_cutoff(self):
        stream = store.k_stream(self.room)
        broadcast_rows = {20_000, *range(19_801, 20_000, 10)}
        pipe = self.r.pipeline(transaction=False)
        for row in range(1, 20_001):
            to = "@backend" if row in broadcast_rows else "other"
            pipe.xadd(stream, store.make_fields("boss", to, str(row)), id=f"{row}-0")
        pipe.execute()

        rows_read = 0
        execute = self.r.execute_command

        def count_range_rows(command, *args, **kwargs):
            nonlocal rows_read
            response = execute(command, *args, **kwargs)
            if command in {"XRANGE", "XREVRANGE"}:
                rows_read += len(response)
            return response

        with patch.object(self.r, "execute_command", side_effect=count_range_rows):
            store.join_member(self.r, self.room, "dev", replay=True, backlog=20, groups=("backend",))

        self.assertEqual(self.r.hget(store.k_member(self.room, "dev"), "backlog_floor"), "19801-0")
        self.assertLessEqual(rows_read, 301, f"join read {rows_read} entries from a 20,000-post stream")

    def test_tail_and_history_read_opposite_ends_without_side_effects(self):
        self.join("dev")
        ids = self.seed("m0", "m1", "m2", "m3", "m4")
        before = self.side_state()
        self.assertEqual(self.ids("tail", "-n", "2"), ids[-2:])
        self.assertEqual(self.ids("tail"), ids)
        self.assertEqual(self.ids("history", "-n", "2"), ids[:2])
        self.assertEqual(self.ids("history"), ids)
        self.assertEqual(
            self.run_thebees("tail", "-n", "1").stdout, f"{ids[-1]}  boss\n  m4\n"
        )
        self.assertEqual(self.side_state(), before)

    def test_a_long_wait_keeps_the_agent_present(self):
        self.join("w1")
        key = store.k_presence(self.room, "w1")
        self.r.delete(key)
        self.start("wait", "--as", "w1", "--timeout", "15")
        self.wait_for(lambda: self.r.exists(key), timeout=5)  # waiter started and touched presence
        self.r.delete(key)  # simulate TTL expiry mid-wait
        self.wait_for(lambda: self.r.exists(key), timeout=5)

    def test_the_redis_url_goes_before_the_verb(self):
        for args in (
            ("send", "--from", "a", "--url", URL, "hi"), ("send", "--url=" + URL, "--from", "a", "hi"),
            ("send", "--from", "a", "--u", URL, "hi"), ("poll", "--as", "a", "--ur", URL), ("wait", "--as", "a", "--url", URL),
            ("tail", "--url", URL), ("roster", "--url", URL), ("state", "--as", "a", "working", "--url", URL),
        ):
            with self.subTest(args=args):
                res = self.cli(*args, THEBEES_ROOM=self.room)
                self.assertEqual(res.returncode, 2, res.stdout)
                self.assertIn("unrecognized arguments", res.stderr)
        self.assertEqual(self.r.xlen(store.k_stream(self.room)), 0)
        self.assertEqual(self.cli("--url", URL, "send", "--room", self.room, "--from", "a", "hi").returncode, 0)
        self.assertEqual(self.r.xlen(store.k_stream(self.room)), 1)

    def test_roster_shows_the_seat_beside_the_model(self):
        self.run_thebees("join", "--as", "w1", "--harness", "claude-sigint", "--model", "claude-opus-5-5")
        self.run_thebees("join", "--as", "w2", "--harness", "codex")
        self.run_thebees("join", "--as", "w3")
        rows = {line.split("\t")[0]: line.split("\t")[3] for line in self.run_thebees("roster").stdout.splitlines()}
        self.assertEqual(rows, {"w1": "claude-opus-5-5 (claude-sigint)", "w2": "(codex)", "w3": ""})

    def test_roster_tells_a_retired_member_from_a_crashed_one_after_presence_lapses(self):
        for agent, state in (("stopped", "retired"), ("crashed", "working"), ("idle", "waiting"), ("new", None)):
            self.join(agent)
            if state:
                self.run_thebees("state", "--as", agent, state)
        for agent in ("stopped", "crashed"):
            self.r.delete(store.k_presence(self.room, agent))  # what TTL expiry does
        rows = [line.split("\t")[:2] for line in self.run_thebees("roster").stdout.splitlines()]
        self.assertEqual(dict(rows), {"stopped": "retired", "crashed": "gone", "idle": "waiting", "new": "?"})

    def test_verify_marks_a_member_and_undo_clears_it(self):
        self.run_thebees("join", "--as", "w1", "--track", "Oracle fixtures")
        key = store.k_member(self.room, "w1")
        self.assertEqual(self.r.hget(key, "track"), "Oracle fixtures")
        self.run_thebees("verify", "w1")
        self.assertTrue(self.r.hget(key, "verified"))
        self.assertEqual(json.loads(self.run_thebees("--json", "verify", "w1", "--undo").stdout)["verified"], False)
        self.assertIsNone(self.r.hget(key, "verified"))
        self.assertIn("no member 'nobody'", self.run_thebees("verify", "nobody", rc=1).stderr)
        self.assertFalse(self.r.exists(store.k_member(self.room, "nobody")))

    def test_agents_lists_only_present_members_of_this_room(self):
        self.assertEqual(
            self.run_thebees("agents").stdout, f"(no agents present in room={self.room})\n"
        )
        for agent in ("zed", "amy", "gone"):
            self.join(agent)
        self.run_thebees("--room", f"{self.room}-b", "join", "--as", "neighbour")
        self.r.delete(store.k_presence(self.room, "gone"))  # what TTL expiry does

        rows = self.json_lines("agents")[0]
        self.assertEqual([row["agent"] for row in rows], ["amy", "zed"])
        for row in rows:
            self.assertEqual(row["last_seen"], self.r.get(store.k_presence(self.room, row["agent"])))
            self.assertTrue(0 < self.r.ttl(store.k_presence(self.room, row["agent"])) <= store.PRESENCE_TTL)
        self.assertEqual(
            self.run_thebees("agents").stdout.splitlines(),
            [f"{row['agent']}\tlast_seen={row['last_seen']}" for row in rows],
        )


class PruneE2E(CliE2E):
    def bodies(self):
        return [m["body"] for m in self.stored()]

    def fill(self):
        return self.seed(*(f"m{i}" for i in range(10)))

    def test_prune_refuses_for_a_lagging_cursor_then_force_trims_to_the_keep_window(self):
        self.join("lag")
        self.join("caught")
        self.fill()
        self.run_thebees("poll", "--as", "caught")
        before = self.side_state()

        refused = self.run_thebees("prune", "--keep", "3", rc=1)
        self.assertIn("REFUSING - 1 agent cursor(s)", refused.stderr)
        self.assertIn("lag@0-0", refused.stderr)
        self.assertNotIn("caught@", refused.stderr)
        self.assertEqual(refused.stdout, "")
        self.assertEqual(self.bodies(), [f"m{i}" for i in range(10)])

        forced = self.run_thebees("prune", "--keep", "3", "--force")
        self.assertIn("dropping unread for 1 lagging agent(s)", forced.stderr)
        self.assertEqual(forced.stdout, f"pruned room {self.room}: removed 7, kept 3 (was 10)\n")
        self.assertEqual(self.bodies(), ["m7", "m8", "m9"])
        self.assertEqual(self.side_state(), before)
        self.assertEqual([m["body"] for m in self.json_lines("poll", "--as", "lag")], ["m7", "m8", "m9"])

    def test_prune_lag_boundary_is_the_last_message_outside_the_keep_window(self):
        ids = self.fill()
        self.join("dev")
        self.r.set(store.k_cursor(self.room, "dev"), ids[5])  # m6 is unread and would be trimmed
        self.run_thebees("prune", "--keep", "3", rc=1)
        self.assertEqual(len(self.stored()), 10)

        self.r.set(store.k_cursor(self.room, "dev"), ids[6])  # everything unread is inside the window
        res = self.run_thebees("prune", "--keep", "3")
        self.assertEqual(res.stderr, "")
        self.assertEqual(self.bodies(), ["m7", "m8", "m9"])

    def test_prune_within_keep_removes_nothing(self):
        self.join("lag")
        self.fill()
        res = self.run_thebees("prune", "--keep", "10")
        self.assertIn("10 messages <= keep 10; nothing to trim", res.stdout)
        self.assertEqual(len(self.stored()), 10)

    def test_prune_rejects_keep_zero_even_with_force(self):
        self.fill()
        self.run_thebees("prune", "--keep", "0", "--force", rc=2)
        self.assertEqual(len(self.stored()), 10)


class DoctorAndFlagsE2E(CliE2E):
    def test_roomless_commands_are_available_to_a_worker_without_a_room(self):
        for argv in (("doctor", "--json"), ("init", "--json"), ("rates", "--json"), ("rooms", "--json"), ("--json",)):
            with self.subTest(argv=argv):
                result = self.cli(*argv, THEBEES_AGENT="worker", THEBEES_ROOM="")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                json.loads(result.stdout)
        for argv in (("board",), ("view", "hive")):
            result = self.cli("--url", DEAD_URL, *argv, THEBEES_AGENT="worker", THEBEES_ROOM="")
            self.assertIn("cannot reach Redis", result.stderr)

    def test_doctor_reports_legacy_url_parsing_and_workspace_executable(self):
        self.env["PATH"] = self.tmp
        binary = os.path.join(self.tmp, "thebees")
        with open(binary, "w", encoding="utf-8") as out:
            out.write("#!/bin/sh\nprintf '  --url URL\\n'\n")
        os.chmod(binary, 0o755)
        self.run_thebees("init", "--codex-rule")
        result = subprocess.run(
            [sys.executable, "-m", "thebees", "doctor", "--json"],
            cwd=self.tmp, input="", capture_output=True, text=True, env=self.env, timeout=DEADLINE,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["codex_rule"], "unsafe: upgrade thebees")
        self.assertIn("workspace", " ".join(report["warnings"]))

    def doctor(self, *argv, rc=0, **env):
        res = self.cli(*argv, **env)
        self.assertEqual(res.returncode, rc, res.stdout + res.stderr)
        return json.loads(res.stdout)

    def test_doctor_json_reports_redis_and_config_ok(self):
        report = self.doctor("--url", URL, "doctor", "--json")
        self.assertTrue(report["redis"]["ok"])
        self.assertEqual(report["redis"]["url"], URL)
        self.assertTrue(report["redis"]["version"])
        self.assertTrue(report["config"]["ok"])
        self.assertFalse(report["config"]["exists"])
        self.assertEqual(report["config"]["path"], self.env["THEBEES_CONFIG"])
        self.assertEqual(report["state_dir"], self.env["THEBEES_STATE_DIR"])

    def test_doctor_exits_1_when_redis_is_unreachable(self):
        report = self.doctor("--url", DEAD_URL, "doctor", "--json", rc=1)
        self.assertFalse(report["redis"]["ok"])
        self.assertTrue(report["redis"]["error"])
        self.assertTrue(report["config"]["ok"])

    def test_doctor_exits_1_when_the_config_is_invalid(self):
        path = os.path.join(self.tmp, "bad.yaml")
        with open(path, "w") as f:
            f.write("seats:\n  broken:\n    kind: nonsense\n")
        report = self.doctor("--url", URL, "doctor", "--json", rc=1, THEBEES_CONFIG=path)
        self.assertTrue(report["redis"]["ok"])
        self.assertFalse(report["config"]["ok"])
        self.assertIn("broken", report["config"]["error"])

    def test_doctor_checks_codex_seat_policy_across_rule_files(self):
        self.env.update(CODEX_HOME=os.path.join(self.tmp, "codex-home"), PATH=self.tmp)
        thebees = os.path.join(self.tmp, "thebees")
        with open(thebees, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        os.chmod(thebees, 0o755)
        rules = os.path.join(self.env["CODEX_HOME"], "rules")
        os.makedirs(rules)
        self.assertEqual(self.doctor("doctor", "--json")["codex_rule"], "missing (thebees init --codex-rule)")
        self.run_thebees("init", "--codex-rule")
        self.assertEqual(self.doctor("doctor", "--json")["codex_rule"], "ok")
        override = os.path.join(rules, "local.rules")
        open(override, "w").close()
        binary = os.path.join(self.tmp, "codex")
        with open(binary, "w") as f:
            f.write(f"#!{sys.executable}\n" + """\
import json, sys
args = sys.argv[1:]
if args == ["execpolicy", "check", "--help"]:
    sys.exit(0)
assert args[:2] == ["execpolicy", "check"], args
paths = [args[i + 1] for i, arg in enumerate(args) if arg == "--rules"]
assert {p.rsplit("/", 1)[-1] for p in paths} == {"default.rules", "local.rules"}, args
print(json.dumps({"decision": "prompt" if args[args.index("thebees") + 1] == "tail" else "allow"}))
""")
        os.chmod(binary, 0o755)
        self.assertEqual(self.doctor("doctor", "--json")["codex_rule"], "overridden")
        self.assertIn("codex rule: overridden", self.run_thebees("doctor").stdout)
        with open(self.env["THEBEES_CONFIG"], "w") as f:
            f.write("seats:\n  cmd:\n    kind: cmd\n")
        self.assertNotIn("codex_rule", self.doctor("doctor", "--json"))

    def test_doctor_accepts_flags_before_and_after_the_subcommand(self):
        flags = ("--room", self.room, "--json")
        for name, argv in (("before", (*flags, "doctor")), ("after", ("doctor", *flags))):
            with self.subTest(name):
                self.assertTrue(self.doctor("--url", URL, *argv, THEBEES_REDIS_URL=DEAD_URL)["redis"]["ok"])

    def test_room_and_json_work_before_and_after_subcommands(self):
        other = f"{self.room}-b"  # differs from THEBEES_ROOM, so a dropped --room is visible
        flags = ("--room", other, "--json")
        placements = {
            "before": lambda command: ("--url", URL, *flags, *command),
            "after": lambda command: ("--url", URL, *command, *flags),
        }
        for name, place in placements.items():
            with self.subTest(name):
                sent = self.cli("--url", URL, *place(("send", "--from", "a", name)), THEBEES_REDIS_URL=DEAD_URL)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                receipt = json.loads(sent.stdout)
                self.assertEqual(receipt["room"], other)
                read = self.cli("--url", URL, *place(("tail", "-n", "1")), THEBEES_REDIS_URL=DEAD_URL)
                self.assertEqual(read.returncode, 0, read.stderr)
                self.assertEqual(json.loads(read.stdout)["id"], receipt["id"])
        self.assertEqual([m["body"] for m in self.stored(other)], ["before", "after"])
        self.assertEqual(self.stored(), [])

    def test_room_falls_back_to_thebees_room(self):
        res = self.cli("--url", URL, "send", "--from", "a", "defaulted")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([m["body"] for m in self.stored()], ["defaulted"])

    def test_real_subprocess_cli_entrypoint_smoke(self):
        """Keep real `python -m thebees` process invocation covered end-to-end."""
        res = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "--json", "send", "--from", "a", "subproc-smoke"],
            input="", capture_output=True, encoding="utf-8", env=self.env, timeout=DEADLINE,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(json.loads(res.stdout)["room"], self.room)
        self.assertEqual([m["body"] for m in self.stored()], ["subproc-smoke"])


if __name__ == "__main__":
    unittest.main()
