"""The `schema: 1` contract `thebees headroom --json` prints for the Headroom app, and the reserve policy behind it.

The golden envelope in fixtures/headroom-readings.json is decoded by the Swift tests too. Rewrite it after a deliberate
change with `PYTHONPATH=src:tests:. python tests/test_headroom_contract.py --regenerate`."""
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from thebees import blocks, headroom, usage_live
from thebees import config as thebees_config

try:
    from tests.test_usage_live import DAY, LiveCase, read_text
    from tests.test_worker_e2e import wait_gone
except ModuleNotFoundError:
    from test_usage_live import DAY, LiveCase, read_text
    from test_worker_e2e import wait_gone

GOLDEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "headroom-readings.json")
NOW = 1765800000.0
HOUR = 3600
SECTION = "headroom: {daily_pct: 14, floor_pct: 5}\n"
ROUTES = "models:\n  - {model: m, index: 55, seats: [%s]%s}\nroles:\n  worker: {min: 50, max: 60}\n"
ACCOUNT_KEYS = {
    "id", "name", "subtitle", "vendor", "kind", "meter", "seats", "seat_scores", "windows", "limits", "state", "reason", "score",
    "reserve_pct", "blocked", "busy", "refresh_failed", "rolled", "age_s", "reading_at", "source", "note", "command",
}
SEAT_SCORE_KEYS = {"seat", "score", "state", "reason", "weight", "reserve_pct", "blocked", "age_s", "reading_at", "busy", "refresh_failed"}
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


def digest(command):
    return hashlib.sha1("\0".join(command).encode()).hexdigest()[:12]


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
            found["config_path"] = "/Users/me/.config/thebees/config.yaml"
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
            "schema", "now", "config_path", "configured", "daily_pct", "floor_pct", "refresh_minutes", "best", "vendors", "accounts", "seats",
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
            {"vendor": "google", "account_id": "agy:default:Gemini Models"},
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


class CommandLineTest(ContractCase):
    def test_the_report_names_the_config_file_it_read(self):
        self.use(SECTION)
        path = self.env["THEBEES_CONFIG"]
        legacy = os.path.join(self.home, ".config", "swarm", "config.yaml")
        for value, expected in (
            (path, os.path.realpath(path)),
            (os.path.relpath(path), os.path.realpath(path)),
            ("", os.path.realpath(legacy)),
        ):
            with self.subTest(value=value):
                write(legacy, SECTION, time.time())
                self.assertEqual(self.envelope("--cloud-only", env={"THEBEES_CONFIG": value})["config_path"], expected)

    def test_report_flags_are_refused_where_they_would_do_nothing(self):
        ran = os.path.join(self.tmp, "ran")
        for mode in (("detect",), ("refresh",), ("--pick", "worker"), ("tee", "--", "/usr/bin/touch", ran)):
            for flag in ("--cloud-only", "--refresh"):
                with self.subTest(mode=mode, flag=flag):
                    res = self.thebees("headroom", flag, *mode)
                    self.assertEqual((res.returncode, res.stdout), (2, ""))
                    self.assertEqual(len(res.stderr.splitlines()), 1, res.stderr)
                    self.assertIn(f"with {mode[0]}", res.stderr)
        self.assertFalse(os.path.exists(ran))

    def test_an_agy_command_must_be_a_list_of_words_and_is_not_repeated(self):
        for bad in ("sk-hunter2", "[]", "[agy, 5]", "{sk-hunter2: 1}", "''"):
            with self.subTest(command=bad):
                self.use(SECTION + f"seats:\n  claude: {{kind: claude}}\n  agy: {{kind: agy, command: {bad}}}\n")
                res = self.thebees("headroom", "--cloud-only", "--json")
                self.assertEqual(res.returncode, 1)
                self.assertIn("seats.agy.command must be a non-empty list of strings", res.stderr)
                self.assertNotIn("sk-hunter2", res.stderr)
        self.use(SECTION + "seats:\n  agy: {kind: agy, command: null}\n")
        self.assertEqual(self.accounts("--cloud-only")["agy"]["id"], "agy:default:Gemini Models")

    def test_a_command_that_is_no_list_on_a_borrowed_agy_meter_does_not_abort_the_report(self):
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n  tool: {kind: cmd, command: 123, meter: agy}\n")
        self.limits(week=40)
        put_quota(["agy"], time.time(), week_free=80)
        for flags in (("--cloud-only",), ("--cloud-only", "--refresh")):
            with self.subTest(flags=flags):
                accounts = self.accounts(*flags)
                self.assertEqual({name: account["state"] for name, account in accounts.items()}, {"claude": "ok", "tool": "failed"})
                self.assertEqual(accounts["tool"]["id"], f"agy:invalid-{digest(['invalid', 'tool'])}:Gemini Models")
                self.assertIsNone(accounts["tool"]["command"])

    def test_config_path_resolves_symlinks_before_dotdot(self):
        nested = os.path.join(self.tmp, "nested", "test")
        os.makedirs(nested, exist_ok=True)
        real_cfg = os.path.join(self.tmp, "nested", "config.yaml")
        write(real_cfg, SECTION + "seats:\n  claude: {kind: claude}\n", time.time())
        link = os.path.join(self.tmp, "link")
        os.symlink(nested, link)
        via_link = os.path.join(link, "..", "config.yaml")
        found = self.envelope("--cloud-only", env={"THEBEES_CONFIG": via_link})
        self.assertEqual(found["config_path"], os.path.realpath(real_cfg))

    def test_config_path_stays_on_the_loaded_file_if_primary_appears_mid_run(self):
        legacy = os.path.join(self.home, ".config", "swarm", "config.yaml")
        primary = os.path.join(self.home, ".config", "thebees", "config.yaml")
        creator = self.script("create-primary.py", (
            "import os, pathlib\n"
            f"p = pathlib.Path({primary!r})\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "p.write_text('seats: {}\\n')\n"
            "print(10)\n"
        ))
        write(legacy, SECTION + f"seats:\n  tool: {{kind: cmd, meter: {{command: ['{sys.executable}', '{creator}']}}}}\n", time.time())
        found = self.envelope("--cloud-only", env={"THEBEES_CONFIG": ""})
        self.assertTrue(os.path.exists(primary))
        self.assertEqual(found["config_path"], os.path.realpath(legacy))


class StopTest(ContractCase):
    METERS = ("claude", "codex", "agy", "tool")

    def hang(self):
        """A meter of each kind that starts a child and hangs. Returns the files that will hold their pids."""
        for name in self.METERS:
            self.script(f"bin/{name}", f"#!/bin/sh\nsleep 60 &\necho $$ $! > '{self.tmp}/{name}.tmp'\nmv '{self.tmp}/{name}.tmp' '{self.tmp}/{name}.pids'\nwait\n")
        self.use(
            SECTION + "seats:\n  claude: {kind: claude}\n  codex: {kind: codex}\n  agy: {kind: agy, writes: true}\n"
            "  tool: {kind: cmd, meter: {command: [tool]}}\n" + ROUTES % ("claude, codex, agy, tool", "")
        )
        return [os.path.join(self.tmp, f"{name}.pids") for name in self.METERS]

    def wait_for(self, paths):
        deadline = time.monotonic() + 8
        while not all(os.path.exists(path) for path in paths):
            self.assertLess(time.monotonic(), deadline, "the meters did not all start")
            time.sleep(0.02)
        return [int(pid) for path in paths for pid in read_text(path).split()]

    def assert_no_failure_is_remembered(self):
        names = [name for _, _, files in os.walk(os.path.join(self.state, ".headroom")) for name in files]
        self.assertEqual([name for name in names if "failed" in name], [])

    def test_a_terminated_command_takes_its_meters_with_it(self):
        paths = self.hang()
        for flags in (("--cloud-only", "--refresh", "--json"), ("--cloud-only", "--json"), ("refresh",), ("--pick", "worker")):
            with self.subTest(flags=flags):
                process = subprocess.Popen(
                    [sys.executable, "-m", "thebees", "headroom", *flags], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                self.addCleanup(process.kill)
                started = paths[:-1] if flags == ("refresh",) else paths  # it never runs a command meter
                pids = self.wait_for(started)
                process.send_signal(signal.SIGTERM)
                out, err = process.communicate(timeout=10)
                self.assertEqual((process.returncode, out, err), (128 + signal.SIGTERM, b"", b""))
                for pid in pids:
                    self.assertTrue(wait_gone(pid), f"pid {pid} outlived the command")
                self.assert_no_failure_is_remembered()
                for path in started:
                    os.unlink(path)

    def test_a_handler_already_in_place_still_decides_and_keeps_what_it_set(self):
        paths = self.hang()

        def leave(signum, _frame):
            signal.signal(signum, signal.SIG_IGN)
            raise SystemExit(7)

        def terminate():
            pids.extend(self.wait_for(paths))
            os.kill(os.getpid(), signal.SIGTERM)

        pids = []
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, leave))
        interrupt = signal.getsignal(signal.SIGINT)
        sender = threading.Thread(target=terminate)
        sender.start()
        with self.assertRaises(SystemExit) as raised:
            headroom.read_clouds(self.cfg(), time.time())
        sender.join()
        self.assertEqual(raised.exception.code, 7)
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGINT), interrupt)
        for pid in pids:
            self.assertTrue(wait_gone(pid), f"pid {pid} outlived the read")

    def test_a_term_ignoring_wrapper_still_kills_its_meters_on_sigterm(self):
        paths = self.hang()
        process = subprocess.Popen(
            ["/bin/sh", "-c", f'trap "" TERM; exec "{sys.executable}" -m thebees headroom --cloud-only --refresh --json'],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(process.kill)
        pids = self.wait_for(paths)
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=10)
        self.assertEqual((process.returncode, out, err), (128 + signal.SIGTERM, b"", b""))
        for pid in pids:
            self.assertTrue(wait_gone(pid), f"pid {pid} outlived TERM-ignoring wrapper")
        self.assert_no_failure_is_remembered()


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
        self.assertFalse(found["configured"])
        self.assertEqual([(a["name"], a["state"], a["reason"], a["windows"]) for a in found["accounts"]], [
            ("claude", "unknown", "no_data", []), ("codex", "unknown", "no_data", []), ("agy", "failed", "meter_failed", []),
        ])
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

    def test_a_failed_refresh_is_flagged_on_an_account_that_keeps_its_cached_windows(self):
        self.fake_claude("claude", body="exit 3\n")
        self.fake_codex(body="exit 3\n")
        self.fake_agy("exit 3\n")
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n  codex: {kind: codex}\n  agy: {kind: agy, command: [fake-agy]}\n")
        self.limits(week=40)
        put_quota(["fake-agy"], time.time(), week_free=70)
        self.put_codex_rollout([(self.stamp(1), {"secondary": {"used_percent": 30, "window_minutes": 10080, "resets_at": time.time() + DAY}})])
        cached = self.accounts("--cloud-only")
        forced = self.accounts("--cloud-only", "--refresh")
        for name in ("claude", "codex", "agy"):
            with self.subTest(account=name):
                self.assertEqual((cached[name]["refresh_failed"], cached[name]["note"]), (False, ""))
                self.assertEqual((forced[name]["refresh_failed"], forced[name]["busy"], forced[name]["state"]), (True, False, "ok"))
                self.assertEqual([w["used"] for w in forced[name]["windows"]], [w["used"] for w in cached[name]["windows"]])
                self.assertIn("live refresh failed", forced[name]["note"])

    def test_a_failed_refresh_of_a_sibling_wrapper_is_named_in_the_accounts_note(self):
        table = self.script("quota.tsv", f"{headroom.AGY_POOL}\tWeekly Limit Remaining\t70%\t{iso(time.time() + DAY)}\n", executable=False)
        self.script("bin/agy-a", f"#!/bin/sh\ncat '{table}'\n")
        self.script("bin/agy-b", "#!/bin/sh\nexit 3\n")
        self.use(SECTION + "seats:\n  a: {kind: agy, pool: p, command: [agy-a]}\n  b: {kind: agy, pool: p, command: [agy-b]}\n")
        account = self.accounts("--cloud-only", "--refresh")["a"]
        self.assertEqual((account["state"], account["refresh_failed"]), ("ok", True))
        self.assertTrue(account["note"].startswith("b: "), account["note"])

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

    def test_a_pick_waits_for_the_new_reading_of_an_alias_that_lost_the_refresh_race(self):
        report = self.script("report.txt", self.claude_report(week=25, session=20), executable=False)
        self.fake_claude("claude", body=f'sleep 1; cat "{report}"\n')
        self.use(SECTION + "seats:\n  claude: {kind: claude, reserve_pct: 80}\n  omp: {kind: omp, meter: claude, account: claude}\n"
                 + ROUTES % ("claude, omp", ""))
        self.limits(week=10, age_s=7200)
        self.assert_nothing_to_pick()

    def test_a_pick_waits_for_the_new_reading_of_an_alias_without_reserve(self):
        report = self.script("report-floor.txt", self.claude_report(week=99, session=20), executable=False)
        self.fake_claude("claude", body=f'sleep 1; cat "{report}"\n')
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n  omp: {kind: omp, meter: claude, account: claude}\n"
                 + ROUTES % ("claude, omp", ""))
        self.limits(week=10, age_s=7200)
        self.assert_nothing_to_pick()

    def test_symlinked_codex_home_shares_account_and_reserve(self):
        nested = os.path.join(self.tmp, "nested")
        real_home = os.path.join(nested, "profile")
        target = os.path.join(nested, "test")
        link = os.path.join(self.tmp, "link")
        os.makedirs(os.path.join(real_home, "sessions", "2026", "12", "15"), exist_ok=True)
        os.makedirs(target, exist_ok=True)
        os.symlink(target, link)
        via_link = os.path.join(link, "..", "profile")
        now = time.time()
        event = {"timestamp": iso(now - 30), "payload": {"rate_limits": {
            "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": now + 2 * HOUR},
            "secondary": {"used_percent": 30, "window_minutes": 10080, "resets_at": now + 3 * DAY},
        }}}
        write(os.path.join(real_home, "sessions", "2026", "12", "15", "rollout.jsonl"), json.dumps(event) + "\n", now - 30)
        self.use(
            SECTION + "seats:\n"
            f"  real: {{kind: codex, launcher: [env, 'CODEX_HOME={real_home}', codex], reserve_pct: 80}}\n"
            f"  link: {{kind: codex, launcher: [env, 'CODEX_HOME={via_link}', codex]}}\n"
            + ROUTES % ("real, link", "")
        )
        found = self.envelope("--cloud-only")
        self.assertEqual([(a["seats"], a["reason"]) for a in found["accounts"]], [(["real", "link"], "reserve")])
        self.assertEqual({found["seats"][n]["score"] for n in ("real", "link")}, {"reserved"})
        self.assert_nothing_to_pick()

    def test_one_wrapper_at_the_reserve_holds_every_wrapper_on_the_account(self):
        self.use(
            SECTION + "seats:\n  stale: {kind: agy, pool: p, writes: true, command: [agy-a]}\n"
            "  full: {kind: agy, pool: p, command: [agy-b], reserve_pct: 80}\n" + ROUTES.replace("{min", "{writes: true, min") % ("stale, full", "")
        )
        put_quota(["agy-a"], time.time(), week_free=90)
        put_quota(["agy-b"], time.time(), week_free=75)
        found = self.envelope("--cloud-only")
        account, = found["accounts"]
        self.assertEqual((account["state"], account["reason"], account["score"]), ("throttled", "reserve", None))
        self.assertEqual(account["windows"][0]["used"], 25.0)
        self.assertEqual({scored["reason"] for scored in account["seat_scores"]}, {"reserve"})
        self.assertIsNone(found["best"])
        self.assertIn("another seat", found["seats"]["stale"]["note"])
        self.assertEqual(headroom.scores(self.cfg(), {"stale"}), {"stale": "reserved"})
        self.assert_nothing_to_pick()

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

    def test_limit_reserve_pct_validates_config(self):
        for good in ("{fable: 20}", "{fable: 0, opus: 15.5}", "{fable: null}", "null"):
            with self.subTest(value=good):
                self.use(f"seats:\n  a: {{kind: claude, limit_reserve_pct: {good}}}\n")
                self.cfg()
        for bad in ("20", "[20]", "{fable: -1}", "{fable: 100}", "{fable: true}", "{fable: .nan}", "{'bad key': 20}"):
            with self.subTest(value=bad):
                self.use(f"seats:\n  a: {{kind: claude, limit_reserve_pct: {bad}}}\n")
                with self.assertRaisesRegex(SystemExit, r"seats\.a\.limit_reserve_pct"):
                    self.cfg()

    def test_limit_reserve_pct_holds_named_limit_without_blocking_other_models_on_seat(self):
        self.use(
            SECTION
            + "seats:\n"
            + "  claude: {kind: claude, limit_reserve_pct: {fable: 20}}\n"
            + "  omp: {kind: omp, meter: claude, account: claude}\n"
            + "models:\n"
            + "  - {model: claude-fable-5-2, index: 62, seats: [claude, omp], limit: fable}\n"
            + "  - {model: claude-sonnet-5-5, index: 41, seats: [claude]}\n"
            + "roles:\n"
            + "  worker: {min: 40, max: 45}\n"
            + "  verifier: {min: 56, max: 62, writes: false}\n"
        )
        self.limits(week=40, days=2, fable=(80, 2 * DAY))
        found = self.envelope("--cloud-only")
        self.assertEqual(found["seats"]["claude"]["limits"]["fable"]["score"], "reserved")
        self.assertEqual(found["seats"]["omp"]["limits"]["fable"]["score"], "reserved")
        # Fable verifier is blocked by its limit reserve, while Sonnet worker stays pickable on the same seat.
        ver = self.thebees("headroom", "--pick", "verifier")
        self.assertNotEqual(ver.returncode, 0, ver.stdout)
        wrk = self.thebees("headroom", "--pick", "worker")
        self.assertEqual(wrk.returncode, 0, wrk.stderr)
        self.assertEqual(json.loads(wrk.stdout)["model"], "claude-sonnet-5-5")
        table = self.thebees("headroom", "--cloud-only")
        self.assertIn("(reserved)", table.stdout)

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
            ("agy:cmd-" + digest(home_a) + ":Gemini Models", ["a", "a-again"]),
            ("agy:cmd-" + digest(home_b) + ":Gemini Models", ["b"]),
            ("agy:cmd-" + digest(home_a) + ":Other", ["a-pool"]),
        ])
        merged = found["accounts"][0]
        self.assertIsNone(merged["command"])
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
        self.assertEqual(found["best"], found["accounts"][1]["id"])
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
        self.assertTrue(found["configured"])
        self.assertEqual([(account["id"], account["seats"]) for account in found["accounts"]], [
            (f"agy:pool-{digest(['pool', 'agy'])}:Gemini Models", ["agy", "agy-worker"]),
            (f"agy:pool-{digest(['pool', 'agy-claude'])}:Claude and GPT models", ["agy-claude", "agy-claude-worker"]),
        ])
        self.assertEqual({found["seats"][name]["score"] for name in ("agy", "agy-worker")}, {"reserved"})

        # Pool names with `=` or spaces still hash cleanly into the strict pool-<12hex> namespace.
        self.use(
            SECTION + "seats:\n"
            "  a: {kind: agy, pool: 'team=prod', command: [agy-x]}\n"
            "  b: {kind: agy, pool: 'team=prod', command: [agy-y]}\n"
        )
        self.assertEqual(headroom.meter_key(self.cfg(), "a"), f"agy:pool-{digest(['pool', 'team=prod'])}:Gemini Models")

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
        self.assertEqual([(a["id"], a["seats"]) for a in found["accounts"]], [("agy:default:Gemini Models", ["agy", "agy-worker"])])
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
        self.assertEqual([(a["id"], a["seats"]) for a in found["accounts"]], [(f"agy:pool-{digest(['pool', 'agy'])}:Gemini Models", ["agy", "agy-worker"])])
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
        self.assertEqual([(a["id"], a["seats"]) for a in found["accounts"]], [("agy:default:Gemini Models", ["a", "b"])])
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
        default_claude = "env -u CLAUDE_CONFIG_DIR claude"
        owned = {"CLAUDE_CONFIG_DIR": os.path.join(self.home, ".claude-mine")}
        agy_id = f"agy:cmd-{digest(['my agy', '5'])}:Gemini Models"
        for seat, env, expected in (
            ({"kind": "claude"}, {}, ("claude:claude", default_claude)),
            ({"kind": "claude"}, owned, ("claude:claude-mine", "CLAUDE_CONFIG_DIR=~/.claude-mine claude")),
            ({"kind": "claude", "account": "claude"}, owned, ("claude:claude", default_claude)),
            ({"kind": "claude", "launcher": ["env", "-u", "CLAUDE_CONFIG_DIR", "claude"]}, owned, ("claude:claude", default_claude)),
            ({"kind": "claude", "account": ".claude-rush"}, {}, ("claude:claude-rush", "CLAUDE_CONFIG_DIR=~/.claude-rush claude")),
            ({"kind": "claude", "account": "rush", "launcher": ["claude"]}, {}, ("claude:rush", "CLAUDE_CONFIG_DIR=~/.rush claude")),
            ({"kind": "claude", "launcher": launcher}, {}, ("claude:claude-work", "CLAUDE_CONFIG_DIR=/x/.claude-work claude")),
            ({"kind": "claude", "launcher": ["claude-sigint"]}, {}, ("claude:claude-sigint", "claude-sigint")),
            ({"kind": "claude", "launcher": ["claude-work", "--key", "k"]}, {}, ("claude:claude-work", "CLAUDE_CONFIG_DIR=~/.claude-work claude")),
            ({"kind": "claude", "account": "rush", "launcher": ["env", "API_KEY=k", "claude"]}, {}, ("claude:rush", "CLAUDE_CONFIG_DIR=~/.rush claude")),
            ({"kind": "omp", "meter": "claude", "account": "rush", "launcher": ["my-omp"]}, {}, ("claude:rush", "CLAUDE_CONFIG_DIR=~/.rush claude")),
            ({"kind": "codex"}, default_codex, ("codex:~/.codex", "env -u CODEX_HOME codex")),
            ({"kind": "codex", "launcher": ["env", "CODEX_HOME=~/.codex/", "codex"]}, work_codex, ("codex:~/.codex", "env -u CODEX_HOME codex")),
            ({"kind": "codex"}, work_codex, ("codex:~/.codex work", "CODEX_HOME=~/'.codex work' codex")),
            ({"kind": "codex", "launcher": ["env", "CODEX_HOME=/x/codex", "codex"]}, {}, ("codex:/x/codex", "CODEX_HOME=/x/codex codex")),
            ({"kind": "agy"}, {}, ("agy:default:Gemini Models", "agy")),
            ({"kind": "agy", "command": ["my agy", "5"]}, {}, (agy_id, None)),
            ({"kind": "agy", "command": ["my agy"]}, {}, (f"agy:cmd-{digest(['my agy'])}:Gemini Models", "'my agy'")),
            ({"kind": "cmd", "meter": {"command": ["m"]}}, {}, ("command:s", None)),
            ({"kind": "omp"}, {}, (None, None)),
            ({"kind": "claude", "local": True}, {}, (None, None)),
        ):
            with self.subTest(seat=seat, env=env):
                self.assertEqual(described(seat, **env), expected)

    def test_a_borrowed_claude_account_opens_the_way_its_own_seat_does(self):
        cfg = {"seats": {
            "omp": {"kind": "omp", "meter": "claude", "account": "claude-sigint"},
            "claude": {"kind": "claude", "launcher": ["/opt/bin/claude-sigint"]},
        }}
        self.assertEqual(headroom.interactive_command(cfg, "omp"), "/opt/bin/claude-sigint")
        env_wrapped = {"seats": {
            "omp": {"kind": "omp", "meter": "claude", "account": "work"},
            "claude": {"kind": "claude", "account": "work", "launcher": ["env", "/opt/bin/claude-work"]},
        }}
        self.assertEqual(headroom.interactive_command(env_wrapped, "omp"), "/opt/bin/claude-work")
        secret_wrapped = {"seats": {
            "omp": {"kind": "omp", "meter": "claude", "account": "work"},
            "claude": {"kind": "claude", "account": "work", "launcher": ["env", "API_KEY=k", "/opt/bin/claude-work"]},
        }}
        self.assertIsNone(headroom.interactive_command(secret_wrapped, "omp"))

    def test_reading_at_is_never_clipped_when_file_mtime_is_after_now(self):
        self.use(SECTION + "seats:\n  claude: {kind: claude}\n")
        frozen_now = time.time()
        put_limits(self.state, "claude", frozen_now + 0.2, week=40, age_s=0)
        cfg = self.cfg()
        with usage_live.try_refresh_lock(usage_live.claude_live_paths(headroom.cache_dir(), "claude")[2]):
            first = headroom.envelope(cfg, headroom.readings(cfg, now=frozen_now, cloud_only=True, refresh=True), frozen_now)["accounts"][0]
        second = headroom.envelope(cfg, headroom.readings(cfg, now=frozen_now + 3.0, cloud_only=True), frozen_now + 3.0)["accounts"][0]
        self.assertTrue(first["busy"])
        self.assertEqual(first["age_s"], 0.0)
        self.assertIsNotNone(first["reading_at"])
        self.assertAlmostEqual(first["reading_at"], second["reading_at"], delta=0.001)
        self.assertAlmostEqual(first["seat_scores"][0]["reading_at"], second["seat_scores"][0]["reading_at"], delta=0.001)

    def test_credentials_in_a_launcher_never_reach_the_report(self):
        secret = "sk-hunter2"
        self.use(
            SECTION + "seats:\n"
            f"  claude: {{kind: claude, launcher: [env, ANTHROPIC_API_KEY={secret}, claude, --token, {secret}]}}\n"
            f"  claude-typo: {{kind: claude, account: typo, launcher: ['ANTHROPIC_API_KEY={secret}', claude]}}\n"
            f"  claude-oneword: {{kind: claude, launcher: ['/opt/bin/claude-work --token={secret}']}}\n"
            f"  claude-tabword: {{kind: claude, launcher: [\"/opt/bin/claude-work\\t--token {secret}\"]}}\n"
            f"  codex: {{kind: codex, launcher: [env, OPENAI_API_KEY={secret}, codex, -c, 'key={secret}']}}\n"
            f"  codex-typo: {{kind: codex, launcher: ['OPENAI_API_KEY={secret}', codex]}}\n"
            f"  agy: {{kind: agy, command: [env, GEMINI_API_KEY={secret}, agy]}}\n"
            f"  pooled: {{kind: agy, pool: p, command: [agy-a, {secret}]}}\n"
            f"  pooled-too: {{kind: agy, pool: p, command: [agy-b, {secret}]}}\n"
            f"  inline: {{kind: agy, command: ['KEY={secret}']}}\n"
            f"  tool: {{kind: cmd, meter: {{command: [no-such-meter, {secret}]}}}}\n"
            f"  tool-typo: {{kind: cmd, meter: {{command: ['KEY={secret}', tool]}}}}\n"
        )
        for flags in (("--cloud-only", "--json"), ("--cloud-only", "--refresh", "--json"), ("--cloud-only",), ("refresh",), ("refresh", "--json")):
            with self.subTest(flags=flags):
                res = self.thebees("headroom", *flags)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertNotIn(secret, res.stdout + res.stderr)
        commands = {name: account["command"] for name, account in self.accounts("--cloud-only").items()}
        self.assertEqual(commands, {
            "claude": "env -u CLAUDE_CONFIG_DIR claude",
            "claude-typo": None,
            "codex": f"CODEX_HOME={os.path.realpath(self.codex)} codex",
            "agy": None, "pooled": None, "inline": None, "tool": None, "tool-typo": None,
        })

    def test_codex_launcher_unset_ignores_inherited_codex_home(self):
        alt = os.path.join(self.home, "alt-codex")
        os.makedirs(alt, exist_ok=True)
        probe = self.script("probe-codex-home.py", "import os; print(os.environ.get('CODEX_HOME', '<unset>'))\n")
        for launcher, expected_key, expected_cmd, expected_env in (
            (["env", "-u", "CODEX_HOME", "codex"], "codex:~/.codex", "env -u CODEX_HOME codex", "<unset>"),
            (["env", "-uCODEX_HOME", "codex"], "codex:~/.codex", "env -u CODEX_HOME codex", "<unset>"),
            (["env", "-iuCODEX_HOME", "codex"], "codex:~/.codex", "env -u CODEX_HOME codex", "<unset>"),
            (["env", "-i", "codex"], "codex:~/.codex", "env -u CODEX_HOME codex", "<unset>"),
            (["env", "-u", "CODEX_HOME", f"CODEX_HOME={alt}", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", "-uCODEX_HOME", f"CODEX_HOME={alt}", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", "-i", f"CODEX_HOME={alt}", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", "-S", f"CODEX_HOME={alt}", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", f"-SCODEX_HOME={alt}", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", "-S", "-u CODEX_HOME", "codex"], "codex:~/.codex", "env -u CODEX_HOME codex", "<unset>"),
            (["env", "-S", "CODEX_HOME=${HOME}/alt-codex", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", "-S", "${OPTIONAL_ENV_FLAG} CODEX_HOME=${HOME}/alt-codex", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", "-S", "${EMPTY_ENV_FLAG} CODEX_HOME=${HOME}/alt-codex", "codex"], "codex:~/alt-codex", "CODEX_HOME=~/alt-codex codex", alt),
            (["env", "-S", 'CODEX_HOME="${HOME}/work\\_team"', "codex"], "codex:~/work team", "CODEX_HOME=~/'work team' codex", os.path.join(self.home, "work team")),
        ):
            with self.subTest(launcher=launcher):
                cfg = {"seats": {"c": {"kind": "codex", "launcher": launcher}}, "headroom": None}
                child_env = {**os.environ, "HOME": self.home, "CODEX_HOME": "/tmp/inherited-codex", "EMPTY_ENV_FLAG": ""}
                child_env.pop("OPTIONAL_ENV_FLAG", None)
                with mock.patch.dict(os.environ, {"HOME": self.home, "CODEX_HOME": "/tmp/inherited-codex", "EMPTY_ENV_FLAG": ""}):
                    os.environ.pop("OPTIONAL_ENV_FLAG", None)
                    self.assertEqual(headroom.meter_key(cfg, "c"), expected_key)
                    self.assertEqual(headroom.interactive_command(cfg, "c"), expected_cmd)
                # Verify against the real OS `env` binary so our parser matches actual runtime behavior.
                # GNU coreutils `env -S` keeps empty `${VAR}` expansions as an empty argv token (unlike BSD `env -S`),
                # so only run the host `env -S` subprocess check for empty-expansion cases on macOS.
                is_bsd_empty_expansion = any(
                    tok in arg for arg in launcher for tok in ("OPTIONAL_ENV_FLAG", "EMPTY_ENV_FLAG")
                )
                if sys.platform == "darwin" or not is_bsd_empty_expansion:
                    actual = subprocess.run(
                        [*launcher[:-1], sys.executable, probe],
                        env=child_env, capture_output=True, text=True, check=True,
                    ).stdout.strip()
                    self.assertEqual(actual, expected_env)

        # env -S with ${HOME} and empty/unset optional expansions shares account identity and reserve with an explicit path.
        now = time.time()
        os.makedirs(os.path.join(alt, "sessions", "2026", "12", "15"), exist_ok=True)
        event = {"timestamp": iso(now - 30), "payload": {"rate_limits": {
            "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": now + 2 * HOUR},
            "secondary": {"used_percent": 35, "window_minutes": 10080, "resets_at": now + 3 * DAY},
        }}}
        write(os.path.join(alt, "sessions", "2026", "12", "15", "rollout.jsonl"), json.dumps(event) + "\n", now - 30)
        for opt_env in ({}, {"OPTIONAL_ENV_FLAG": ""}):
            with self.subTest(opt_env=opt_env):
                self.use(
                    SECTION + "seats:\n"
                    "  a: {kind: codex, launcher: [env, -S, '${OPTIONAL_ENV_FLAG} CODEX_HOME=${HOME}/alt-codex', codex]}\n"
                    f"  b: {{kind: codex, launcher: [env, 'CODEX_HOME={alt}', codex], reserve_pct: 80}}\n"
                    + ROUTES % ("a, b", "")
                )
                found = self.envelope("--cloud-only", env=opt_env)
                self.assertEqual([(a["seats"], a["reason"]) for a in found["accounts"]], [(["a", "b"], "reserve")])
                self.assertIsNone(found["best"])
                self.assertEqual(self.thebees("headroom", "--pick", "worker", env=opt_env).returncode, 1)

    def test_pooled_account_draws_winning_seat_and_handles_mixed_blocked_and_overdue(self):
        now = time.time()
        self.use(
            SECTION + "seats:\n"
            "  a: {kind: agy, pool: p, command: [agy-a]}\n"
            "  b: {kind: agy, pool: p, command: [agy-b]}\n"
        )
        put_quota(["agy-a"], now, week_free=40, age_s=201)
        put_quota(["agy-b"], now, week_free=90, age_s=10)
        acct = self.accounts("--cloud-only")["a"]
        self.assertEqual(acct["windows"][0]["used"], 10.0)
        self.assertAlmostEqual(acct["age_s"], 10.0, delta=5.0)
        self.assertEqual(acct["score"], acct["seat_scores"][1]["score"])

        # A throttled + B ok-but-blocked -> account must be blocked and NOT best.
        put_quota(["agy-a"], now, week_free=2, age_s=10)
        block("b")
        found = self.envelope("--cloud-only")
        self.assertTrue(found["accounts"][0]["blocked"])
        self.assertIsNone(found["best"])

        # Overdue mark on unblocked seat does not print "blocked:" in note.
        block("b", overdue=True)
        put_quota(["agy-a"], now, week_free=90, age_s=10)
        found = self.envelope("--cloud-only")
        self.assertFalse(found["accounts"][0]["blocked"])
        self.assertNotIn("blocked:", found["accounts"][0]["note"])

    def test_pooled_busy_sibling_keeps_oldest_affected_age(self):
        now = time.time()
        reset = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 4 * DAY))
        table = self.script("quota-pooled.tsv", f"{headroom.AGY_POOL}\tWeekly Limit Remaining\t90%\t{iso(now + 4 * DAY)}\n", executable=False)
        agy_a = self.fake_agy(f"cat '{table}'\n")
        agy_b = self.script("bin/fake-agy-b", f"#!/bin/sh\ncat '{table}'\n")
        self.use(
            SECTION + "seats:\n"
            f"  a: {{kind: agy, pool: p, command: ['{agy_a}']}}\n"
            f"  b: {{kind: agy, pool: p, command: ['{agy_b}']}}\n"
        )
        put_quota([agy_a], now, week_free=90, age_s=60)
        put_quota([agy_b], now, week_free=85, age_s=60)
        b_cache, _ = headroom.agy_cache_paths([agy_b])
        b_lock = f"{b_cache}.lock"
        os.makedirs(os.path.dirname(b_lock), exist_ok=True)
        with open(b_lock, "w") as lock_file:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                forced = self.accounts("--cloud-only", "--refresh")["a"]
                self.assertTrue(forced["busy"])
                self.assertFalse(forced["refresh_failed"])
                self.assertGreaterEqual(forced["age_s"], 50.0)
                # Subsequent plain read while B's lock is still held must stay busy on B's old age,
                # never switching to A's fresh timestamp.
                plain = self.accounts("--cloud-only")["a"]
                self.assertTrue(plain["busy"])
                self.assertFalse(plain["refresh_failed"])
                self.assertGreaterEqual(plain["age_s"], 50.0)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        # If B unlocks without writing (e.g. cancelled), seat_scores still exposes B's old age
        # so the app can prove B has not advanced.
        unlocked = self.accounts("--cloud-only")["a"]
        by_seat = {s["seat"]: s for s in unlocked["seat_scores"]}
        self.assertGreaterEqual(by_seat["b"]["age_s"], 50.0)
        self.assertLess(by_seat["a"]["age_s"], 10.0)
        # Once B finishes refreshing, a plain read clears busy and reports fresh age for both seats.
        put_quota([agy_b], time.time(), week_free=85, age_s=0)
        cleared = self.accounts("--cloud-only")["a"]
        self.assertFalse(cleared["busy"])
        self.assertFalse(cleared["refresh_failed"])
        self.assertLess(cleared["age_s"], 10.0)
        self.assertLess({s["seat"]: s for s in cleared["seat_scores"]}["b"]["age_s"], 10.0)

    def test_pooled_codex_failed_launcher_stays_failed_within_cadence(self):
        now = time.time()
        self.fake_codex(live=self.codex_live())
        bad_codex = self.script("bin/bad-codex", "#!/bin/sh\nexit 3\n")
        self.put_codex_rollout([(self.stamp(1), {"secondary": {"used_percent": 90, "window_minutes": 10080, "resets_at": now + DAY}})])
        self.use(
            SECTION + "seats:\n"
            "  a: {kind: codex}\n"
            f"  b: {{kind: codex, launcher: ['{bad_codex}']}}\n"
        )
        forced = self.accounts("--cloud-only", "--refresh")["a"]
        self.assertTrue(forced["refresh_failed"])
        self.assertGreaterEqual(forced["age_s"], 50.0)
        # Next plain read within the 10-minute cadence must still surface B's recent failure and old age.
        plain = self.accounts("--cloud-only")["a"]
        self.assertTrue(plain["refresh_failed"])
        self.assertGreaterEqual(plain["age_s"], 50.0)
        by_seat = {s["seat"]: s for s in plain["seat_scores"]}
        self.assertTrue(by_seat["b"]["refresh_failed"])
        self.assertGreaterEqual(by_seat["b"]["age_s"], 50.0)

    def test_agy_accounts_whose_names_hold_colons_never_share_an_id_or_a_reserve(self):
        pooled = "kind: agy, pool: '%s', meter: {agy: '%s'}, command: [%s]"
        self.use(
            SECTION + "seats:\n"
            "  one: {kind: agy, command: ['quota:a'], meter: {agy: b}, reserve_pct: 80}\n"
            "  two: {kind: agy, command: [quota], meter: {agy: 'a:b'}}\n"
            "  named: {kind: agy, command: ['pool:work'], meter: {agy: b}}\n"
            f"  p1: {{{pooled % ('x:y', 'z', 'w1')}, reserve_pct: 80}}\n  p2: {{{pooled % ('x:y', 'z', 'w2')}}}\n"
            f"  q1: {{{pooled % ('x', 'y:z', 'w3')}}}\n  q2: {{{pooled % ('x', 'y:z', 'w4')}}}\n"
        )
        cfg = self.cfg()
        groups = {}
        for name in ("one", "two", "named", "p1", "p2", "q1", "q2"):
            groups.setdefault(headroom.meter_key(cfg, name), []).append(name)
        self.assertEqual(list(groups.values()), [["one"], ["two"], ["named"], ["p1", "p2"], ["q1", "q2"]])
        self.assertEqual([headroom.reserve_of(cfg, name) for name in ("one", "two", "p2", "q1")], [80.0, 0.0, 80.0, 0.0])

    def test_a_ready_account_shows_the_note_of_the_seat_that_can_be_picked(self):
        self.use(SECTION + "seats:\n  a: {kind: agy, command: [agy]}\n  b: {kind: agy, command: [agy]}\n")
        put_quota(["agy"], time.time(), week_free=90)
        block("a")
        found = self.envelope("--cloud-only")
        account, = found["accounts"]
        self.assertEqual((found["best"], account["blocked"], account["note"]), (account["id"], False, ""))
        self.assertIn("blocked", found["seats"]["a"]["note"])

    def test_two_spellings_of_one_codex_home_share_the_live_reading(self):
        _, calls = self.fake_codex(live=self.codex_live())
        self.use(
            SECTION + "seats:\n  codex: {kind: codex}\n"
            f"  omp: {{kind: omp, meter: codex, launcher: [env, 'CODEX_HOME={self.codex}/', omp]}}\n"
        )
        found = self.envelope("--cloud-only", "--refresh")
        self.assertEqual(len(self.calls(calls)), 1)
        self.assertEqual([found["seats"][name]["windows"][1]["used"] for name in ("codex", "omp")], [35.0, 35.0])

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
