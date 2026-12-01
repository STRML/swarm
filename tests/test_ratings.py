"""Private benchmark ratings: the file, lookups by effort, and their place in `swarm rates` and the seat pick. Numbers are invented."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from swarm import cli, ratings
from swarm import config as swarm_config

FILE = {
    "source": "Test Index v1", "as_of": "2026-01-02",
    "models": {
        "big": {"max": {"index": 70, "task_usd": 10}, "high": {"index": 60, "task_usd": 4}},
        "lean": {"max": {"index": 70, "task_usd": 2}},
        "bare": {"high": {"index": 50}},
    },
}
CONFIG = """
seats: {a: {kind: claude}, b: {kind: codex}}
models:
  - {model: big, index: 70, effort: max, seats: [a]}
  - {model: house/lean, index: 70, effort: max, seats: [b]}
  - {model: big, index: 70, effort: high, seats: [a]}
  - {model: bare, index: 70, seats: [a]}
roles: {top: {min: 60, max: 80}}
rates:
  big: {input: 1, cached: 1, output: 10}
  lean: {input: 1, cached: 1, output: 20}
"""


class RatingsCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "ratings.json")
        self.config = os.path.join(folder.name, "config.yaml")
        self.put(FILE)
        with open(self.config, "w") as f:
            f.write(CONFIG)
        env = mock.patch.dict(os.environ, {"SWARM_RATINGS": self.path, "SWARM_CONFIG": self.config})
        env.start()
        self.addCleanup(env.stop)

    def put(self, data):
        with open(self.path, "w") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))


class FileTests(RatingsCase):
    def test_a_rating_belongs_to_one_model_at_one_effort(self):
        found = ratings.load()
        self.assertEqual(ratings.lookup(found, "some-provider/big", "max").index, 70)
        self.assertEqual(ratings.lookup(found, "big", "high").index, 60)
        self.assertEqual(ratings.lookup(found, "big-high", None).index, 60)
        for model, effort in (("big", None), ("big", "low"), ("nope", "max"), ("", "max"), (None, None)):
            self.assertIsNone(ratings.lookup(found, model, effort), (model, effort))

    def test_a_missing_file_means_no_ratings(self):
        os.remove(self.path)
        self.assertEqual(ratings.load(), ratings.Ratings())

    def test_a_broken_file_names_what_is_wrong(self):
        for text in ("{", "[]", '{"models": []}', '{"models": {"big": 3}}'):
            self.put(text)
            with self.assertRaisesRegex(SystemExit, "swarm ratings: .*ratings.json"):
                ratings.load()
        for entry in (3, {}, {"index": "x"}, {"index": True}, {"index": -1}, {"index": 10 ** 400}, {"index": 5, "task_usd": "x"}):
            self.put({"models": {"big": {"max": entry}}})
            with self.assertRaisesRegex(SystemExit, "big at max"):
                ratings.load()
        self.put('{"models": {"big": {"max": {"index": NaN}}}}')
        with self.assertRaisesRegex(SystemExit, "big at max"):
            ratings.load()


class TableTests(RatingsCase):
    def table(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["rates", *argv]), 0)
        return out.getvalue()

    def rows(self, *argv):
        return json.loads(self.table("--json", "--role", "top", *argv))["rates"]

    def test_a_model_with_a_dearer_token_can_be_the_cheaper_one_per_task(self):
        rows = {(r["model"], r["effort"]): r for r in self.rows()}
        self.assertEqual(rows[("big", "max")]["task_usd"], 10)
        self.assertEqual(rows[("house/lean", "max")]["task_usd"], 2)
        self.assertEqual(rows[("big", "max")]["beaten_by"], "house/lean max")
        self.assertEqual(rows[("big", "high")]["beaten_by"], "house/lean max")
        self.assertIsNone(rows[("house/lean", "max")]["beaten_by"])
        self.assertEqual(self.rows()[0]["model"], "house/lean")

    def test_a_fraction_of_a_point_neither_saves_a_dearer_model_nor_counts_as_a_wrong_index(self):
        self.put({"models": {"big": {"max": {"index": 70.4, "task_usd": 10}}, "lean": {"max": {"index": 69.6, "task_usd": 2}}}})
        rows = {(r["model"], r["effort"]): r for r in self.rows()}
        self.assertEqual(rows[("big", "max")]["beaten_by"], "house/lean max")
        self.assertNotIn("config says", self.table("--role", "top"))

    def test_notes_show_a_config_index_that_belongs_to_another_effort_and_a_missing_effort(self):
        text = self.table("--role", "top")
        self.assertIn("config says 70, rated 60", text)
        self.assertIn("no effort set", text)
        self.assertIn("Test Index v1, 2026-01-02", text)

    def test_without_a_file_the_table_says_so_and_still_lists_prices(self):
        os.remove(self.path)
        text = self.table("--role", "top")
        self.assertIn("No ratings in", text)
        self.assertNotIn("beaten by", text)


class PickTests(RatingsCase):
    def pick(self, scores):
        return swarm_config.choose(swarm_config.load(), "top", scores)

    def test_equal_headroom_and_index_goes_to_the_cheaper_task(self):
        self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "house/lean")

    def test_headroom_still_comes_first(self):
        self.assertEqual(self.pick({"a": 6, "b": 5})["harness"], "a")

    def test_a_higher_index_beats_a_cheaper_task(self):
        with open(self.config, "w") as f:
            f.write(CONFIG.replace("{model: house/lean, index: 70", "{model: house/lean, index: 69"))
        self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "big")

    def test_a_star_model_is_priced_as_the_model_it_resolves_to(self):
        with open(self.config, "w") as f:
            f.write(CONFIG.replace("house/lean", "gpt-*-sol"))
        self.put({"models": {"gpt-6.2-sol": {"max": {"index": 70, "task_usd": 1}}, "big": {"max": {"index": 70, "task_usd": 5}}}})
        with mock.patch.object(swarm_config, "codex_catalog", return_value=["gpt-6.1-sol", "gpt-6.2-sol"]):
            self.assertEqual(self.pick({"a": 5, "b": 5})["harness"], "b")

    def test_a_broken_file_warns_and_does_not_stop_the_pick(self):
        self.put("{")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "big")
        self.assertIn("picking without ratings", err.getvalue())

    def test_a_known_cost_beats_an_unknown_one(self):
        os.remove(self.path)
        self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "big")
        self.put({"models": {"lean": {"max": {"index": 70, "task_usd": 2}}}})
        self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "house/lean")


if __name__ == "__main__":
    unittest.main()
