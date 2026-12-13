"""`thebees thread` reads only from the thread's root forward; a differential check against the whole-stream oracle."""
import json
import random
import unittest
from unittest import mock

from thebees import store
try:
    from tests.test_cli_e2e import URL, CliE2E, redis_up
except ImportError:
    from test_cli_e2e import URL, CliE2E, redis_up


def oracle(posts, msg_id):
    """The old whole-room algorithm: the connected component of reply links holding `msg_id`."""
    ids = {p["id"] for p in posts}
    links = {i: set() for i in ids}
    for p in posts:
        if p["reply_to"] in ids:
            links[p["id"]].add(p["reply_to"])
            links[p["reply_to"]].add(p["id"])
    seen, pending = {msg_id}, [msg_id]
    while pending:
        for n in links[pending.pop()] - seen:
            seen.add(n)
            pending.append(n)
    return sorted(seen, key=store.id_key)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class BoundedThreadE2E(CliE2E):
    def seed_forest(self, count, seed):
        rng = random.Random(seed)
        ids = []
        for n in range(count):
            parent = rng.choice(ids) if ids and rng.random() < 0.6 else ""
            if rng.random() < 0.05:
                parent = "1-0"  # a reply to a post that is gone
            ids.append(self.r.xadd(store.k_stream(self.room),
                                   {**store.make_fields("a", "all", f"post {n}"), "reply_to": parent}))
        return ids

    def test_thread_matches_the_whole_room_oracle_on_random_reply_forests(self):
        ids = self.seed_forest(300, seed=7)
        posts = [store.fields_to_msg(*e) for e in self.r.xrange(store.k_stream(self.room))]
        for msg_id in random.Random(1).sample(ids, 25):
            got = [m["id"] for m in self.json_lines("thread", msg_id)]
            self.assertEqual(got, oracle(posts, msg_id), msg_id)

    def test_thread_never_reads_posts_older_than_its_root(self):
        ids = self.seed_forest(50, seed=3)
        root = self.send("root")
        reply = self.run_thebees("--json", "send", "--from", "b", "--reply-to", root, "reply")
        reply_id = json.loads(reply.stdout)["id"]
        calls = []
        real = self.r.xrange

        def spy(stream, min="-", max="+", count=None):
            calls.append(min)
            return real(stream, min=min, max=max, count=count)

        with mock.patch.object(self.r, "xrange", side_effect=spy):
            thread, capped = store.read_thread(self.r, store.k_stream(self.room), reply_id)
        self.assertEqual([m["id"] for m in thread], [root, reply_id])
        self.assertFalse(capped)
        self.assertNotIn("-", calls)
        self.assertTrue(all(store.id_key(c.lstrip("(")) >= store.id_key(root) for c in calls), (calls, ids[-1]))

    def test_the_requested_post_is_printed_even_when_the_scan_cap_is_hit(self):
        root = self.send("root")
        self.seed_forest(10, seed=2)
        leaf = json.loads(self.run_thebees("--json", "send", "--from", "b", "--reply-to", root, "leaf").stdout)["id"]
        with mock.patch.object(store, "THREAD_SCAN_CAP", 5):
            thread, capped = store.read_thread(self.r, store.k_stream(self.room), leaf)
        self.assertTrue(capped)
        self.assertEqual([m["id"] for m in thread], [root, leaf])

    def test_missing_id_is_an_error(self):
        self.seed_forest(3, seed=1)
        res = self.cli("--url", URL, "--room", self.room, "thread", "9-0")
        self.assertEqual(res.returncode, 1)
        self.assertIn("not in room", res.stderr)
