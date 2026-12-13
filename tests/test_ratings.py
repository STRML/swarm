"""Private benchmark ratings: the file, lookups by effort, and their place in `thebees rates` and the seat pick. Numbers are invented."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from thebees import cli, ratings
from thebees import config as thebees_config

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
        env = mock.patch.dict(os.environ, {"THEBEES_RATINGS": self.path, "THEBEES_CONFIG": self.config})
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
            with self.assertRaisesRegex(SystemExit, "thebees ratings: .*ratings.json"):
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


PICK_CONFIG = """
seats: {a: {kind: claude}, b: {kind: codex}}
models:
  - {model: big, index: 70, effort: max, seats: [a]}
  - {model: house/lean, index: 70, effort: max, seats: [b]}
roles: {top: {min: 60, max: 80}}
"""


class FailedBaselineTests(RatingsCase):
    def setUp(self):
        super().setUp()
        with open(self.config, "w") as f:
            f.write(
                "seats: {c: {kind: claude}, d: {kind: codex}, f: {kind: cmd}}\n"
                "models:\n  - {model: mid, index: 60, effort: max, seats: [c]}\n"
                "  - {model: top, index: 70, effort: max, seats: [d]}\n  - {model: cheap, index: 70, effort: max, seats: [f]}\n"
                "roles: {top: {min: 55, max: 80}}\n"
            )
        self.put({"models": {
            "mid": {"max": {"index": 60, "task_usd": 1}}, "top": {"max": {"index": 70, "task_usd": 5}},
            "cheap": {"max": {"index": 70, "task_usd": 0.1}},
        }})

    def test_a_failed_seat_never_sets_the_cost_line_for_the_seats_that_can_work(self):
        picked = thebees_config.choose(thebees_config.load(), "top", {"c": 0, "d": 0, "f": "failed"})
        self.assertEqual(picked["harness"], "d")

    def test_a_failed_seat_does_not_dock_the_seats_that_can_work_by_its_own_price(self):
        with open(self.config, "w") as f:
            f.write(
                "seats: {u: {kind: claude}, c: {kind: codex}, f: {kind: cmd}}\n"
                "models:\n  - {model: custom, index: 60, seats: [u]}\n  - {model: lean, index: 60, effort: high, seats: [c]}\n"
                "  - {model: pricey, index: 60, effort: high, seats: [f]}\n"
                "roles: {worker: {min: 55, max: 65}}\n"
            )
        self.put({"models": {"lean": {"high": {"index": 60, "task_usd": 1.0}}, "pricey": {"high": {"index": 60, "task_usd": 16.0}}}})
        cfg = thebees_config.load()
        self.assertEqual(thebees_config.choose(cfg, "worker", {"u": 50, "c": 0, "f": "failed"})["harness"], "u")
        self.assertEqual(thebees_config.choose(cfg, "worker", {"u": 50, "c": 0, "f": "throttled"})["harness"], "u")

    def test_a_working_cheap_seat_does_set_the_line(self):
        picked = thebees_config.choose(thebees_config.load(), "top", {"c": 0, "d": 0, "f": 0})
        self.assertEqual(picked["harness"], "f")


class PickTests(RatingsCase):
    def setUp(self):
        super().setUp()
        self.rewrite("", "")

    def pick(self, scores, load=None):
        return thebees_config.choose(thebees_config.load(), "top", scores, load)

    def rewrite(self, old, new):
        with open(self.config, "w") as f:
            f.write(PICK_CONFIG.replace(old, new) if old else PICK_CONFIG)

    def test_a_model_on_the_line_wins_over_more_headroom_elsewhere(self):
        self.assertEqual(self.pick({"a": 40, "b": 0})["model"], "house/lean")

    def test_each_doubling_of_cost_is_worth_the_weight(self):
        # big costs 5 times lean: log2(5) * 30 = 69.7 points.
        self.assertEqual(self.pick({"a": 69, "b": 0})["harness"], "b")
        self.assertEqual(self.pick({"a": 70, "b": 0})["harness"], "a")

    def test_live_members_still_push_work_off_the_line(self):
        self.assertEqual(self.pick({"a": 0, "b": 0}, {"b": 6})["harness"], "b")
        self.assertEqual(self.pick({"a": 0, "b": 0}, {"b": 7})["harness"], "a")

    def test_a_throttled_seat_takes_its_model_off_the_line(self):
        self.assertEqual(self.pick({"a": -30, "b": "throttled"})["harness"], "a")

    def test_a_dearer_model_is_on_the_line_only_when_it_is_clearly_more_capable(self):
        for index, wins in ((76, "big"), (75, "house/lean")):
            self.put({"models": {"big": {"max": {"index": index, "task_usd": 10}}, "lean": {"max": {"index": 70, "task_usd": 2}}}})
            self.assertEqual(self.pick({"a": 1, "b": 0})["model"], wins, index)

    def test_an_unrated_model_gains_nothing_by_being_unrated(self):
        self.rewrite("roles:", "  - {model: unknown, index: 70, effort: max, seats: [a]}\nroles:")
        self.assertEqual(self.pick({"a": 40, "b": 0})["model"], "house/lean")

    def test_weight_zero_turns_it_off_and_leaves_the_tie_breaker(self):
        self.rewrite("roles:", "pareto_weight: 0\nroles:")
        self.assertEqual(self.pick({"a": 6, "b": 5})["harness"], "a")
        self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "house/lean")

    def test_without_ratings_headroom_decides_as_before(self):
        os.remove(self.path)
        self.assertEqual(self.pick({"a": 6, "b": 5})["harness"], "a")
        self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "big")

    def test_a_star_model_is_priced_as_the_model_it_resolves_to(self):
        self.rewrite("house/lean", "gpt-*-sol")
        self.put({"models": {"gpt-6.2-sol": {"max": {"index": 70, "task_usd": 1}}, "big": {"max": {"index": 70, "task_usd": 5}}}})
        with mock.patch.object(thebees_config, "codex_catalog", return_value=["gpt-6.1-sol", "gpt-6.2-sol"]):
            self.assertEqual(self.pick({"a": 5, "b": 5})["harness"], "b")

    def test_a_free_task_is_the_cheapest_not_unrated_and_not_a_division_by_zero(self):
        self.put({"models": {"lean": {"max": {"index": 70, "task_usd": 0}}, "big": {"max": {"index": 70, "task_usd": 5}}}})
        self.assertEqual(self.pick({"a": 40, "b": 0})["harness"], "b")
        self.put({"models": {"lean": {"max": {"index": 70, "task_usd": 0}}, "big": {"max": {"index": 70, "task_usd": 0}}}})
        self.assertEqual(self.pick({"a": 5, "b": 4})["harness"], "a")

    def test_a_task_that_costs_next_to_nothing_is_priced_at_a_floor_so_the_dock_stays_finite(self):
        self.put({"models": {"lean": {"max": {"index": 70, "task_usd": 0}}, "big": {"max": {"index": 70, "task_usd": 1e-12}}}})
        self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "house/lean")

    def test_a_broken_file_warns_and_does_not_stop_the_pick(self):
        self.put("{")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.pick({"a": 5, "b": 5})["model"], "big")
        self.assertIn("picking without ratings", err.getvalue())


if __name__ == "__main__":
    unittest.main()
