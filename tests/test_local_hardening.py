"""Local seats, second pass: option terminators, omp isolation, endpoint parsing, proxies and lazy settings files."""
import json
import os
import tempfile
import unittest
from unittest import mock

from thebees import isolate, omp_providers, worker

try:
    from tests.test_isolate import ENDPOINT, load, seat_worker
except ModuleNotFoundError:
    from test_isolate import ENDPOINT, load, seat_worker


class TerminatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def refused(self, text, where):
        with self.assertRaises(SystemExit) as caught:
            load(text)
        self.assertIn(where, str(caught.exception))
        self.assertIn("--", str(caught.exception))
        self.assertIn("prompt", str(caught.exception))

    def test_a_double_dash_in_claude_flags_is_refused_at_load(self):
        self.refused("claude_flags: '--permission-mode acceptEdits --allowedTools Edit --'\nseats:\n  a: {kind: cmd}\n", "claude_flags")

    def test_a_double_dash_in_any_seats_launcher_is_refused_at_load(self):
        for kind in ("claude", "codex", "omp"):
            with self.subTest(kind=kind):
                self.refused(f"seats:\n  a: {{kind: {kind}, launcher: [env, X=1, {kind}, --]}}\n", "seats.a.launcher")

    def test_a_double_dash_in_the_agy_command_is_refused_at_load(self):
        self.refused("seats:\n  a: {kind: agy, command: [agy, --]}\n", "seats.a.command")

    def test_the_environment_override_is_refused_at_run(self):
        w = seat_worker("claude", self.tmp.name)
        with mock.patch.dict(os.environ, {"THEBEES_CLAUDE_FLAGS": "--allowedTools Edit --"}):
            with self.assertRaises(SystemExit) as caught:
                worker.claude_seat(w, "hi", "")
        self.assertIn("THEBEES_CLAUDE_FLAGS", str(caught.exception))

    def test_a_launcher_with_a_double_dash_is_refused_at_run_for_every_harness(self):
        for kind, seat in (("claude", worker.claude_seat), ("codex", worker.codex_seat), ("omp", worker.omp_seat)):
            with self.subTest(kind=kind):
                w = seat_worker(kind, self.tmp.name)
                w.seat = {"kind": kind, "launcher": [kind, "--"]}
                with self.assertRaises(SystemExit) as caught:
                    seat(w, "hi", "")
                self.assertIn("launcher", str(caught.exception))

    def test_the_agy_command_is_refused_at_run(self):
        w = seat_worker("agy", self.tmp.name)
        w.seat = {"kind": "agy", "command": ["agy", "--"], "writes": False}
        w.workspace = self.tmp.name
        with self.assertRaises(SystemExit) as caught:
            worker.agy_seat(w, "hi", "")
        self.assertIn("command", str(caught.exception))

    def test_a_value_that_merely_contains_dashes_is_fine(self):
        cfg = load("claude_flags: '--append-system-prompt a--b'\nseats:\n  a: {kind: codex, launcher: [env, X=--, codex]}\n")
        self.assertIn("a", cfg["seats"])


class OmpModelTest(unittest.TestCase):
    def cfg(self, model, seat="{kind: omp, local: true, profile: local}"):
        return f"seats:\n  omp-local: {seat}\nmodels:\n  - {{model: '{model}', index: 40, seats: [omp-local]}}\n"

    def refuses(self, model, *needles):
        with self.assertRaises(SystemExit) as caught:
            load(self.cfg(model))
        for needle in needles:
            self.assertIn(needle, str(caught.exception))

    def test_a_provider_and_a_model_are_both_required(self):
        for model in ("/model", "provider/", "/", " /model", "provider/ ", "gpu box/model", "model-only"):
            with self.subTest(model=model):
                self.refuses(model, "seats.omp-local", "<provider>/<model>")

    def test_the_cloud_providers_omp_ships_are_refused_by_name(self):
        shipped = ("anthropic", "openai", "google", "amazon-bedrock", "azure", "google-vertex", "openrouter", "groq", "xai", "github-copilot")
        for provider in shipped:
            with self.subTest(provider=provider):
                self.refuses(f"{provider}/some-model", provider, "cloud")
                self.refuses(f"{provider.upper()}/some-model", "cloud")

    def test_the_list_is_the_one_omp_ships(self):
        self.assertEqual(omp_providers.OMP_VERSION, "19.0.1")
        self.assertTrue({"anthropic", "openai", "google", "amazon-bedrock", "azure"} <= omp_providers.OMP_CLOUD_PROVIDERS)
        self.assertFalse(omp_providers.OMP_CLOUD_PROVIDERS & omp_providers.OMP_LOCAL_PROVIDERS)
        self.assertTrue({"ollama", "lm-studio", "llama.cpp", "vllm", "local"} <= omp_providers.OMP_LOCAL_PROVIDERS)

    def test_a_providers_own_models_and_runtimes_that_run_here_are_fine(self):
        for model in ("gpu-box/deepseek-v4", "ollama/llama3.2:3b", "lm-studio/qwen", "vllm/org/model-7b", "llama.cpp/x"):
            with self.subTest(model=model):
                self.assertIn("omp-local", load(self.cfg(model))["seats"])

    def test_the_same_check_runs_on_the_model_a_spawn_names(self):
        w = seat_worker("omp", tempfile.gettempdir())
        w.seat = {"kind": "omp", "local": True, "profile": "local"}
        for model in ("anthropic/claude-sonnet-5-5", "/x", "plain"):
            with self.subTest(model=model), self.assertRaises(SystemExit):
                w.model = model
                worker.omp_seat(w, "hi", "")


class OmpEnvironmentTest(unittest.TestCase):
    HOSTILE = {
        "ANTHROPIC_API_KEY": "k", "OPENAI_API_KEY": "k", "GEMINI_API_KEY": "k", "GROQ_API_KEY": "k", "OPENROUTER_API_KEY": "k",
        "MISTRAL_API_KEY": "k", "AWS_PROFILE": "p", "AWS_ACCESS_KEY_ID": "k", "AZURE_OPENAI_API_KEY": "k",
        "GOOGLE_APPLICATION_CREDENTIALS": "/x", "GOOGLE_CLOUD_PROJECT": "p", "FOUNDRY_BASE_URL": "https://cloud.example",
        "OTARI_BASE_URL": "https://cloud.example", "COPILOT_GITHUB_TOKEN": "t", "HF_TOKEN": "t", "PI_SMOL_MODEL": "anthropic/haiku",
        "PI_PLAN_MODEL": "openai/gpt", "OMP_PROFILE": "work", "EXA_API_KEY": "k", "CODEX_HOME": "/x", "CLAUDE_CODE_USE_BEDROCK": "1",
    }
    KEPT = {"PATH": "/bin", "HOME": "/home/u", "GITHUB_TOKEN": "keep", "LANG": "C", "TERM": "xterm"}

    def test_a_local_omp_seat_gets_no_vendor_key_endpoint_or_model_override(self):
        tmp = tempfile.mkdtemp()
        w = seat_worker("omp", tmp)
        w.seat = {"kind": "omp", "local": True, "profile": "local"}
        w.model = "gpu-box/m"
        with mock.patch.dict(os.environ, {**self.HOSTILE, **self.KEPT}):
            _, _, env = worker.omp_seat(w, "hi", "")
        self.assertEqual({k for k in env if k in self.HOSTILE}, set())
        for name, value in self.KEPT.items():
            if name != "PATH":
                self.assertEqual(env[name], value)

    def test_a_cloud_omp_seat_keeps_its_environment(self):
        tmp = tempfile.mkdtemp()
        w = seat_worker("omp", tmp)
        w.seat = {"kind": "omp"}
        with mock.patch.dict(os.environ, self.HOSTILE):
            _, _, env = worker.omp_seat(w, "hi", "")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "k")
        self.assertEqual(env["OMP_PROFILE"], "work")

    def test_every_variable_omp_names_for_a_provider_is_in_the_list(self):
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "MISTRAL_API_KEY", "XAI_API_KEY",
                     "OPENROUTER_API_KEY", "AZURE_OPENAI_API_KEY", "COPILOT_GITHUB_TOKEN", "CURSOR_ACCESS_TOKEN", "KILO_API_KEY"):
            with self.subTest(name=name):
                self.assertEqual(isolate.clean_env({name: "k"}, "omp"), {})


class EndpointNormalizationTest(unittest.TestCase):
    def refuses(self, endpoint):
        text = "seats:\n  edge: {kind: claude, local: true, endpoint: " + json.dumps(endpoint) + "}\n"
        with self.assertRaises(SystemExit) as caught:
            load(text)
        self.assertIn("seats.edge", str(caught.exception))
        self.assertIn("endpoint", str(caught.exception))

    def test_surrounding_whitespace_is_stripped_and_then_the_host_is_checked(self):
        for endpoint in ("https://api.anthropic.com ", " https://api.openai.com", "\thttps://chatgpt.com/v1\n"):
            with self.subTest(endpoint=endpoint):
                self.refuses(endpoint)
        cfg = load("seats:\n  edge: {kind: claude, local: true, endpoint: ' http://gpu-box.local:8080 '}\n")
        self.assertEqual(cfg["seats"]["edge"]["endpoint"], "http://gpu-box.local:8080")

    def test_whitespace_control_characters_quotes_and_backslashes_inside_are_refused(self):
        for endpoint in ("http://gpu box.local", "http://gpu-box.local:80 80", "http://gpu-box.local/\x00", "http://gpu-box.local/\x1b[0m",
                         "http://gpu-box.local/a\tb", "http://gpu-box.local/a\nb", 'http://gpu-box.local/"x', "http://gpu-box.local\\x",
                         "https://api.anthropic.com\\@gpu-box.local", "http://gpu-box.local/\x7f", "http://gpu-box.local/a\u2028b"):
            with self.subTest(endpoint=endpoint):
                self.refuses(endpoint)

    def test_a_hostname_is_required(self):
        for endpoint in ("https:///", "http://", "https://:8080", "http://@/", "https://user@:80/x", "http:///v1", "ftp://gpu-box.local", "gpu-box.local"):
            with self.subTest(endpoint=endpoint):
                self.refuses(endpoint)

    def test_a_port_that_is_not_a_number_is_refused(self):
        for endpoint in ("http://gpu-box.local:abc", "http://gpu-box.local:99999", "http://[::1"):
            with self.subTest(endpoint=endpoint):
                self.refuses(endpoint)

    def test_hosts_are_compared_after_the_normalization_url_parsers_apply(self):
        for host in ("API.ANTHROPIC.COM", "api.anthropic.com.", "ａpi.anthropic.com", "api。anthropic。com", "%61pi.anthropic.com",
                     "api.anthropic.com..", "API.OPENAI.COM:443", "api%2eanthropic.com",
                     "ＡＰＩ.ａｎｔｈｒｏｐｉｃ.ｃｏｍ"):
            with self.subTest(host=host):
                self.refuses(f"https://{host}/v1")
                self.refuses(f"https://user:pw@{host}")

    def test_look_alikes_and_local_names_still_pass(self):
        for host in ("gpu-box.local:8080", "notanthropic.com", "anthropic.com.example.org", "[::1]:8080", "127.0.0.1", "bücher.example"):
            with self.subTest(host=host):
                cfg = load(f"seats:\n  edge: {{kind: codex, local: true, endpoint: 'http://{host}'}}\n")
                self.assertIn("edge", cfg["seats"])

    def test_the_normalized_host_is_what_the_proxy_exemption_uses(self):
        self.assertEqual(isolate.endpoint_host("http://User:pw@GPU-Box.Local.:8080/v1"), "gpu-box.local")
        self.assertEqual(isolate.endpoint_host("http://[::1]:8080"), "::1")


class ProxyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def env(self, kind, seat_fn, **inherited):
        w = seat_worker(kind, self.tmp.name)
        w.seat["endpoint"] = "http://GPU-Box.local:8080/v1"
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example:3128", "HTTP_PROXY": "http://proxy.example:3128", **inherited}):
            for name in ("NO_PROXY", "no_proxy"):
                if name not in inherited:
                    os.environ.pop(name, None)
            return seat_fn(w, "hi", "")[2]

    def test_the_endpoint_host_is_exempt_from_an_inherited_proxy_for_claude_and_codex(self):
        for kind, seat_fn in (("claude", worker.claude_seat), ("codex", worker.codex_seat)):
            with self.subTest(kind=kind):
                env = self.env(kind, seat_fn)
                self.assertEqual(env["NO_PROXY"], "gpu-box.local")
                self.assertEqual(env["no_proxy"], "gpu-box.local")
                self.assertEqual(env["HTTPS_PROXY"], "http://proxy.example:3128")

    def test_an_existing_no_proxy_list_is_kept_and_extended_once(self):
        env = self.env("claude", worker.claude_seat, NO_PROXY="corp.example,10.0.0.0/8", no_proxy="other.example")
        self.assertEqual(env["NO_PROXY"], "corp.example,10.0.0.0/8,gpu-box.local")
        self.assertEqual(env["no_proxy"], "other.example,gpu-box.local")
        again = self.env("claude", worker.claude_seat, NO_PROXY="gpu-box.local,corp.example")
        self.assertEqual(again["NO_PROXY"], "gpu-box.local,corp.example")

    def test_a_cloud_seat_keeps_its_proxy_settings(self):
        w = seat_worker("claude", self.tmp.name)
        w.seat = {"kind": "claude"}
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://proxy.example:3128"}):
            env = worker.claude_seat(w, "hi", "")[2]
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy.example:3128")
        self.assertNotIn("gpu-box", env.get("NO_PROXY", ""))


class LazySettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_settings_file_is_not_read_when_no_local_claude_seat_exists(self):
        cfg = load("claude_flags: '--settings /no/such/file.json'\nseats:\n  a: {kind: cmd}\n  c: {kind: claude}\n")
        self.assertIn("c", cfg["seats"])

    def test_a_json_literal_is_still_checked_without_a_local_seat(self):
        with self.assertRaises(SystemExit):
            load("claude_flags: \"--settings '{oops'\"\nseats:\n  a: {kind: cmd}\n")

    def test_a_missing_settings_file_is_refused_when_a_local_claude_seat_exists(self):
        with self.assertRaises(SystemExit) as caught:
            load(f"claude_flags: '--settings /no/such/file.json'\nseats:\n  c: {{kind: claude, local: true, endpoint: '{ENDPOINT}'}}\n")
        self.assertIn("claude_flags", str(caught.exception))

    def test_a_relative_path_resolves_from_the_working_directory_as_the_worker_does(self):
        path = os.path.join(self.tmp.name, "extra.json")
        with open(path, "w") as f:
            json.dump({"model": "x"}, f)
        text = f"claude_flags: '--settings extra.json'\nseats:\n  c: {{kind: claude, local: true, endpoint: '{ENDPOINT}'}}\n"
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(self.tmp.name)
        self.assertIn("c", load(text)["seats"])
        w = seat_worker("claude", self.tmp.name)
        w.claude_flags = ["--settings", "extra.json"]
        argv, _, _ = worker.claude_seat(w, "hi", "")
        self.assertEqual(json.loads(argv[-1])["model"], "x")
        os.chdir(tempfile.gettempdir())
        with self.assertRaises(SystemExit):
            load(text)


if __name__ == "__main__":
    unittest.main()
