"""Worker memory across a lost session: `thebees notes`, `thebees search`, and what a fresh session is told."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from thebees import store, worker

try:
    from tests.e2e_isolation import isolate_redis_keys
    from tests.test_cli_e2e import CliE2E
    from tests.test_worker_e2e import URL, redis_up
except ModuleNotFoundError:
    from e2e_isolation import isolate_redis_keys
    from test_cli_e2e import CliE2E
    from test_worker_e2e import URL, redis_up

import redis


def bodies(stdout):
    return [json.loads(line)["body"] for line in stdout.splitlines() if line.strip()]


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class SearchAndNotesCli(CliE2E):
    def seed(self):
        self.run_thebees("join", "--as", "coord", "--role", "coordinator")
        self.run_thebees("join", "--as", "w1", "--group", "g1")
        self.run_thebees("join", "--as", "w2")
        self.run_thebees("send", "--from", "coord", "--to", "@w1", "decided: use plan B for the parser")
        self.run_thebees("send", "--from", "w1", "--to", "coord", "plan b parser done")
        self.run_thebees("send", "--from", "w2", "--to", "coord", "plan B elsewhere")
        self.run_thebees("send", "--from", "coord", "--to", "all", "plan B broadcast")
        self.run_thebees("send", "--from", "coord", "--to", "@g1", "group plan b")
        self.run_thebees("send", "--from", "coord", "--to", "@w1", "unrelated chatter")

    def test_search_matches_term_and_agent_newest_n_oldest_first(self):
        self.seed()
        mine = self.run_thebees("--json", "search", "plan b", "--agent", "w1").stdout
        self.assertEqual(bodies(mine), ["decided: use plan B for the parser", "plan b parser done", "group plan b"])
        every = self.run_thebees("--json", "search", "PLAN B").stdout
        self.assertEqual(len(bodies(every)), 5)
        newest = self.run_thebees("--json", "search", "plan b", "-n", "2").stdout
        self.assertEqual(bodies(newest), ["plan B broadcast", "group plan b"])
        self.assertEqual(self.run_thebees("search", "plan.b").stdout.strip(), "(no matches)")
        self.assertEqual(len(bodies(self.run_thebees("--json", "search", "plan.b", "--regex").stdout)), 5)
        self.assertIn("plan b parser done", self.run_thebees("search", "parser done").stdout)
        self.run_thebees("search", "(", "--regex", rc=2)

    def test_search_reads_an_archived_room(self):
        self.seed()
        archived = self.run_thebees("--json", "archive", "--force").stdout
        aid = json.loads(archived)["archive_id"]
        found = self.run_thebees("--json", "search", "parser", "--archive", aid).stdout
        self.assertEqual(bodies(found), ["decided: use plan B for the parser", "plan b parser done"])
        self.run_thebees("search", "parser", "--archive", self.room + ":1", rc=1)
        for key in self.r.scan_iter(match=f"*{self.room}*"):
            self.r.delete(key)

    def test_notes_round_trip_limit_and_room_lifecycle(self):
        self.run_thebees("join", "--as", "w1")
        self.run_thebees("send", "--from", "w1", "--to", "all", "hello")
        self.assertEqual(self.run_thebees("notes", "--as", "w1").stdout.strip(), "(no notes)")
        self.run_thebees("notes", "--as", "w1", "-", stdin="chose plan B; next: wire the parser\n")
        self.assertEqual(self.run_thebees("notes", "--as", "w1").stdout.strip(), "chose plan B; next: wire the parser")
        shown = json.loads(self.run_thebees("--json", "notes", "--as", "w1").stdout)
        self.assertEqual(shown["notes"], "chose plan B; next: wire the parser")
        self.assertLess(abs(shown["at"] - time.time()), 60)

        too_big = self.run_thebees("notes", "--as", "w1", "-", stdin="x" * (store.NOTES_MAX_BYTES + 1), rc=2)
        self.assertIn(str(store.NOTES_MAX_BYTES), too_big.stderr)
        self.assertEqual(self.run_thebees("notes", "--as", "w1").stdout.strip(), "chose plan B; next: wire the parser")

        aid = json.loads(self.run_thebees("--json", "archive", "--force").stdout)["archive_id"]
        self.assertFalse(self.r.exists(store.k_notes(self.room, "w1")))
        self.run_thebees("unarchive", aid)
        self.assertEqual(self.run_thebees("notes", "--as", "w1").stdout.strip(), "chose plan B; next: wire the parser")

        empty = self.run_thebees("notes", "--as", "w1", "-", stdin="", rc=2)
        self.assertIn("--clear", empty.stderr)
        self.assertEqual(self.run_thebees("notes", "--as", "w1").stdout.strip(), "chose plan B; next: wire the parser")

        self.run_thebees("notes", "--as", "w1", "--clear")
        self.assertEqual(self.run_thebees("notes", "--as", "w1").stdout.strip(), "(no notes)")
        self.run_thebees("notes", "--as", "w1", "back again")
        self.run_thebees("clear", "--force")
        self.assertFalse(self.r.exists(store.k_notes(self.room, "w1")))


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class FreshSessionPrompt(unittest.TestCase):
    """Each way a worker loses its conversation hands the fresh one its notes and the commands to look back."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.room = "swt-mem-" + str(os.getpid()) + "-" + str(time.monotonic_ns())
        self.prefix = isolate_redis_keys(self)
        self.r = redis.Redis.from_url(URL, decode_responses=True)
        self.addCleanup(self.cleanup_keys)
        store.save_notes(self.r, self.room, "w1", "NOTE: chose plan B, parser half done")
        w = worker.Worker.__new__(worker.Worker)
        w.r, w.room, w.agent, w.state_dir, w.key = self.r, self.room, "w1", self.tmp, "c"
        w.coordinator = "coord"
        w.seat = {"kind": "claude"}
        w.cold_minutes, w.cold_context_tokens = 60.0, 150000.0
        w.block_keys = ()
        w.resumed_session = ""
        w.has_earlier_turns = lambda: True
        self.prompts = []
        w.invoke = lambda prompt, sid: (self.prompts.append((sid, prompt)),
                                        subprocess.CompletedProcess(["claude"], 1, "", "boom"))[1]
        self.w = w

    def cleanup_keys(self):
        for key in self.r.scan_iter(match=f"*{self.room}*"):
            self.r.delete(key)

    def assert_memory(self, prompt):
        self.assertIn("NOTE: chose plan B, parser half done", prompt)
        self.assertIn(f"thebees search --room {self.room} --agent w1", prompt)
        self.assertIn(f"thebees notes --room {self.room} --as w1", prompt)

    def test_cold_rotation_gets_notes_search_and_old_transcript(self):
        config_dir = os.path.join(self.tmp, "claude-config")
        transcript = os.path.join(config_dir, "projects", "-some-workspace", "old-sid.jsonl")
        os.makedirs(os.path.dirname(transcript))
        with open(transcript, "w", encoding="utf-8") as f:
            f.write("{}\n")
        self.w.save_session("old-sid")
        with open(self.w.context_path(), "w", encoding="utf-8") as f:
            json.dump({"session": "old-sid", "ended_at": time.time() - 7200, "peak_context": 400000}, f)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": config_dir}):
            self.w.run_seat("MAIL", incoming_ids=set())
        sid, prompt = self.prompts[0]
        self.assertEqual(sid, "")
        self.assert_memory(prompt)
        self.assertIn(transcript, prompt)
        self.assertNotIn("starts over", prompt)

    def test_failover_gets_notes_and_search(self):
        self.w.read_failover_note = lambda: "You moved from seat a to seat b (quota)."
        self.w.run_seat("MAIL", incoming_ids=set())
        self.assert_memory(self.prompts[0][1])

    def test_lost_session_gets_notes_and_search(self):
        self.w.read_failover_note = lambda: ""
        self.w.run_seat("MAIL", incoming_ids=set())
        prompt = self.prompts[0][1]
        self.assertIn("Your earlier session is not available.", prompt)
        self.assert_memory(prompt)

    def test_missing_notes_still_point_at_search(self):
        store.save_notes(self.r, self.room, "w1", "")
        self.w.read_failover_note = lambda: ""
        self.w.run_seat("MAIL", incoming_ids=set())
        prompt = self.prompts[0][1]
        self.assertIn("no notes", prompt.lower())
        self.assertIn(f"thebees search --room {self.room} --agent w1", prompt)

    def test_a_resumed_large_session_is_nudged_in_its_prompt(self):
        self.w.save_session("big")
        with open(self.w.context_path(), "w", encoding="utf-8") as f:
            json.dump({"session": "big", "ended_at": time.time(), "peak_context": 400000}, f)
        self.w.run_seat("MAIL", incoming_ids=set())
        sid, prompt = self.prompts[0]
        self.assertEqual(sid, "big")
        self.assertTrue(prompt.startswith("Your conversation holds 400,000 tokens"))
        self.assertTrue(prompt.endswith("MAIL"))

    def test_large_session_is_nudged_to_keep_notes(self):
        self.w.save_session("big")
        with open(self.w.context_path(), "w", encoding="utf-8") as f:
            json.dump({"session": "big", "ended_at": time.time(), "peak_context": 400000}, f)
        self.assertIn(f"thebees notes --room {self.room} --as w1", self.w.notes_nudge())
        with open(self.w.context_path(), "w", encoding="utf-8") as f:
            json.dump({"session": "big", "ended_at": time.time(), "peak_context": 1000}, f)
        self.assertEqual(self.w.notes_nudge(), "")
        self.w.cold_minutes = 0.0
        with open(self.w.context_path(), "w", encoding="utf-8") as f:
            json.dump({"session": "big", "ended_at": time.time(), "peak_context": 400000}, f)
        self.assertEqual(self.w.notes_nudge(), "")


if __name__ == "__main__":
    unittest.main()
