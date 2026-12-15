"""The `schema: 1` contract `thebees headroom --json` prints for the Headroom app, and the reserve policy behind it.

The golden envelope in fixtures/headroom-readings.json is decoded by the Swift tests too. Rewrite it after a deliberate
change with `PYTHONPATH=src:tests:. python tests/test_headroom_contract.py --regenerate`."""
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

from thebees import blocks, headroom, usage_live
from thebees import config as thebees_config

try:
    from tests.test_usage_live import DAY, LiveCase
except ModuleNotFoundError:
    from test_usage_live import DAY, LiveCase

GOLDEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "headroom-readings.json")
NOW = 1765800000.0
HOUR = 3600
SECTION = "headroom: {daily_pct: 14, floor_pct: 5}\n"
ROUTES = "models:\n  - {model: m, index: 55, seats: [%s]%s}\nroles:\n  worker: {min: 50, max: 60}\n"
ACCOUNT_KEYS = {
    "id", "name", "subtitle", "vendor", "kind", "meter", "seats", "seat_scores", "windows", "limits", "state", "reason", "score",
    "reserve_pct", "blocked", "busy", "rolled", "age_s", "source", "note", "command",
}
SEAT_SCORE_KEYS = {"seat", "score", "state", "reason", "weight", "reserve_pct", "blocked"}
WINDOW_KEYS = {"length_h", "used", "left_h", "resets_at", "rolled"}
SEAT_KEYS = {"kind", "meter", "score", "failed", "rolled", "age_s", "source", "note", "windows", "limits", "account_id"}
GOLDEN_CONFIG = """\
headroom: {daily_pct: 14, floor_pct: 5, refresh_minutes: 10}
seats:
  claude: {kind: claude}
  claude-rush: {kind: claude, account: claude-rush, reserve_pct: 80}
  claude-hold: {kind: claude, account: claude-hold, reserve_pct: 80}
  agy: {kind: agy, command: [agy]}
  agy-worker: {kind: agy, command: [agy], weight: 0.5, writes: true}
  codex: {kind: codex}
  claude-blocked: {kind: claude, account: claude-blocked}
  omp: {kind: omp}
"""


def write(path, text, stamp):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.utime(path, (stamp, stamp))


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def put_limits(state, account, now, *, week, five=20, days=3, age_s=120, **named):
    """A saved status line: percent used of the week and the five hours, and {limit: (used, seconds to its reset)}."""
    limits = {
        "five_hour": {"used_percentage": five, "resets_at": now + 2 * HOUR},
        "seven_day": {"used_percentage": week, "resets_at": now + days * DAY},
        **{name: {"used_percentage": used, "resets_at": now + left} for name, (used, left) in named.items()},
    }
    write(os.path.join(state, ".headroom", "claude", f"{account}.json"), json.dumps({"rate_limits": limits}), now - age_s)


def put_quota(command, now, *, week_free, five_free=80, five_left=2 * HOUR, days=3, age_s=60, pool=headroom.AGY_POOL):
    """A saved `agy -p /quota` table for `command`, in the state dir the environment names."""
    table = (
        f"{pool}\tWeekly Limit Remaining\t{week_free}%\t{iso(now + days * DAY)}\n"
        f"{pool}\tFive Hour Limit Remaining\t{five_free}%\t{iso(now + five_left)}\n"
    )
    write(headroom.agy_cache_paths(command)[0], table, now - age_s)


def block(seat, *, overdue=False):
    now = time.time()
    mark = blocks.Mark("billing", "out of credits", now - 1200, now - 500, 300) if overdue else blocks.Mark.new(
        blocks.Fatal("billing", "out of credits"))
    blocks.write(blocks.Key("seat", seat), mark)


def golden_text():
    """The golden envelope, read from saved meters in a private home at a fixed `now`."""
    with tempfile.TemporaryDirectory() as tmp:
        state, config = os.path.join(tmp, "state"), os.path.join(tmp, "thebees.yaml")
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME")}
        env.update(HOME=tmp, THEBEES_HOME=tmp, THEBEES_STATE_DIR=state, THEBEES_CONFIG=config)
        with mock.patch.dict(os.environ, env, clear=True):
            write(config, GOLDEN_CONFIG, NOW)
            put_limits(state, "claude", NOW, week=20, days=2, fable=(45, 2 * DAY), sonnet=(90, -HOUR))
            put_limits(state, "claude-rush", NOW, week=15, days=1)
            put_limits(state, "claude-hold", NOW, week=25)
            put_limits(state, "claude-blocked", NOW, week=2, days=1)
            put_quota(["agy"], NOW, week_free=70, five_left=-HOUR)
            broken = {"primary": None, "secondary": {"used_percent": 50, "window_minutes": 10080, "resets_at": "soon"}}
            event = {"timestamp": iso(NOW - 30), "payload": {"rate_limits": broken}}
            write(os.path.join(tmp, ".codex", "sessions", "2025", "12", "15", "rollout-a.jsonl"), json.dumps(event) + "\n", NOW - 30)
            block("claude-blocked")
            cfg = thebees_config.load()
            found = headroom.envelope(cfg, headroom.readings(cfg, now=NOW, cloud_only=True), NOW)
    return json.dumps(found, indent=2) + "\n"


class GoldenTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        with open(GOLDEN, encoding="utf-8") as f:
            cls.text = f.read()
        cls.envelope = json.loads(cls.text)
        cls.accounts = {account["name"]: account for account in cls.envelope["accounts"]}

    def test_the_envelope_matches_the_golden_file_byte_for_byte(self):
        self.assertEqual(golden_text(), self.text)

    def test_every_object_has_exactly_the_contract_keys(self):
        self.assertEqual(set(self.envelope), {
            "schema", "now", "daily_pct", "floor_pct", "refresh_minutes", "best", "vendors", "accounts", "seats",
        })
        self.assertEqual((self.envelope["schema"], self.envelope["now"]), (1, NOW))
        for name, account in self.accounts.items():
            with self.subTest(account=name):
                self.assertEqual(set(account), ACCOUNT_KEYS)
                self.assertIsInstance(account["score"], (float, type(None)))
                for scored in account["seat_scores"]:
                    self.assertEqual(set(scored), SEAT_SCORE_KEYS)
                    self.assertIsInstance(scored["score"], (float, type(None)))
                for window in account["windows"]:
                    self.assertEqual(set(window), WINDOW_KEYS)
                for limit in account["limits"].values():
                    self.assertEqual(set(limit), WINDOW_KEYS | {"score"})
                    self.assertIsInstance(limit["score"], (float, type(None)))
        for name, seat in self.envelope["seats"].items():
            with self.subTest(seat=name):
                self.assertEqual(set(seat), SEAT_KEYS)

    def test_accounts_are_grouped_by_vendor_and_leave_out_seats_without_a_meter(self):
        self.assertEqual(list(self.accounts), ["claude", "claude-rush", "claude-hold", "claude-blocked", "agy", "codex"])
        self.assertIn("omp", self.envelope["seats"])
        self.assertIsNone(self.envelope["seats"]["omp"]["account_id"])

    def test_the_best_account_and_each_vendors_representative_are_ready_and_unblocked_when_one_is(self):
        self.assertEqual(self.envelope["best"], "claude:claude")
        self.assertEqual(self.envelope["vendors"], [
            {"vendor": "anthropic", "account_id": "claude:claude"},
            {"vendor": "google", "account_id": "agy:agy:Gemini Models"},
            {"vendor": "openai", "account_id": "codex:~/.codex"},
        ])
        blocked = self.accounts["claude-blocked"]
        self.assertTrue(blocked["blocked"])
        self.assertEqual((blocked["state"], blocked["reason"]), ("ok", None))
        self.assertGreater(blocked["score"], self.accounts["claude"]["score"])

    def test_each_state_is_structured(self):
        def outcome(name):
            account = self.accounts[name]
            return account["state"], account["reason"], account["reserve_pct"]

        self.assertEqual(outcome("claude"), ("ok", None, None))
        self.assertEqual(outcome("claude-rush"), ("ok", None, 80.0))
        self.assertAlmostEqual(self.accounts["claude-rush"]["score"], (85 - 80) - (14 * 20 / 100) / 24 * 24)
        self.assertEqual(outcome("claude-hold"), ("throttled", "reserve", 80.0))
        self.assertIsNone(self.accounts["claude-hold"]["score"])
        self.assertEqual(self.envelope["seats"]["claude-hold"]["score"], "reserved")
        self.assertEqual(outcome("codex"), ("failed", "meter_failed", None))
        self.assertEqual(self.accounts["codex"]["windows"], [])
        self.assertTrue(self.envelope["seats"]["codex"]["failed"])

    def test_seats_on_one_account_share_a_row_and_keep_their_own_scores(self):
        agy = self.accounts["agy"]
        self.assertEqual((agy["seats"], agy["subtitle"]), (["agy", "agy-worker"], "agy, agy-worker"))
        lead, worker = agy["seat_scores"]
        self.assertEqual((lead["weight"], worker["weight"]), (1, 0.5))
        self.assertAlmostEqual(worker["score"], lead["score"] / 2)
        self.assertEqual(agy["score"], lead["score"])

    def test_windows_and_limits_whose_reset_has_passed_are_rolled(self):
        five = next(w for w in self.accounts["agy"]["windows"] if w["length_h"] == 5.0)
        self.assertEqual((five["rolled"], five["used"], five["resets_at"]), (True, 0.0, NOW + 4 * HOUR))
        self.assertTrue(self.accounts["agy"]["rolled"])
        limits = self.accounts["claude"]["limits"]
        self.assertEqual((limits["fable"]["rolled"], limits["fable"]["resets_at"]), (False, NOW + 2 * DAY))
        self.assertEqual((limits["sonnet"]["rolled"], limits["sonnet"]["used"]), (True, 0.0))
        self.assertEqual(limits["sonnet"]["resets_at"], NOW - HOUR + 7 * DAY)


class ContractCase(LiveCase):
    def setUp(self):
        super().setUp()
        self.inproc()

    def envelope(self, *flags, env=None):
        res = self.thebees("headroom", *flags, "--json", env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def accounts(self, *flags, env=None):
        return {account["name"]: account for account in self.envelope(*flags, env=env)["accounts"]}

    def fake_agy(self, body):
        return self.script("bin/fake-agy", "#!/bin/sh\n" + body)

    def limits(self, account="claude", **used):
        put_limits(self.state, account, time.time(), **used)


class CloudOnlyTest(ContractCase):
    CONFIG = SECTION + "seats:\n  claude: {kind: claude}\n"

    def test_cloud_only_never_contacts_the_local_server(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        probe = f"http://127.0.0.1:{listener.getsockname()[1]}/health"
        self.use(self.CONFIG + f"  gpu: {{kind: cmd, local: true, probe: '{probe}', probe_timeout: 30}}\n")
        self.limits(week=40)
        found = self.envelope("--cloud-only")
        self.assertEqual([account["name"] for account in found["accounts"]], ["claude"])
        self.assertNotIn("gpu", found["seats"])
        listener.settimeout(0.2)
        with self.assertRaises(TimeoutError):
            listener.accept()

    def test_cloud_accounts_are_read_when_redis_is_unreachable(self):
        self.use(self.CONFIG + "  gpu: {kind: cmd, local: true}\n")
        self.limits(week=40)
        down = {"THEBEES_REDIS_URL": "redis://127.0.0.1:1/0"}
        for flags in ((), ("--cloud-only",)):
            with self.subTest(flags=flags):
                found = self.envelope(*flags, env=down)
                self.assertEqual(found["best"], "claude:claude")
                self.assertEqual("gpu" in found["seats"], not flags)

    def test_a_malformed_config_is_one_line_on_stderr(self):
        for text in ("seats: {claude: [\n", "- just\n- a list\n"):
            with self.subTest(text=text):
                self.use(text)
                res = self.thebees("headroom", "--cloud-only", "--json")
                self.assertEqual((res.returncode, res.stdout), (1, ""))
                self.assertEqual(len(res.stderr.strip().splitlines()), 1, res.stderr)
                self.assertTrue(res.stderr.startswith("thebees config: "), res.stderr)

    def test_without_a_config_file_the_default_metered_seats_are_listed(self):
        self.assertFalse(os.path.exists(self.env["THEBEES_CONFIG"]))
        found = self.envelope("--cloud-only")
        self.assertEqual([account["name"] for account in found["accounts"]], ["claude", "codex", "agy"])
        self.assertIsNone(found["best"])
        self.assertEqual(set(found["seats"]), {"claude", "codex", "agy", "omp", "cmd"})

    def test_a_failed_meter_stays_listed_beside_a_healthy_one(self):
        self.use(self.CONFIG + "  broken: {kind: cmd, meter: {command: [/no/such/meter]}}\n  omp: {kind: omp}\n")
        self.limits(week=40)
        accounts = self.accounts("--cloud-only")
        self.assertEqual(list(accounts), ["claude", "broken"])
        self.assertEqual(accounts["claude"]["state"], "ok")
        broken = accounts["broken"]
        self.assertEqual((broken["id"], broken["state"], broken["reason"]), ("command:broken", "failed", "meter_failed"))
        self.assertIn("/no/such/meter", broken["note"])
        self.assertIsNone(broken["command"])


class RefreshTest(ContractCase):
    def test_refresh_reads_live_and_prints_the_same_envelope(self):
        _, calls = self.fake_claude("claude", self.claude_report(week=35))
        meter = self.script("meter.py", "print(12.5)\n")
        self.use(SECTION + f"seats:\n  claude: {{kind: claude}}\n  tool: {{kind: cmd, meter: {{command: ['{sys.executable}', '{meter}']}}}}\n")
        self.limits(week=90)
        cached = self.envelope("--cloud-only")
        self.assertEqual(self.calls(calls), [])
        live = self.envelope("--cloud-only", "--refresh")
        self.assertEqual(len(self.calls(calls)), 1)
        self.assertEqual(set(live), set(cached))
        self.assertEqual(
            {name: set(seat) for name, seat in live["seats"].items()}, {name: set(seat) for name, seat in cached["seats"].items()},
        )
        claude, tool = live["accounts"]
        self.assertEqual([w["used"] for w in claude["windows"]], [80.0, 35.0])
        self.assertEqual((claude["age_s"], claude["source"], claude["busy"]), (0.0, "live", False))
        self.assertEqual((tool["state"], tool["score"]), ("ok", 12.5))

    def test_an_account_another_process_is_refreshing_is_busy_and_keeps_its_cached_reading(self):
        self.fake_claude("claude", self.claude_report(week=35))
        self.fake_agy("exit 1\n")
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n  other: {kind: claude, account: other}\n  agy: {kind: agy, command: [fake-agy]}\n")
        self.limits(week=40, age_s=400)
        put_quota(["fake-agy"], time.time(), week_free=70, age_s=400)
        cache = headroom.cache_dir()
        with usage_live.try_refresh_lock(usage_live.claude_live_paths(cache, "claude")[2]) as held, \
                usage_live.try_refresh_lock(headroom.agy_cache_paths(["fake-agy"])[0] + ".lock") as agy_held:
            self.assertEqual((held, agy_held), ((True, None), (True, None)))
            accounts = self.accounts("--cloud-only", "--refresh")
        for name in ("claude", "agy"):
            with self.subTest(account=name):
                self.assertTrue(accounts[name]["busy"])
                self.assertEqual(accounts[name]["state"], "ok")
                self.assertAlmostEqual(accounts[name]["age_s"], 400, delta=30)
        self.assertFalse(accounts["other"]["busy"])
        self.assertEqual(accounts["other"]["age_s"], 0.0)
        self.assertFalse(self.accounts("--cloud-only", "--refresh")["claude"]["busy"])

    def test_a_busy_account_with_no_cache_has_no_age(self):
        self.fake_claude("claude", self.claude_report())
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n")
        with usage_live.try_refresh_lock(usage_live.claude_live_paths(headroom.cache_dir(), "claude")[2]):
            claude = self.accounts("--cloud-only", "--refresh")["claude"]
        self.assertEqual((claude["busy"], claude["age_s"], claude["state"], claude["reason"]), (True, None, "unknown", "no_data"))

    def test_seats_that_race_for_one_stale_account_both_get_the_new_reading(self):
        report = self.script("report.txt", self.claude_report(week=35), executable=False)
        _, calls = self.fake_claude("claude", body=f'sleep 1; cat "{report}"\n')
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n  omp: {kind: omp, meter: claude, account: claude}\n")
        self.limits(week=90, age_s=7200)
        found = self.envelope("--cloud-only")
        self.assertEqual(len(self.calls(calls)), 1)
        self.assertEqual([found["seats"][name]["windows"][1]["used"] for name in ("claude", "omp")], [35.0, 35.0])
        self.assertFalse(found["accounts"][0]["busy"])

    def test_a_failed_agy_fails_every_pool_it_reads(self):
        self.fake_agy("exit 1\n")
        self.use(SECTION + "seats:\n  agy: {kind: agy, command: [fake-agy]}\n"
                 "  other: {kind: agy, command: [fake-agy], meter: {agy: Claude and GPT models}}\n")
        accounts = self.accounts("--cloud-only", "--refresh")
        self.assertEqual([accounts[name]["state"] for name in ("agy", "other")], ["failed", "failed"])

    def test_the_refresh_action_keeps_its_own_json_shape(self):
        self.fake_claude("claude", self.claude_report())
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n")
        rows = json.loads(self.thebees("headroom", "refresh", "--json").stdout)
        self.assertEqual(set(rows["claude"]), {
            "meter", "score", "failed", "rolled", "age_s", "source", "note", "windows", "limits", "status",
        })
        self.assertEqual(rows["claude"]["status"], "refreshed")


class ReserveTest(ContractCase):
    SEATS = SECTION + "seats:\n  claude: {kind: claude, reserve_pct: 80}\n"

    def pick(self):
        return self.thebees("headroom", "--pick", "worker")

    def assert_nothing_to_pick(self):
        res = self.pick()
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("no unthrottled seat", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_the_config_accepts_a_percent_below_a_hundred_and_names_the_key_otherwise(self):
        for good in ("0", "80", "99.5", "null"):
            with self.subTest(value=good):
                self.use(f"seats:\n  a: {{kind: claude, reserve_pct: {good}}}\n")
                self.cfg()
        for bad in ("true", ".nan", ".inf", "-1", "100", "'80'", "[80]"):
            with self.subTest(value=bad):
                self.use(f"seats:\n  a: {{kind: claude, reserve_pct: {bad}}}\n")
                with self.assertRaisesRegex(SystemExit, r"seats\.a\.reserve_pct"):
                    self.cfg()

    def test_the_boundary_is_held_and_what_is_above_it_scores_the_spendable_slice(self):
        def score(used, **entry):
            windows = [{"used": used, "length_h": 168.0, "left_h": 48.0, "rolled": False}]
            return headroom.score({"windows": windows, **entry}, 14, 5, 80)

        self.assertEqual(score(20.0), "reserved")
        self.assertAlmostEqual(score(19.0), 1 - (14 * 20 / 100) / 24 * 48)
        self.assertEqual(score(25.0, limit_reached="primary"), "reserved")
        self.assertEqual(score(10.0, limit_reached="primary"), "throttled")
        self.assertEqual(score(10.0, throttled=True), "throttled")

    def test_a_reserved_seat_under_the_floor_is_never_restored_as_the_only_overdue_candidate(self):
        block("claude", overdue=True)
        self.limits(week=25, five=98)
        self.use(self.SEATS.replace(", reserve_pct: 80", "") + ROUTES % ("claude", ""))
        self.assertEqual(self.accounts("--cloud-only")["claude"]["reason"], "floor")
        self.assertEqual(json.loads(self.pick().stdout)["harness"], "claude")
        self.use(self.SEATS + ROUTES % ("claude", ""))
        claude = self.accounts("--cloud-only")["claude"]
        self.assertEqual((claude["state"], claude["reason"], claude["blocked"]), ("throttled", "reserve", False))
        self.assert_nothing_to_pick()

    def test_every_seat_on_the_account_keeps_the_largest_reserve(self):
        self.use(
            SECTION + "seats:\n  omp: {kind: omp, meter: claude, account: claude}\n  low: {kind: claude, reserve_pct: 30}\n"
            "  high: {kind: claude, reserve_pct: 80}\n  apart: {kind: claude, account: apart}\n" + ROUTES % ("omp, low, high, apart", "")
        )
        self.limits(week=25)
        self.limits("apart", week=60)
        found = self.envelope("--cloud-only")
        self.assertEqual({found["seats"][name]["score"] for name in ("omp", "low", "high")}, {"reserved"})
        shared, apart = sorted(found["accounts"], key=lambda account: account["id"] != "claude:claude")
        self.assertEqual({scored["reserve_pct"] for scored in shared["seat_scores"]}, {80.0})
        self.assertIsNone(apart["reserve_pct"])
        self.assertEqual(json.loads(self.pick().stdout)["harness"], "apart")

    def test_a_model_with_its_own_limit_cannot_use_a_reserved_seat(self):
        self.use(self.SEATS + ROUTES % ("claude", ", limit: fable"))
        self.limits(week=25, fable=(0, DAY))
        self.assertIsInstance(self.accounts("--cloud-only")["claude"]["limits"]["fable"]["score"], float)
        self.assert_nothing_to_pick()

    def test_named_limits_are_scored_without_the_reserve(self):
        self.use(self.SEATS + ROUTES % ("claude", ", limit: fable"))
        self.limits(week=5, days=1, fable=(40, DAY))
        fable = self.envelope("--cloud-only")["seats"]["claude"]["limits"]["fable"]
        self.assertAlmostEqual(fable["score"], 60 - 14, delta=0.1)
        self.assertEqual(json.loads(self.pick().stdout)["harness"], "claude")

    def test_a_reserve_at_or_under_the_floor_changes_nothing(self):
        for reserve in (0, 3, 5):
            with self.subTest(reserve=reserve):
                self.use(self.SEATS.replace("80", str(reserve)))
                self.limits(week=40, days=3)
                claude = self.accounts("--cloud-only")["claude"]
                self.assertIsNone(claude["reserve_pct"])
                self.assertAlmostEqual(claude["score"], 60 - 14 * 3, delta=0.1)
                self.limits(week=96)
                self.assertEqual(self.accounts("--cloud-only")["claude"]["reason"], "floor")

    def test_a_custom_picker_can_reserve_a_seat_or_one_of_its_limits(self):
        block("claude", overdue=True)
        for scores in (
            {"claude": "reserved", "claude:fable": 90}, {"claude": 90, "claude:fable": "reserved"},
            {"claude": "throttled", "claude:fable": "reserved"}, {"claude": "failed", "claude:fable": "reserved"},
        ):
            with self.subTest(scores=scores):
                picker = self.script("picker.py", f"print({json.dumps(scores)!r})\n")
                self.use(self.SEATS + ROUTES % ("claude", ", limit: fable") + f"picker: ['{sys.executable}', '{picker}']\n")
                self.assert_nothing_to_pick()
                self.assertNotIn("counting it as failed", self.pick().stderr)

    def test_a_command_meter_can_print_reserved(self):
        meter = self.script("meter.py", "print('\"reserved\"')\n")
        self.use(SECTION + f"seats:\n  tool: {{kind: cmd, meter: {{command: ['{sys.executable}', '{meter}']}}}}\n")
        tool = self.accounts("--cloud-only")["tool"]
        self.assertEqual((tool["state"], tool["reason"], tool["score"]), ("throttled", "reserve", None))
        self.assertIn("\treserved\t", self.thebees("headroom", "--cloud-only").stdout)
        self.assertEqual(json.loads(self.thebees("headroom", "--cloud-only", "--scores").stdout)["tool"], "reserved")


class AccountTest(ContractCase):
    def test_agy_wrappers_stay_apart_and_identical_commands_merge(self):
        home_a, home_b = ["env", "HOME=/tmp/a", "agy"], ["env", "HOME=/tmp/b", "agy"]
        self.use(
            SECTION + f"seats:\n  a: {{kind: agy, command: {home_a}, weight: 0.5}}\n  b: {{kind: agy, command: {home_b}}}\n"
            f"  a-again: {{kind: agy, command: {home_a}}}\n  a-pool: {{kind: agy, command: {home_a}, meter: {{agy: Other}}}}\n"
        )
        put_quota(home_a, time.time(), week_free=90)
        put_quota(home_b, time.time(), week_free=60)
        found = self.envelope("--cloud-only")
        self.assertEqual([(account["id"], account["seats"]) for account in found["accounts"]], [
            ("agy:env HOME=/tmp/a agy:Gemini Models", ["a", "a-again"]),
            ("agy:env HOME=/tmp/b agy:Gemini Models", ["b"]),
            ("agy:env HOME=/tmp/a agy:Other", ["a-pool"]),
        ])
        merged = found["accounts"][0]
        self.assertEqual(merged["command"], "env HOME=/tmp/a agy")
        self.assertEqual(merged["score"], merged["seat_scores"][1]["score"])
        self.assertEqual(found["best"], merged["id"])

        block("a-again")
        partly = self.envelope("--cloud-only")["accounts"][0]
        self.assertFalse(partly["blocked"])
        self.assertEqual(partly["score"], partly["seat_scores"][0]["score"])

        block("a")
        found = self.envelope("--cloud-only")
        blocked = found["accounts"][0]
        self.assertTrue(blocked["blocked"])
        self.assertEqual((blocked["state"], blocked["score"]), ("ok", blocked["seat_scores"][1]["score"]))
        self.assertIn("blocked: out of credits", blocked["note"])
        self.assertEqual(found["best"], "agy:env HOME=/tmp/b agy:Gemini Models")
        self.assertEqual(found["vendors"], [{"vendor": "google", "account_id": found["best"]}])

    def test_agy_seats_with_explicit_pool_group_across_distinct_wrappers(self):
        seat_cmd, worker_cmd = ["agy-seat-wrapper"], ["agy-worker-wrapper"]
        self.use(
            SECTION
            + "seats:\n"
            + f"  agy: {{kind: agy, pool: agy, command: {seat_cmd}, reserve_pct: 80}}\n"
            + f"  agy-worker: {{kind: agy, pool: agy, command: {worker_cmd}}}\n"
            + f"  agy-claude: {{kind: agy, pool: agy-claude, command: {seat_cmd}, meter: {{agy: Claude and GPT models}}}}\n"
            + f"  agy-claude-worker: {{kind: agy, pool: agy-claude, command: {worker_cmd}, meter: {{agy: Claude and GPT models}}}}\n"
        )
        put_quota(seat_cmd, time.time(), week_free=75)
        put_quota(worker_cmd, time.time(), week_free=75)
        found = self.envelope("--cloud-only")
        self.assertEqual([(account["id"], account["seats"]) for account in found["accounts"]], [
            ("agy:pool:agy:Gemini Models", ["agy", "agy-worker"]),
            ("agy:pool:agy-claude:Claude and GPT models", ["agy-claude", "agy-claude-worker"]),
        ])
        self.assertEqual({found["seats"][name]["score"] for name in ("agy", "agy-worker")}, {"reserved"})

    def test_agy_mixed_pool_and_distinct_explicit_pools_share_reserve(self):
        # Mixed implicit/explicit pool with same command (documented `pool: agy` form)
        self.use(
            SECTION
            + "seats:\n"
            + "  agy: {kind: agy, writes: true, command: [agy], reserve_pct: 80}\n"
            + "  agy-worker: {kind: agy, writes: true, command: [agy], pool: agy}\n"
            + ROUTES % ("agy, agy-worker", "")
        )
        put_quota(["agy"], time.time(), week_free=75)
        found = self.envelope("--cloud-only")
        self.assertEqual([(a["id"], a["seats"]) for a in found["accounts"]], [("agy:agy:Gemini Models", ["agy", "agy-worker"])])
        self.assertEqual({found["seats"][n]["score"] for n in ("agy", "agy-worker")}, {"reserved"})
        self.assertNotEqual(self.thebees("headroom", "--pick", "worker").returncode, 0)

        # Mixed implicit/explicit pool with distinct wrapper commands
        self.use(
            SECTION
            + "seats:\n"
            + "  agy: {kind: agy, writes: true, command: [agy-a], reserve_pct: 80}\n"
            + "  agy-worker: {kind: agy, writes: true, command: [agy-b], pool: agy}\n"
            + ROUTES % ("agy, agy-worker", "")
        )
        put_quota(["agy-a"], time.time(), week_free=75)
        put_quota(["agy-b"], time.time(), week_free=75)
        found = self.envelope("--cloud-only")
        self.assertEqual([(a["id"], a["seats"]) for a in found["accounts"]], [("agy:pool:agy:Gemini Models", ["agy", "agy-worker"])])
        self.assertEqual({found["seats"][n]["score"] for n in ("agy", "agy-worker")}, {"reserved"})
        self.assertNotEqual(self.thebees("headroom", "--pick", "worker").returncode, 0)

        # Two different explicit pools on the same agy command still share one account & reserve
        self.use(
            SECTION
            + "seats:\n"
            + "  a: {kind: agy, writes: true, command: [agy], pool: p1, reserve_pct: 80}\n"
            + "  b: {kind: agy, writes: true, command: [agy], pool: p2}\n"
            + ROUTES % ("a, b", "")
        )
        found = self.envelope("--cloud-only")
        self.assertEqual([(a["id"], a["seats"]) for a in found["accounts"]], [("agy:agy:Gemini Models", ["a", "b"])])
        self.assertEqual({found["seats"][n]["score"] for n in ("a", "b")}, {"reserved"})
        self.assertNotEqual(self.thebees("headroom", "--pick", "worker").returncode, 0)

    def test_codex_home_trailing_slash_shares_account_and_reserve(self):
        cdir = os.path.join(self.home, ".codex")
        self.use(
            SECTION
            + "seats:\n"
            + f"  a: {{kind: codex, launcher: [env, 'CODEX_HOME={cdir}', codex], reserve_pct: 80}}\n"
            + f"  b: {{kind: codex, launcher: [env, 'CODEX_HOME={cdir}/', codex]}}\n"
        )
        found = self.envelope("--cloud-only")
        self.assertEqual([(a["id"], a["seats"]) for a in found["accounts"]], [("codex:~/.codex", ["a", "b"])])
        self.assertEqual({s["reserve_pct"] for s in found["accounts"][0]["seat_scores"]}, {80.0})

    def test_plan_block_only_blocks_account_when_all_served_models_are_blocked(self):
        self.use(
            SECTION
            + "seats:\n  claude: {kind: claude}\n  lonely: {kind: claude, account: lonely}\n"
            + "roles:\n  worker: {min: 40, max: 60}\n"
            + "models:\n"
            + "  - {model: m, index: 50, seats: [claude]}\n"
            + "  - {model: other, index: 50, seats: [claude]}\n"
        )
        self.limits(week=20, days=2)
        self.limits("lonely", week=40, days=2)
        blocks.write(blocks.Key("plan", "claude", "other"), blocks.Mark.new(blocks.Fatal("plan", "plan blocked")))
        blocks.write(blocks.Key("plan", "lonely", "m"), blocks.Mark.new(blocks.Fatal("plan", "plan blocked")))
        found = self.envelope("--cloud-only")
        by_name = {a["name"]: a for a in found["accounts"]}
        self.assertFalse(by_name["claude"]["blocked"])
        self.assertFalse(by_name["lonely"]["blocked"])
        self.assertEqual(found["best"], "claude:claude")
        picked = self.thebees("headroom", "--pick", "worker")
        self.assertEqual(picked.returncode, 0, picked.stderr)
        self.assertEqual(json.loads(picked.stdout)["model"], "m")

        blocks.write(blocks.Key("plan", "claude", "m"), blocks.Mark.new(blocks.Fatal("plan", "plan blocked")))
        found = self.envelope("--cloud-only")
        self.assertTrue({a["name"]: a for a in found["accounts"]}["claude"]["blocked"])
        self.assertEqual(found["best"], "claude:lonely")

    def test_plan_block_with_unresolvable_wildcard_codex_model_does_not_crash_headroom(self):
        self.use(
            SECTION
            + "seats:\n  claude: {kind: claude}\n  codex: {kind: codex}\n"
            + "roles:\n  worker: {min: 40, max: 60}\n"
            + "models:\n"
            + "  - {model: gpt-*-astra, index: 55, seats: [codex]}\n"
            + "  - {model: gpt-*-sol, index: 50, seats: [codex]}\n"
            + "  - {model: gpt-*-terra, index: 45, seats: [codex]}\n"
        )
        self.limits(week=20, days=2)
        blocks.write(blocks.Key("plan", "codex", "gpt-6-terra"), blocks.Mark.new(blocks.Fatal("plan", "plan blocked")))
        # Partial catalog: gpt-*-astra cannot resolve, gpt-*-sol is usable, gpt-*-terra is plan-blocked.
        catalog = os.path.join(self.codex, "models_cache.json")
        write(catalog, json.dumps({"models": [{"slug": "gpt-6-sol"}, {"slug": "gpt-6-terra"}]}), time.time())
        found = self.envelope("--cloud-only")
        by_name = {a["name"]: a for a in found["accounts"]}
        self.assertFalse(by_name["codex"]["blocked"])
        self.assertEqual(self.thebees("headroom", "--cloud-only").returncode, 0)

        # Missing catalog: neither JSON nor table crashes; codex becomes blocked because no wildcard resolves.
        os.unlink(catalog)
        found = self.envelope("--cloud-only")
        by_name = {a["name"]: a for a in found["accounts"]}
        self.assertTrue(by_name["codex"]["blocked"])
        self.assertEqual(self.thebees("headroom", "--cloud-only").returncode, 0)

    def test_cloud_only_never_calls_redis_connect(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        redis_url = f"redis://127.0.0.1:{listener.getsockname()[1]}/0"
        self.use(
            SECTION
            + "seats:\n  claude: {kind: claude}\n  box: {kind: cmd, local: true, probe: 'http://127.0.0.1:9/v1/models'}\n"
        )
        self.limits(week=20, days=2)
        found = self.envelope("--cloud-only", env={"THEBEES_REDIS_URL": redis_url})
        self.assertEqual([a["id"] for a in found["accounts"]], ["claude:claude"])
        listener.settimeout(0.2)
        with self.assertRaises(TimeoutError):
            listener.accept()

    def test_command_meter_ignores_reserve_pct_in_account_display(self):
        meter = self.script("meter-res.py", "print(10)\n")
        self.use(SECTION + f"seats:\n  tool: {{kind: cmd, reserve_pct: 50, meter: {{command: ['{sys.executable}', '{meter}']}}}}\n")
        tool = self.accounts("--cloud-only")["tool"]
        self.assertEqual((tool["state"], tool["score"], tool["reserve_pct"]), ("ok", 10.0, None))
        self.assertIsNone(tool["seat_scores"][0]["reserve_pct"])

    def test_shared_account_is_busy_when_any_sibling_seat_is_busy(self):
        cfg = {
            "seats": {
                "a": {"kind": "claude", "account": "shared"},
                "b": {"kind": "claude", "account": "shared"},
            },
            "models": [],
            "headroom": {"daily_pct": 14.0, "floor_pct": 5.0},
        }
        base_row = {
            "kind": "claude", "meter": "claude", "score": 20.0, "failed": False, "rolled": False,
            "age_s": 5.0, "source": "live", "note": "", "windows": [{"length_h": 168.0, "used": 20.0, "left_h": 72.0, "resets_at": 2000.0, "rolled": False}],
            "limits": {}, "reason": None,
        }
        rows = {"a": {**base_row, "status": "fresh"}, "b": {**base_row, "status": "busy"}}
        acct = headroom.account_row(cfg, "claude:shared", ["a", "b"], rows, set())
        self.assertTrue(acct["busy"])

    def test_a_vendor_with_no_ready_account_shows_its_least_used_one_then_its_first(self):
        self.use(SECTION + "seats:\n  none: {kind: claude, account: none}\n  worn: {kind: claude, account: worn}\n"
                 "  fresher: {kind: claude, account: fresher}\n")
        empty = self.envelope("--cloud-only")
        self.assertEqual((empty["best"], empty["vendors"]), (None, [{"vendor": "anthropic", "account_id": "claude:none"}]))
        self.limits("worn", week=99, five=0)
        self.limits("fresher", week=96, five=50)
        self.assertEqual(self.envelope("--cloud-only")["vendors"][0]["account_id"], "claude:fresher")

    def test_keys_and_commands_name_the_login_behind_a_seat(self):
        def described(seat, **env):
            cfg = {"seats": {"s": seat}, "headroom": None}
            with mock.patch.dict(os.environ, env):
                return headroom.meter_key(cfg, "s"), headroom.interactive_command(cfg, "s")

        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        default_codex = {"CODEX_HOME": os.path.join(self.home, ".codex")}
        work_codex = {"CODEX_HOME": os.path.join(self.home, ".codex work")}
        launcher = ["env", "CLAUDE_CONFIG_DIR=/x/.claude-work", "claude"]
        for seat, env, expected in (
            ({"kind": "claude"}, {}, ("claude:claude", "claude")),
            ({"kind": "claude", "account": ".claude-rush"}, {}, ("claude:claude-rush", "CLAUDE_CONFIG_DIR=~/.claude-rush claude")),
            ({"kind": "claude", "account": "rush", "launcher": ["claude"]}, {}, ("claude:rush", "CLAUDE_CONFIG_DIR=~/.rush claude")),
            ({"kind": "claude", "launcher": launcher}, {}, ("claude:claude-work", "env CLAUDE_CONFIG_DIR=/x/.claude-work claude")),
            ({"kind": "claude", "launcher": ["claude-sigint"]}, {}, ("claude:claude-sigint", "claude-sigint")),
            ({"kind": "omp", "meter": "claude", "account": "rush", "launcher": ["my-omp"]}, {}, ("claude:rush", "CLAUDE_CONFIG_DIR=~/.rush claude")),
            ({"kind": "codex"}, default_codex, ("codex:~/.codex", "codex")),
            ({"kind": "codex"}, work_codex, ("codex:~/.codex work", "CODEX_HOME=~/'.codex work' codex")),
            ({"kind": "codex", "launcher": ["env", "CODEX_HOME=/x/codex", "codex"]}, {}, ("codex:/x/codex", "CODEX_HOME=/x/codex codex")),
            ({"kind": "agy"}, {}, ("agy:agy:Gemini Models", "agy")),
            ({"kind": "agy", "command": ["my agy", 5]}, {}, ("agy:'my agy' 5:Gemini Models", "'my agy' 5")),
            ({"kind": "cmd", "meter": {"command": ["m"]}}, {}, ("command:s", None)),
            ({"kind": "omp"}, {}, (None, None)),
            ({"kind": "claude", "local": True}, {}, (None, None)),
        ):
            with self.subTest(seat=seat, env=env):
                self.assertEqual(described(seat, **env), expected)

    def test_resets_that_have_passed_roll_in_windows_and_limits(self):
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n")
        now = time.time()
        self.limits(week=90, days=-1, fable=(95, -HOUR))
        found = self.envelope("--cloud-only")
        for source in (found["accounts"][0], found["seats"]["claude"]):
            week = next(w for w in source["windows"] if w["length_h"] == 168.0)
            for window, reset in ((week, now + 6 * DAY), (source["limits"]["fable"], now - HOUR + 7 * DAY)):
                self.assertEqual((window["rolled"], window["used"]), (True, 0.0))
                self.assertAlmostEqual(window["resets_at"], reset, delta=60)


if __name__ == "__main__":
    if sys.argv[1:] == ["--regenerate"]:
        with open(GOLDEN, "w", encoding="utf-8") as golden:
            golden.write(golden_text())
    else:
        unittest.main()
