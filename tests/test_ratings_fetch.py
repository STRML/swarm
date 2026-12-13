"""`thebees ratings fetch` against a local server that answers in the API's shape. Models and numbers are invented."""
import contextlib
import http.server
import io
import json
import os
import stat
import tempfile
import threading
import unittest
from unittest import mock

from thebees import cli, ratings


def row(slug, name, index, cost=None):
    return {
        "slug": slug, "name": name, "evaluations": {"artificial_analysis_intelligence_index": index},
        "artificial_analysis_intelligence_index_cost": None if cost is None else {"cost_per_task": {"total_cost": cost}},
    }


PAGES = [
    [row("big-1-2", "Big 1.2 (Max, Default Fallback)", 70.4, 10), row("big-1-2-high", "Big 1.2 (High)", 60.2, 4.5), row("plain", "Plain", 40, 1)],
    [row("lean", "Lean (Xhigh)", 55, 2), row("lean-low", "Lean (Low)", None), row("odd", "Odd (Beta, high)", 20), None, {"slug": 3},
     row("big-1-2-max", "Big 1.2 (Max)", 1), row("text-cost", "Text cost (Low)", 10, "free")],
]


class Api(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("x-api-key")))
        status, body, headers = self.server.answer(self)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

    def log_message(self, *args):
        pass


def normal_answer(handler):
    page = int(handler.path.split("page=")[1])
    return 200, {"intelligence_index_version": 9, "data": PAGES[page - 1], "pagination": {"has_more": page < len(PAGES)}}, {}


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
        self.server.seen, self.server.answer = [], normal_answer
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.path = os.path.join(folder.name, "deep", "ratings.json")
        self.config = os.path.join(folder.name, "config.yaml")
        self.configure("")
        self.env = {
            "THEBEES_RATINGS": self.path, "THEBEES_CONFIG": self.config, "AA_API_KEY": "k-secret",
            "THEBEES_RATINGS_URL": f"http://127.0.0.1:{self.server.server_port}/models",
        }

    def configure(self, text):
        with open(self.config, "w") as f:
            f.write(text)

    def fetch(self, **env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, **env}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.assertEqual(cli.main(["ratings", "fetch"]), 0)
        return out.getvalue()

    def fails(self, message, **env):
        with self.assertRaisesRegex(SystemExit, message) as caught:
            self.fetch(**env)
        self.assertNotIn("k-secret", str(caught.exception))

    def saved(self):
        with open(self.path) as f:
            return json.load(f)

    def test_every_page_is_read_and_each_effort_becomes_one_rating(self):
        text = self.fetch(THEBEES_AGENT="worker", THEBEES_ROOM="")
        self.assertEqual([path for path, _ in self.server.seen], ["/models?page=1", "/models?page=2"])
        self.assertEqual({key for _, key in self.server.seen}, {"k-secret"})
        self.assertEqual(self.saved()["models"], {
            "big-1-2": {"max": {"index": 70.4, "task_usd": 10}, "high": {"index": 60.2, "task_usd": 4.5}},
            "lean": {"xhigh": {"index": 55, "task_usd": 2}}, "text-cost": {"low": {"index": 10}},
        })
        self.assertIn("v9", self.saved()["source"])
        self.assertIn("https://artificialanalysis.ai/", text)
        self.assertIn("redistribution", text)
        self.assertNotIn("k-secret", text)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_a_harness_model_id_finds_the_fetched_rating(self):
        self.fetch()
        with mock.patch.dict(os.environ, self.env):
            found = ratings.load()
        self.assertEqual(ratings.lookup(found, "provider/Big-1.2", "high").index, 60.2)
        self.assertEqual(ratings.lookup(found, "big-1.2-high", None).index, 60.2)

    def test_hand_written_models_stay_and_fetched_ones_are_replaced_under_any_spelling(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"models": {"house": {"low": {"index": 5}}, "Big-1.2": {"low": {"index": 1}}}}, f)
        self.fetch()
        models = self.saved()["models"]
        self.assertEqual(models["house"], {"low": {"index": 5}})
        self.assertNotIn("Big-1.2", models)

    def test_the_key_can_come_from_a_command_and_the_variable_wins(self):
        self.configure("ratings_key_command: [echo, from-command]")
        self.fetch(AA_API_KEY="")
        self.assertEqual(self.server.seen[-1][1], "from-command")
        self.fetch()
        self.assertEqual(self.server.seen[-1][1], "k-secret")

    def test_no_key_a_failing_command_and_a_bad_setting_are_clear_errors(self):
        self.fails("set AA_API_KEY", AA_API_KEY="")
        self.configure("ratings_key_command: ['false']")
        self.fails("ratings_key_command failed", AA_API_KEY="")
        self.configure("ratings_key_command: [/nonexistent/tool]")
        self.fails("ratings_key_command failed", AA_API_KEY="")
        self.configure("ratings_key_command: some string")
        self.fails("must be a list", AA_API_KEY="")
        self.assertEqual(self.server.seen, [])

    def test_a_malformed_key_is_refused_without_being_shown_or_sent(self):
        for key in ("notice: x\nk-secret", "k-secret\tx", "k-secret with spaces", "k-secret" + chr(233), "k-secret" + chr(8232) + "x"):
            with self.subTest(repr(key)):
                self.fails("not a single word", AA_API_KEY=key)
        self.configure("ratings_key_command: [printf, 'notice\\nk-secret']")
        self.fails("not a single word", AA_API_KEY="")
        self.assertEqual(self.server.seen, [])

    def test_a_dropped_connection_is_an_error_without_details(self):
        self.server.answer = lambda handler: (200, b"{", {"Content-Length": "999"})
        self.fails("cannot read")

    def test_a_failure_on_any_page_leaves_the_file_alone(self):
        self.fetch()
        before = self.saved()
        answers = {
            "key was refused": (401, {}, {}), "does not cover": (403, {}, {}), "daily limit": (429, {}, {}), "HTTP 500": (500, {}, {}),
            "cannot read": (200, b"<html>", {}), "shape this version": (200, {"models": []}, {}), "returned no scores": (200, {"data": []}, {}),
        }
        for message, answer in answers.items():
            with self.subTest(message):
                self.server.answer = lambda handler, answer=answer: answer
                self.fails(message)
        self.server.answer = lambda handler: normal_answer(handler) if "page=1" in handler.path else (500, {}, {})
        self.fails("HTTP 500")
        self.assertEqual(self.saved(), before)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["ratings.json"])

    def test_the_key_never_follows_a_redirect(self):
        self.server.answer = lambda handler: (302, {}, {"Location": f"http://127.0.0.1:{self.server.server_port}/elsewhere"})
        self.fails("HTTP 302")
        self.assertEqual(len(self.server.seen), 1)

    def test_a_broken_file_is_not_replaced(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{")
        self.fails("cannot read")
        self.assertEqual(self.server.seen, [])

    def test_endless_pages_stop_and_write_nothing(self):
        self.server.answer = lambda handler: (200, {"data": PAGES[0], "pagination": {"has_more": True}}, {})
        self.fails("more than 20 pages")
        self.assertEqual(len(self.server.seen), 20)
        self.assertFalse(os.path.exists(self.path))

    def test_legacy_fallback_fetch_preserves_manual_entries_and_leaves_legacy_untouched(self):
        home = os.path.join(self.folder, "home")
        legacy = os.path.join(home, ".config", "swarm", "ratings.json")
        primary = os.path.join(home, ".config", "thebees", "ratings.json")
        os.makedirs(os.path.dirname(legacy), exist_ok=True)
        legacy_raw = '{"models": {"manual-legacy": {"low": {"index": 7}}}}\n'
        with open(legacy, "w", encoding="utf-8") as f:
            f.write(legacy_raw)

        out = io.StringIO()
        env = {k: v for k, v in self.env.items() if k != "THEBEES_RATINGS"}
        env["HOME"] = home
        with mock.patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            os.environ.pop("THEBEES_RATINGS", None)
            self.assertEqual(cli.main(["ratings", "fetch"]), 0)

        self.assertTrue(os.path.exists(primary))
        with open(legacy, encoding="utf-8") as f:
            self.assertEqual(f.read(), legacy_raw)
        with open(primary, encoding="utf-8") as f:
            written = json.load(f)
        self.assertEqual(written["models"]["manual-legacy"], {"low": {"index": 7}})
        self.assertIn("big-1-2", written["models"])

    def test_legacy_fallback_fetch_preserves_concurrently_created_primary(self):
        home = os.path.join(self.folder, "home-race")
        legacy = os.path.join(home, ".config", "swarm", "ratings.json")
        primary = os.path.join(home, ".config", "thebees", "ratings.json")
        os.makedirs(os.path.dirname(legacy), exist_ok=True)
        legacy_raw = '{"models": {"manual-legacy": {"low": {"index": 7}}}}\n'
        with open(legacy, "w", encoding="utf-8") as f:
            f.write(legacy_raw)

        def answer_and_race(handler):
            if "page=1" in handler.path and not os.path.exists(primary):
                os.makedirs(os.path.dirname(primary), exist_ok=True)
                with open(primary, "w", encoding="utf-8") as f:
                    json.dump({"models": {"manual-new": {"high": {"index": 42}}}}, f)
            return normal_answer(handler)

        self.server.answer = answer_and_race
        out = io.StringIO()
        env = {k: v for k, v in self.env.items() if k != "THEBEES_RATINGS"}
        env["HOME"] = home
        with mock.patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            os.environ.pop("THEBEES_RATINGS", None)
            self.assertEqual(cli.main(["ratings", "fetch"]), 0)

        with open(legacy, encoding="utf-8") as f:
            self.assertEqual(f.read(), legacy_raw)
        with open(primary, encoding="utf-8") as f:
            written = json.load(f)
        self.assertEqual(written["models"]["manual-new"], {"high": {"index": 42}})
        self.assertEqual(written["models"]["manual-legacy"], {"low": {"index": 7}})
        self.assertIn("big-1-2", written["models"])


if __name__ == "__main__":
    unittest.main()
