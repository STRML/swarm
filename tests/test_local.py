"""Local seats: config validation, the time window, candidate choice and the health probe."""
import os
import tempfile
import time
import types
import unittest
from datetime import datetime
from unittest import mock

from swarm import config as swarm_config
from swarm import cli, local, worker

try:
    from tests.probe_server import ProbeServer, closed_port_url
except ModuleNotFoundError:
    from probe_server import ProbeServer, closed_port_url

TUESDAY = datetime(2026, 12, 1)
SATURDAY = datetime(2026, 12, 5)


def at(day, hour, minute=0):
    return day.replace(hour=hour, minute=minute)


def load(text):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "config.yaml")
        with open(path, "w") as f:
            f.write(text)
        return swarm_config.load(path)


BASE = """
seats:
  cloud: {kind: cmd}
  gpu: {kind: omp, launcher: [omp, --profile, local], local: true, pool: gpu-box, capacity: 4, probe: "http://gpu-box.local:8080/health"}
models:
  - {model: cloud-1, index: 55, seats: [cloud]}
  - {model: gpu-box/deepseek-v4, index: 48, seats: [gpu]}
roles:
  worker: {min: 54, max: 58}
  simple: {min: 40, max: 53}
"""


class LocalConfigTest(unittest.TestCase):
    def test_a_valid_config_loads_with_its_defaults(self):
        cfg = load(BASE + "local: {roles: [simple], hours: ['18:00-09:00'], days: [sat, sun], below: 20}\n")
        self.assertEqual(cfg["local"]["roles"], ["simple"])
        self.assertEqual(cfg["local"]["hours"], [(18 * 60, 9 * 60)])
        self.assertEqual(cfg["local"]["days"], frozenset({5, 6}))
        self.assertEqual(cfg["local"]["below"], 20.0)
        self.assertTrue(swarm_config.is_local(cfg["seats"]["gpu"]))
        self.assertFalse(swarm_config.is_local(cfg["seats"]["cloud"]))

    def test_without_a_local_section_no_role_uses_local_seats_by_default(self):
        cfg = load(BASE)
        self.assertEqual(cfg["local"], {"roles": [], "hours": [], "days": frozenset(), "below": None})

    def refuses(self, text, key):
        with self.assertRaises(SystemExit) as caught:
            load(text)
        self.assertIn(key, str(caught.exception))

    def test_malformed_values_name_their_key(self):
        for section, key in (
            ("local: {hours: ['6pm-9am']}", "local.hours"),
            ("local: {hours: '18:00-09:00'}", "local.hours"),
            ("local: {hours: ['18:00-18:00']}", "local.hours"),
            ("local: {hours: ['25:00-26:00']}", "local.hours"),
            ("local: {days: [someday]}", "local.days"),
            ("local: {days: sat}", "local.days"),
            ("local: {below: soon}", "local.below"),
            ("local: {roles: simple}", "local.roles"),
            ("local: [simple]", "local"),
        ):
            with self.subTest(section=section):
                self.refuses(BASE + section + "\n", key)

    def test_malformed_seat_values_name_their_key(self):
        for old, new, key in (
            ("capacity: 4", "capacity: 0", "seats.gpu.capacity"),
            ("capacity: 4", "capacity: many", "seats.gpu.capacity"),
            ("capacity: 4", "capacity: 2.5", "seats.gpu.capacity"),
            ("capacity: 4", "capacity: true", "seats.gpu.capacity"),
            ('probe: "http://gpu-box.local:8080/health"', "probe: 8080", "seats.gpu.probe"),
            ('probe: "http://gpu-box.local:8080/health"', "probe: file:///etc/passwd", "seats.gpu.probe"),
            ("launcher: [omp, --profile, local]", "launcher: omp", "seats.gpu.launcher"),
            ("launcher: [omp, --profile, local]", "launcher: []", "seats.gpu.launcher"),
            ("local: true", "local: yes please", "seats.gpu.local"),
            ("kind: omp", "kind: agy", "seats.gpu"),
        ):
            with self.subTest(new=new):
                self.refuses(BASE.replace(old, new), key)

    def test_a_local_claude_or_codex_seat_needs_a_launcher_that_is_not_the_bare_binary(self):
        for kind in ("claude", "codex"):
            for launcher in ("", ", launcher: [%s]" % kind):
                with self.subTest(kind=kind, launcher=launcher):
                    text = f"seats:\n  edge: {{kind: {kind}, local: true{launcher}}}\n"
                    with self.assertRaises(SystemExit) as caught:
                        load(text)
                    self.assertIn("seats.edge", str(caught.exception))
                    self.assertIn("launcher", str(caught.exception))
        ok = "seats:\n  edge: {kind: claude, local: true, launcher: [env, ANTHROPIC_BASE_URL=http://gpu-box.local:8080, claude]}\n"
        self.assertTrue(swarm_config.is_local(load(ok)["seats"]["edge"]))

    def test_a_launcher_that_still_reaches_the_cloud_binary_is_refused(self):
        refused = (
            ("claude", "[env, claude]"), ("claude", "[/usr/bin/env, claude]"), ("claude", "[/usr/local/bin/claude]"),
            ("claude", "[env, SOME=1, claude]"), ("claude", "[claude, --settings, local.json]"),
            ("claude", "[env, -S, claude]"), ("claude", "[env, -S, 'claude --verbose']"), ("claude", "[env, '--split-string=claude -p']"),
            ("claude", "[nohup, claude]"), ("claude", "[nice, -n, 5, claude]"), ("claude", "[exec, claude]"),
            ("claude", "[command, claude]"), ("claude", "[time, claude]"), ("claude", "[stdbuf, -oL, claude]"),
            ("claude", "[caffeinate, -i, claude]"), ("claude", "[sh, -c, 'claude -p']"), ("claude", "[my-wrapper, --engine, claude]"),
            ("codex", "[env, codex]"), ("codex", "[/opt/bin/codex]"), ("codex", "[/usr/bin/env, codex]"), ("codex", "[env, -S, codex]"),
            ("codex", "[nohup, codex]"), ("codex", "[stdbuf, -oL, codex]"), ("codex", "[sh, -c, codex]"), ("codex", "[time, nice, codex]"),
            ("omp", "[env, omp]"), ("omp", "[nohup, omp]"), ("omp", "[/usr/bin/env, -S, omp]"),
        )
        base = "http://gpu-box.local:8080"
        allowed = (
            ("claude", f"[env, ANTHROPIC_BASE_URL={base}, claude]"),
            ("claude", f"[env, -u, X, ANTHROPIC_BASE_URL={base}, /opt/bin/claude]"),
            ("claude", f"[nohup, env, ANTHROPIC_BASE_URL={base}, claude]"),
            ("claude", f"[sh, -c, 'ANTHROPIC_BASE_URL={base} claude -p']"),
            ("claude", f"[env, -S, 'ANTHROPIC_BASE_URL={base} claude']"),
            ("claude", "[local-claude.sh]"), ("claude", "[/opt/bin/claude-local]"),
            ("codex", f"[env, OPENAI_BASE_URL={base}/v1, codex]"), ("codex", "[codex, -c, model_provider=local]"),
            ("codex", "[/opt/bin/codex, --profile, local]"), ("codex", "[nice, codex, --profile, local]"),
            ("codex", "[sh, -c, 'codex -c model_provider=local']"), ("codex", "[env, -S, 'codex --profile local']"),
            ("omp", "[omp, --profile, local]"), ("omp", "[/opt/bin/omp, --profile, local]"), ("omp", "[time, omp, --profile, local]"),
        )
        for kind, launcher in refused:
            with self.subTest(refused=launcher), self.assertRaises(SystemExit) as caught:
                load(f"seats:\n  edge: {{kind: {kind}, local: true, launcher: {launcher}}}\n")
            self.assertIn("seats.edge", str(caught.exception))
        for kind, launcher in allowed:
            with self.subTest(allowed=launcher):
                self.assertIn("edge", load(f"seats:\n  edge: {{kind: {kind}, local: true, launcher: {launcher}}}\n")["seats"])

    def test_an_emptied_or_later_unset_endpoint_variable_does_not_point_anywhere(self):
        base = "http://gpu-box.local:8080"
        refused = (
            ("claude", "[env, 'ANTHROPIC_BASE_URL=', claude]"),
            ("claude", f"[env, ANTHROPIC_BASE_URL={base}, -u, ANTHROPIC_BASE_URL, claude]"),
            ("claude", f"[env, ANTHROPIC_BASE_URL={base}, --unset, ANTHROPIC_BASE_URL, claude]"),
            ("claude", f"[env, ANTHROPIC_BASE_URL={base}, --unset=ANTHROPIC_BASE_URL, claude]"),
            ("claude", f"[env, ANTHROPIC_BASE_URL={base}, ANTHROPIC_BASE_URL=, claude]"),
            ("codex", f"[env, OPENAI_BASE_URL={base}/v1, -u, OPENAI_BASE_URL, codex]"),
            ("codex", "[env, 'OPENAI_BASE_URL=', codex]"),
        )
        allowed = (
            ("claude", f"[env, -u, ANTHROPIC_BASE_URL, ANTHROPIC_BASE_URL={base}, claude]"),
            ("claude", f"[env, ANTHROPIC_BASE_URL=, ANTHROPIC_BASE_URL={base}, claude]"),
            ("claude", f"[env, -u, SOMETHING_ELSE, ANTHROPIC_BASE_URL={base}, claude]"),
        )
        for kind, launcher in refused:
            with self.subTest(refused=launcher), self.assertRaises(SystemExit):
                load(f"seats:\n  edge: {{kind: {kind}, local: true, launcher: {launcher}}}\n")
        for kind, launcher in allowed:
            with self.subTest(allowed=launcher):
                self.assertIn("edge", load(f"seats:\n  edge: {{kind: {kind}, local: true, launcher: {launcher}}}\n")["seats"])

    def test_a_local_omp_seat_needs_a_launcher_or_models_with_a_provider_prefix(self):
        seat = "seats:\n  edge: {kind: omp, local: true}\nmodels:\n  - {model: %s, index: 48, seats: [edge]}\n"
        for model in ("deepseek-v4", "gpt-5"):
            with self.subTest(model=model), self.assertRaises(SystemExit) as caught:
                load(seat % model)
            self.assertIn("seats.edge", str(caught.exception))
        with self.assertRaises(SystemExit):
            load("seats:\n  edge: {kind: omp, local: true}\n")
        with self.assertRaises(SystemExit):
            load("seats:\n  edge: {kind: omp, local: true, launcher: [omp]}\nmodels:\n  - {model: m, index: 1, seats: [edge]}\n")
        self.assertIn("edge", load(seat % "gpu-box/deepseek-v4")["seats"])
        self.assertIn("edge", load(seat.replace("local: true", "local: true, launcher: [omp, --profile, local]") % "deepseek-v4")["seats"])

    def test_seats_sharing_a_pool_agree_on_its_capacity(self):
        text = BASE.replace(
            "models:",
            "  gpu2: {kind: cmd, local: true, pool: gpu-box, capacity: 8}\nmodels:",
        )
        self.refuses(text, "pool gpu-box")

    def test_capacity_defaults_to_one_and_pool_to_the_seat_name(self):
        cfg = load("seats:\n  solo: {kind: cmd, local: true}\n")
        self.assertEqual(local.capacity(cfg, "solo"), 1)
        self.assertEqual(swarm_config.pool(cfg, "solo"), "solo")


class WindowTest(unittest.TestCase):
    def window(self, **fields):
        return load(BASE + f"local: {fields!r}\n".replace("'", '"'))["local"]

    def test_hours_that_cross_midnight(self):
        cfg = self.window(hours=["18:00-09:00"])
        for hour, minute, expected in ((17, 59, False), (18, 0, True), (23, 59, True), (0, 0, True), (8, 59, True), (9, 0, False), (12, 0, False)):
            with self.subTest(at=f"{hour}:{minute:02}"):
                self.assertEqual(local.in_window(cfg, at(TUESDAY, hour, minute)), expected)

    def test_hours_inside_one_day(self):
        cfg = self.window(hours=["09:00-17:00"])
        for hour, minute, expected in ((8, 59, False), (9, 0, True), (16, 59, True), (17, 0, False)):
            with self.subTest(at=f"{hour}:{minute:02}"):
                self.assertEqual(local.in_window(cfg, at(TUESDAY, hour, minute)), expected)

    def test_several_ranges(self):
        cfg = self.window(hours=["06:00-07:00", "12:00-13:00"])
        self.assertEqual([local.in_window(cfg, at(TUESDAY, h)) for h in (5, 6, 7, 12, 13)], [False, True, False, True, False])

    def test_listed_days_count_all_day_in_addition_to_hours(self):
        cfg = self.window(hours=["18:00-09:00"], days=["sat", "sun"])
        self.assertTrue(local.in_window(cfg, at(SATURDAY, 12)))
        self.assertFalse(local.in_window(cfg, at(TUESDAY, 12)))
        self.assertTrue(local.in_window(cfg, at(TUESDAY, 19)))

    def test_days_alone(self):
        cfg = self.window(days=["sat"])
        self.assertTrue(local.in_window(cfg, at(SATURDAY, 0)))
        self.assertFalse(local.in_window(cfg, at(TUESDAY, 3)))

    def test_no_window_means_any_time(self):
        self.assertTrue(local.in_window(self.window(roles=["simple"]), at(TUESDAY, 12)))


class OfferTest(unittest.TestCase):
    """What the default mode lets a role use: (allowed, below)."""

    def offer(self, section, role, when):
        return local.default_offer(load(BASE + section + "\n"), role, when)

    def test_a_role_not_listed_never_uses_local_seats(self):
        self.assertEqual(self.offer("local: {roles: [simple]}", "worker", at(TUESDAY, 12)), (False, None))

    def test_no_local_section_offers_nothing(self):
        self.assertEqual(self.offer("", "simple", at(TUESDAY, 12)), (False, None))

    def test_a_listed_role_without_a_window_always_may(self):
        self.assertEqual(self.offer("local: {roles: [simple]}", "simple", at(TUESDAY, 12)), (True, None))

    def test_inside_the_window_it_may(self):
        section = "local: {roles: [simple], hours: ['18:00-09:00'], below: 20}"
        self.assertEqual(self.offer(section, "simple", at(TUESDAY, 20)), (True, None))

    def test_outside_the_window_it_may_only_below_the_threshold(self):
        section = "local: {roles: [simple], hours: ['18:00-09:00'], below: 20}"
        self.assertEqual(self.offer(section, "simple", at(TUESDAY, 12)), (True, 20.0))

    def test_below_with_no_hours_or_days_means_always_outside_the_window(self):
        self.assertEqual(self.offer("local: {roles: [simple], below: 20}", "simple", at(TUESDAY, 12)), (True, 20.0))
        self.assertEqual(self.offer("local: {roles: [simple], below: 20}", "simple", at(SATURDAY, 3)), (True, 20.0))

    def test_outside_the_window_without_below_it_may_not(self):
        section = "local: {roles: [simple], hours: ['18:00-09:00']}"
        self.assertEqual(self.offer(section, "simple", at(TUESDAY, 12)), (False, None))


class CandidatesTest(unittest.TestCase):
    def setUp(self):
        text = BASE.replace(
            "models:",
            "  big: {kind: cmd, local: true, capacity: 2}\n  reader: {kind: agy, command: [agy]}\nmodels:",
        ).replace("  - {model: cloud-1", "  - {model: big-local, index: 52, seats: [big]}\n  - {model: cloud-1")
        text += "unknown_score: 0\nspread_penalty: 10\n"
        self.cfg = load(text)

    def test_the_band_minimum_is_waived_for_local_seats_and_the_maximum_kept(self):
        band = {"min": 54, "max": 58}
        found = swarm_config.local_candidates(self.cfg, band, {"gpu": 80.0, "big": 50.0})
        self.assertEqual(sorted(name for _, _, name, _ in found), ["big", "gpu"])
        self.assertEqual(swarm_config.local_candidates(self.cfg, {"min": 54, "max": 50}, {"gpu": 80.0, "big": 50.0})[0][2], "gpu")

    def test_a_seat_without_a_score_is_not_a_candidate(self):
        self.assertEqual(swarm_config.local_candidates(self.cfg, {"min": 0, "max": 99}, {"gpu": None}), [])
        self.assertEqual(swarm_config.local_candidates(self.cfg, {"min": 0, "max": 99}, {}), [])

    def test_a_named_model_narrows_the_candidates(self):
        found = swarm_config.local_candidates(self.cfg, {"min": 0, "max": 99}, {"gpu": 80.0, "big": 50.0}, model="big-local")
        self.assertEqual([name for _, _, name, _ in found], ["big"])

    def test_cloud_candidates_never_include_local_seats(self):
        found = swarm_config.candidates(self.cfg, {"min": 0, "max": 99}, {"cloud": 5})
        self.assertEqual({name for _, _, name, _ in found}, {"cloud"})

    def test_choose_lets_local_seats_compete_without_the_spread_penalty(self):
        scores = {"cloud": 30}
        load = {"gpu-box": 3, "cloud": 0}
        seat = swarm_config.choose(self.cfg, "worker", scores, load, local_scores={"gpu": 40.0})
        self.assertEqual(seat["harness"], "gpu")
        self.assertEqual(seat["model"], "gpu-box/deepseek-v4")

    def test_a_cloud_seat_with_more_headroom_still_wins_in_the_default_mode(self):
        seat = swarm_config.choose(self.cfg, "worker", {"cloud": 90}, None, local_scores={"gpu": 40.0})
        self.assertEqual(seat["harness"], "cloud")

    def test_below_admits_local_seats_only_when_no_cloud_seat_scores_above_it(self):
        spare = {"gpu": 40.0}
        self.assertEqual(swarm_config.choose(self.cfg, "worker", {"cloud": 50}, None, local_scores=spare, local_below=20)["harness"], "cloud")
        self.assertEqual(swarm_config.choose(self.cfg, "worker", {"cloud": 20}, None, local_scores=spare, local_below=20)["harness"], "gpu")
        self.assertEqual(swarm_config.choose(self.cfg, "worker", {"cloud": "throttled"}, None, local_scores=spare, local_below=20)["harness"], "gpu")

    def test_a_cloud_seat_with_no_reading_counts_as_not_above_the_threshold(self):
        seat = swarm_config.choose(self.cfg, "worker", {"cloud": None}, None, local_scores={"gpu": 40.0}, local_below=20)
        self.assertEqual(seat["harness"], "gpu")

    def test_choose_local_takes_the_best_local_seat_or_nothing(self):
        best = swarm_config.choose_local(self.cfg, "worker", {"gpu": 25.0, "big": 50.0})
        self.assertEqual((best["harness"], best["model"]), ("big", "big-local"))
        self.assertIsNone(swarm_config.choose_local(self.cfg, "worker", {}))

    def test_read_only_local_seats_do_not_take_writing_roles(self):
        cfg = load(
            "seats:\n  ro: {kind: cmd, local: true, writes: false}\nmodels:\n  - {model: m, index: 50, seats: [ro]}\n"
            "roles:\n  worker: {min: 40, max: 60}\n  verifier: {min: 40, max: 60, writes: false}\n"
        )
        self.assertIsNone(swarm_config.choose_local(cfg, "worker", {"ro": 100.0}))
        self.assertEqual(swarm_config.choose_local(cfg, "verifier", {"ro": 100.0})["harness"], "ro")


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.server = ProbeServer()
        self.addCleanup(self.server.stop)

    def test_a_2xx_answer_is_up(self):
        self.assertEqual(local.probe(self.server.url), (True, ""))

    def test_a_server_error_is_down_and_says_why(self):
        self.server.status = 500
        self.assertEqual(local.probe(self.server.url), (False, "HTTP 500"))

    def test_a_refused_connection_is_down(self):
        up, reason = local.probe(closed_port_url())
        self.assertFalse(up)
        self.assertIn("refused", reason)

    def test_a_slow_server_times_out_after_two_seconds(self):
        self.server.delay = 4
        started = time.monotonic()
        up, reason = local.probe(self.server.url)
        self.assertFalse(up)
        self.assertIn("timed out", reason)
        self.assertLess(time.monotonic() - started, 3.5)

    def test_a_probe_ignores_proxy_settings(self):
        proxied = dict(os.environ, http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9")
        with mock.patch.dict(os.environ, proxied):
            self.assertEqual(local.probe(self.server.url), (True, ""))

    def test_probe_all_asks_each_distinct_url_once(self):
        cfg = load(
            f"seats:\n  a: {{kind: cmd, local: true, probe: '{self.server.url}'}}\n"
            f"  b: {{kind: cmd, local: true, probe: '{self.server.url}'}}\n"
            "  c: {kind: cmd, local: true}\n"
        )
        self.assertEqual(local.probe_all(cfg), {"a": (True, ""), "b": (True, ""), "c": (True, "")})
        self.assertEqual(self.server.hits, 1)


class ProbeDeadlineTest(unittest.TestCase):
    def test_a_name_that_never_resolves_cannot_hold_the_probe_past_its_deadline(self):
        started = time.monotonic()
        with mock.patch("socket.getaddrinfo", side_effect=lambda *args, **kwargs: time.sleep(10)):
            up, reason = local.probe("http://gpu-box.invalid:8080/health")
        self.assertFalse(up)
        self.assertIn("timed out", reason)
        self.assertLess(time.monotonic() - started, 3)


class SeatBinaryTest(unittest.TestCase):
    def test_a_launcher_is_split_into_assignments_binary_and_arguments(self):
        self.assertEqual(
            swarm_config.parse_launcher(["env", "-u", "A", "X=1", "/opt/omp", "--profile", "p"]),
            (["X=1"], "/opt/omp", ["--profile", "p"]),
        )
        self.assertEqual(swarm_config.parse_launcher(["codex"]), ([], "codex", []))

    def test_env_by_path_and_split_strings_are_read_like_plain_words(self):
        self.assertEqual(swarm_config.parse_launcher(["/usr/bin/env", "X=1", "omp"]), (["X=1"], "omp", []))
        self.assertEqual(swarm_config.parse_launcher(["env", "-S", "Y=2 omp --profile p"]), (["Y=2"], "omp", ["--profile", "p"]))
        self.assertEqual(swarm_config.parse_launcher(["env", "--split-string=omp -x"]), ([], "omp", ["-x"]))

    def test_the_binary_is_the_first_word_after_env_its_options_and_assignments(self):
        for launcher, expected in (
            (["env", "X=1", "omp", "--profile", "p"], "omp"),
            (["env", "-u", "FOO", "X=1", "Y=2", "claude"], "claude"),
            (["env", "-i", "codex", "exec"], "codex"),
            (["omp", "--profile", "p"], "omp"),
            (["/opt/bin/wrapper"], "/opt/bin/wrapper"),
            (["env", "X=1"], None),
        ):
            with self.subTest(launcher=launcher):
                self.assertEqual(cli.seat_binary({"kind": "omp", "launcher": launcher}), expected)

    def test_without_a_launcher_it_is_the_kind(self):
        self.assertEqual(cli.seat_binary({"kind": "codex"}), "codex")
        self.assertEqual(cli.seat_binary({"kind": "agy"}), "agy")
        self.assertIsNone(cli.seat_binary({"kind": "cmd"}))


class LauncherTest(unittest.TestCase):
    """omp and codex seats take a launcher, as claude does."""

    def worker(self, seat):
        return types.SimpleNamespace(
            seat=seat, model="m", effort="high", agent="w1", room="r", url="redis://x", path=lambda name: f"/tmp/{name}",
            system_prompt=lambda: "SYS", claude_flags=[],
        )

    def test_omp_launcher_leads_the_command(self):
        argv, _, _ = worker.omp_seat(self.worker({"kind": "omp", "launcher": ["omp", "--profile", "local"]}), "hi", "")
        self.assertEqual(argv[:5], ["omp", "--profile", "local", "-p", "--mode"])

    def test_omp_resume_keeps_the_launcher(self):
        argv, _, _ = worker.omp_seat(self.worker({"kind": "omp", "launcher": ["omp", "--profile", "local"]}), "hi", "sid")
        self.assertEqual(argv[:4], ["omp", "--profile", "local", "-p"])
        self.assertIn("-c", argv)

    def test_omp_names_its_model_on_a_resume_too(self):
        argv, _, _ = worker.omp_seat(self.worker({"kind": "omp"}), "hi", "sid")
        self.assertEqual(argv[argv.index("--model") + 1], "m")
        self.assertLess(argv.index("--model"), argv.index("-c"))

    def test_codex_launcher_leads_the_command_on_a_first_wake_and_a_resume(self):
        seat = {"kind": "codex", "launcher": ["env", "OPENAI_BASE_URL=http://gpu-box.local:8080/v1", "codex"]}
        first, _, _ = worker.codex_seat(self.worker(seat), "hi", "")
        resumed, _, _ = worker.codex_seat(self.worker(seat), "hi", "sid")
        self.assertEqual(first[:4], ["env", "OPENAI_BASE_URL=http://gpu-box.local:8080/v1", "codex", "exec"])
        self.assertEqual(resumed[:5], ["env", "OPENAI_BASE_URL=http://gpu-box.local:8080/v1", "codex", "exec", "resume"])

    def test_without_a_launcher_the_commands_are_unchanged(self):
        self.assertEqual(worker.omp_seat(self.worker({"kind": "omp"}), "hi", "")[0][:3], ["omp", "-p", "--mode"])
        self.assertEqual(worker.codex_seat(self.worker({"kind": "codex"}), "hi", "")[0][:2], ["codex", "exec"])


if __name__ == "__main__":
    unittest.main()
