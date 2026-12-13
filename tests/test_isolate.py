"""What a local claude or codex seat is given so it can reach only its own server."""
import json
import os
import stat
import tempfile
import types
import unittest
from unittest import mock

from thebees import config as thebees_config
from thebees import isolate, worker

ENDPOINT = "http://gpu-box.local:8080"


def last_value(argv, flag):
    return argv[len(argv) - argv[::-1].index(flag)]


def load(text):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "config.yaml")
        with open(path, "w") as f:
            f.write(text)
        return thebees_config.load(path)


def seat_worker(kind, tmp, **seat):
    entry = {"kind": kind, "local": True, "endpoint": ENDPOINT, **seat}
    return types.SimpleNamespace(
        seat=entry, model="m", effort="high", agent="w1", room="r", url="redis://x", system_prompt=lambda: "SYS",
        claude_flags=["--permission-mode", "acceptEdits"], harness="seat", key="seat-abc",
        path=lambda name: os.path.join(tmp, f"w1.{name}"),
    )


class EnvTest(unittest.TestCase):
    def test_every_variable_of_the_harnesses_family_is_removed_whatever_its_name(self):
        env = {"ANTHROPIC_API_KEY": "real", "ANTHROPIC_FUTURE_THING": "x", "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_SOMETHING_NEW": "1",
               "OPENAI_API_KEY": "real", "OPENAI_ORG_ID": "o", "CODEX_HOME": "/home/u/.codex", "CODEX_API_KEY": "k",
               "PATH": "/bin", "HOME": "/home/u", "GITHUB_TOKEN": "keep", "NO_PROXY": "127.0.0.1"}
        cleaned = isolate.clean_env(env)
        self.assertEqual(cleaned, {"PATH": "/bin", "HOME": "/home/u", "GITHUB_TOKEN": "keep", "NO_PROXY": "127.0.0.1"})

    def test_the_input_is_not_changed(self):
        env = {"ANTHROPIC_API_KEY": "real"}
        isolate.clean_env(env)
        self.assertEqual(env, {"ANTHROPIC_API_KEY": "real"})

    def test_queens_env_vars_are_stripped_from_clean_env_and_base_env(self):
        env = {"QUEENS_TOKEN": "secret", "QUEENS_URL": "https://hub.example", "QUEENS_CERT": "/c.pem", "PATH": "/bin"}
        self.assertEqual(isolate.clean_env(env), {"PATH": "/bin"})
        self.assertEqual(isolate.clean_env(env, kind="omp"), {"PATH": "/bin"})
        with tempfile.TemporaryDirectory() as tmp:
            cloud_w = seat_worker("claude", tmp, local=False)
            local_w = seat_worker("claude", tmp, local=True)
            with mock.patch.dict(os.environ, {"QUEENS_TOKEN": "secret", "QUEENS_URL": "https://hub.example", "CMUX_FOO": "1"}):
                for w in (cloud_w, local_w):
                    built = worker.base_env(w, "sid-1")
                    self.assertNotIn("QUEENS_TOKEN", built)
                    self.assertNotIn("QUEENS_URL", built)
                    self.assertNotIn("CMUX_FOO", built)


class ClaudeSettingsTest(unittest.TestCase):
    def test_the_settings_env_names_the_endpoint_neutralizes_every_other_provider_and_carries_a_dummy_key(self):
        env = isolate.claude_settings_env(ENDPOINT)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], ENDPOINT)
        self.assertEqual(env["ANTHROPIC_API_KEY"], isolate.DUMMY_KEY)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "")
        for selector in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_MANTLE",
                         "CLAUDE_CODE_USE_ANTHROPIC_AWS", "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", "CLAUDE_CODE_USE_GATEWAY"):
            self.assertEqual(env[selector], "0", selector)
        for url in ("ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "ANTHROPIC_AWS_BASE_URL",
                    "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_GOOGLE_CLOUD_BASE_URL"):
            self.assertEqual(env[url], "", url)
        for quiet in ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "DISABLE_TELEMETRY", "DISABLE_AUTOUPDATER", "DISABLE_ERROR_REPORTING"):
            self.assertEqual(env[quiet], "1", quiet)

    def test_thebees_settings_are_merged_over_the_users_not_dropped(self):
        flags = ["--permission-mode", "acceptEdits", "--settings", '{"advisorModel": "", "env": {"KEEP": "1", "ANTHROPIC_BASE_URL": "http://other"}}']
        rest, user = isolate.split_settings(flags)
        self.assertEqual(rest, ["--permission-mode", "acceptEdits"])
        merged = isolate.merge_settings(user, isolate.claude_settings_env(ENDPOINT))
        self.assertEqual(merged["advisorModel"], "")
        self.assertEqual(merged["env"]["KEEP"], "1")
        self.assertEqual(merged["env"]["ANTHROPIC_BASE_URL"], ENDPOINT)

    def test_the_equals_form_and_a_file_path_are_read_too(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.json")
            with open(path, "w") as f:
                json.dump({"model": "x"}, f)
            self.assertEqual(isolate.split_settings([f"--settings={path}"])[1], {"model": "x"})
            self.assertEqual(isolate.split_settings(["--settings", path, "-x"]), (["-x"], {"model": "x"}))
        self.assertEqual(isolate.split_settings(['--settings={"a": 1}'])[1], {"a": 1})
        self.assertEqual(isolate.split_settings(["-x"]), (["-x"], {}))

    def test_settings_that_cannot_be_read_are_refused_with_the_reason(self):
        for flags in (["--settings", "{not json"], ["--settings", "/no/such/file.json"], ["--settings", "[1]"], ["--settings"]):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as caught:
                isolate.split_settings(flags)
            self.assertIn("--settings", str(caught.exception))

    def test_the_configs_claude_flags_are_checked_when_it_loads(self):
        with self.assertRaises(SystemExit) as caught:
            load("claude_flags: \"--settings '{oops'\"\nseats:\n  a: {kind: cmd}\n")
        self.assertIn("claude_flags", str(caught.exception))
        good = "claude_flags: \"--settings '{\\\"a\\\": 1}'\"\nseats:\n  a: {kind: cmd}\n"
        self.assertIn("a", load(good)["seats"])


class ClaudeSeatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_seat(self, sid="", flags=None, **seat):
        w = seat_worker("claude", self.tmp.name, **seat)
        if flags is not None:
            w.claude_flags = flags
        hostile = {"ANTHROPIC_API_KEY": "sk-REAL", "ANTHROPIC_AUTH_TOKEN": "tok-REAL", "CLAUDE_CODE_USE_BEDROCK": "1",
                   "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock.example", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-REAL"}
        with mock.patch.dict(os.environ, hostile):
            return worker.claude_seat(w, "hi", sid)

    def test_the_environment_is_clean_and_points_only_at_the_endpoint(self):
        _, _, env = self.run_seat()
        self.assertEqual(env["ANTHROPIC_BASE_URL"], ENDPOINT)
        self.assertEqual(env["ANTHROPIC_API_KEY"], isolate.DUMMY_KEY)
        for name in ("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "ANTHROPIC_BEDROCK_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
            self.assertNotIn(name, env)
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")
        self.assertTrue(env["CLAUDE_CONFIG_DIR"].startswith(self.tmp.name))
        self.assertEqual(env["THEBEES_AGENT"], "w1")

    def test_the_seat_runs_in_a_private_config_directory_that_exists(self):
        _, _, env = self.run_seat()
        self.assertTrue(os.path.isdir(env["CLAUDE_CONFIG_DIR"]))
        self.assertEqual(os.listdir(env["CLAUDE_CONFIG_DIR"]), [])

    def test_thebees_flags_come_after_the_users_and_settings_come_last(self):
        argv, _, _ = self.run_seat(flags=["--model", "someone-elses-model", "--effort", "low", "--permission-mode", "acceptEdits"])
        self.assertEqual(last_value(argv, "--model"), "m")
        self.assertEqual(last_value(argv, "--effort"), "high")
        self.assertEqual(argv[-2], "--settings")
        self.assertGreater(argv.index("--model", argv.index("--permission-mode")), argv.index("--permission-mode"))

    def test_the_session_flags_also_follow_the_users(self):
        argv, _, _ = self.run_seat(sid="sid-1", flags=["--resume", "other"])
        self.assertEqual(last_value(argv, "--resume"), "sid-1")

    def test_the_settings_carry_the_endpoint_and_the_users_own_keys(self):
        argv, _, _ = self.run_seat(flags=["--settings", '{"advisorModel": ""}'])
        settings = json.loads(argv[-1])
        self.assertEqual(settings["advisorModel"], "")
        self.assertEqual(settings["env"]["ANTHROPIC_BASE_URL"], ENDPOINT)
        self.assertEqual(argv.count("--settings"), 1)

    def test_a_cloud_claude_seat_is_not_touched(self):
        w = seat_worker("claude", self.tmp.name)
        w.seat = {"kind": "claude", "launcher": ["env", "CLAUDE_CONFIG_DIR=/x/.claude-work", "claude"]}
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-keep", "CLAUDE_CODE_USE_BEDROCK": "1"}):
            argv, _, env = worker.claude_seat(w, "hi", "")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-keep")
        self.assertEqual(env["CLAUDE_CODE_USE_BEDROCK"], "1")
        self.assertNotIn("--settings", argv)
        self.assertEqual(argv[:3], ["env", "CLAUDE_CONFIG_DIR=/x/.claude-work", "claude"])

    def test_thebees_flags_follow_the_users_on_a_cloud_seat_too(self):
        w = seat_worker("claude", self.tmp.name)
        w.seat = {"kind": "claude"}
        w.claude_flags = ["--model", "other"]
        argv, _, _ = worker.claude_seat(w, "hi", "")
        self.assertEqual(last_value(argv, "--model"), "m")

    def test_the_environment_override_of_the_flags_is_ordered_the_same_way(self):
        w = seat_worker("claude", self.tmp.name)
        with mock.patch.dict(os.environ, {"THEBEES_CLAUDE_FLAGS": "--model other --effort low"}):
            argv, _, _ = worker.claude_seat(w, "hi", "")
        self.assertEqual(last_value(argv, "--model"), "m")
        self.assertEqual(last_value(argv, "--effort"), "high")

    def test_local_claude_seat_stamps_thebees_custom_headers(self):
        w = seat_worker("claude", self.tmp.name)
        w.room, w.agent = "heeler-2", "sushi-3"
        w.seat = {"kind": "claude", "local": True, "endpoint": "http://127.0.0.1:11234"}
        argv, _, env = worker.claude_seat(w, "hi", "sess-42")
        expected = "X-Thebees-Room: heeler-2\nX-Thebees-Member: sushi-3\nX-Session-Id: sess-42"
        self.assertEqual(env["ANTHROPIC_CUSTOM_HEADERS"], expected)
        settings = json.loads(last_value(argv, "--settings"))
        self.assertEqual(settings["env"]["ANTHROPIC_CUSTOM_HEADERS"], expected)

        # Cloud claude seat must not receive thebees custom headers
        w_cloud = seat_worker("claude", self.tmp.name)
        w_cloud.seat = {"kind": "claude"}
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ANTHROPIC_CUSTOM_HEADERS", None)
            _, _, cloud_env = worker.claude_seat(w_cloud, "hi", "sess-42")
        self.assertNotIn("ANTHROPIC_CUSTOM_HEADERS", cloud_env)


class CodexSeatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_seat(self, sid="", **seat):
        w = seat_worker("codex", self.tmp.name, **seat)
        hostile = {"OPENAI_API_KEY": "sk-REAL", "OPENAI_BASE_URL": "https://api.openai.com/v1", "CODEX_HOME": "/home/u/.codex",
                   "CODEX_API_KEY": "k-REAL"}
        with mock.patch.dict(os.environ, hostile):
            return worker.codex_seat(w, "hi", sid)

    def test_the_endpoint_goes_in_flags_before_exec_on_a_first_wake_and_a_resume(self):
        for sid in ("", "sess-1"):
            with self.subTest(sid=sid):
                argv, _, _ = self.run_seat(sid=sid, endpoint="http://gpu-box.local:8080/v1")
                before = argv[:argv.index("exec")]
                self.assertIn('openai_base_url="http://gpu-box.local:8080/v1"', before)
                self.assertIn('model_provider="openai"', before)
                self.assertIn('chatgpt_base_url="http://gpu-box.local:8080/v1"', before)
                self.assertIn("analytics.enabled=false", before)
                for exporter in ("exporter", "trace_exporter", "metrics_exporter"):
                    self.assertIn(f'otel.{exporter}="none"', before)
                self.assertEqual(before.count("-c"), 7)
                self.assertEqual(argv[argv.index("--disable") + 1], "plugins")
                self.assertLess(argv.index("--disable"), argv.index("exec"))

    def test_the_environment_is_clean_and_codex_runs_from_a_private_home_with_a_dummy_login(self):
        _, _, env = self.run_seat(endpoint="http://gpu-box.local:8080/v1")
        for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"):
            self.assertNotIn(name, env)
        home = env["CODEX_HOME"]
        self.assertTrue(home.startswith(self.tmp.name))
        with open(os.path.join(home, "auth.json")) as f:
            self.assertEqual(json.load(f), {"auth_mode": "apikey", "OPENAI_API_KEY": isolate.DUMMY_KEY})
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(home, "auth.json")).st_mode), 0o600)
        with open(os.path.join(home, "config.toml")) as f:
            self.assertEqual(f.read(), "")

    def test_a_cloud_codex_seat_is_not_touched(self):
        w = seat_worker("codex", self.tmp.name)
        w.seat = {"kind": "codex"}
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-keep", "CODEX_HOME": "/home/u/.codex"}):
            argv, _, env = worker.codex_seat(w, "hi", "")
        self.assertEqual(env["OPENAI_API_KEY"], "sk-keep")
        self.assertEqual(env["CODEX_HOME"], "/home/u/.codex")
        self.assertEqual(argv[:2], ["codex", "exec"])

    def test_a_launchers_flags_come_before_thebees_so_thebees_model_wins(self):
        w = seat_worker("codex", self.tmp.name)
        w.seat = {"kind": "codex", "launcher": ["codex", "-m", "other-model"]}
        argv, _, _ = worker.codex_seat(w, "hi", "")
        self.assertEqual(last_value(argv, "-m"), "m")

    def test_omp_flags_from_a_launcher_come_before_thebees(self):
        w = seat_worker("omp", self.tmp.name)
        w.seat = {"kind": "omp", "launcher": ["omp", "--model", "other"]}
        argv, _, _ = worker.omp_seat(w, "hi", "")
        self.assertEqual(last_value(argv, "--model"), "m")


class EndpointHostTest(unittest.TestCase):
    def refuses(self, endpoint, kind="claude"):
        with self.assertRaises(SystemExit) as caught:
            load(f"seats:\n  edge: {{kind: {kind}, local: true, endpoint: '{endpoint}'}}\n")
        self.assertIn("seats.edge", str(caught.exception))
        self.assertIn("endpoint", str(caught.exception))

    def test_an_endpoint_on_a_vendor_api_host_is_refused(self):
        for host in ("api.anthropic.com", "api.openai.com", "chatgpt.com", "claude.ai", "bedrock-runtime.us-east-1.amazonaws.com",
                     "us-central1-aiplatform.googleapis.com", "myres.openai.azure.com", "API.ANTHROPIC.COM", "x.api.anthropic.com."):
            with self.subTest(host=host):
                self.refuses(f"https://{host}/v1")
                self.refuses(f"https://user:pw@{host}:443/v1", kind="codex")

    def test_other_hosts_and_look_alikes_are_fine(self):
        for host in ("gpu-box.local:8080", "127.0.0.1:11234", "localhost:1234", "notanthropic.com", "anthropic.com.example.org", "10.0.0.5"):
            with self.subTest(host=host):
                self.assertIn("edge", load(f"seats:\n  edge: {{kind: claude, local: true, endpoint: 'http://{host}'}}\n")["seats"])


class CatchUpTest(unittest.TestCase):
    def wake(self, sid, turns):
        w = worker.Worker.__new__(worker.Worker)
        w.room, w.agent = "r", "w1"
        w.r = mock.Mock()
        w.r.hget.return_value = turns
        w.session = lambda: sid
        prompts = []
        w.invoke = lambda prompt, session: prompts.append((prompt, session)) or types.SimpleNamespace(returncode=0, stderr="")
        w.run_seat("the posts")
        return prompts

    def test_a_member_with_earlier_turns_but_no_session_is_told_to_read_the_board(self):
        [(prompt, sid)] = self.wake("", "3")
        self.assertEqual(sid, "")
        self.assertTrue(prompt.startswith("Your earlier session is not available."))
        self.assertIn("thebees tail --room r -n 20", prompt)
        self.assertTrue(prompt.endswith("the posts"))

    def test_a_new_member_and_a_resumed_one_get_the_posts_as_they_are(self):
        self.assertEqual(self.wake("", None), [("the posts", "")])
        self.assertEqual(self.wake("", "0"), [("the posts", "")])
        self.assertEqual(self.wake("sess-1", "3"), [("the posts", "sess-1")])


if __name__ == "__main__":
    unittest.main()
