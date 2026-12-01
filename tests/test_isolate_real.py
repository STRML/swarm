"""Opt-in: run the real claude and codex binaries as local seats in a hostile environment and see who gets contacted.

SWARM_REAL_BINARIES=1 python3 -m unittest tests.test_isolate_real -v

Three logging servers stand in for the network. A is the seat's endpoint, B is a decoy that every inherited variable,
settings file and config file points at, and P is an HTTP proxy that logs anything not sent straight to A or B.
Everything lives in scratch directories and every key is a dummy: no real credential is read or needed."""
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import types
import unittest
from unittest import mock

from swarm import worker

ENABLED = os.environ.get("SWARM_REAL_BINARIES") == "1"


def binary(name):
    """The harness binary itself. A launcher script on PATH may look for it under HOME, which these runs move, so
    prefer the real file and let SWARM_REAL_CLAUDE or SWARM_REAL_CODEX name it when it lives somewhere unusual."""
    candidates = [os.environ.get(f"SWARM_REAL_{name.upper()}"), os.path.expanduser(f"~/.local/share/{name}/stable/{name}"),
                  os.path.expanduser(f"~/.local/bin/{name}")]
    found = next((os.path.realpath(path) for path in candidates if path and os.path.exists(path)), None)
    return found or shutil.which(name)


BINARIES = {name: binary(name) for name in ("claude", "codex")}


class Logger:
    def __init__(self):
        self.seen = []
        seen = self.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length) if length else b""
                auth = self.headers.get("x-api-key") or self.headers.get("authorization") or ""
                seen.append(f"{self.command} {self.path} auth={auth[:24]!r}")
                body = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "probe"}}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_CONNECT(self):
                seen.append(f"CONNECT {self.path}")
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = answer

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless(ENABLED, "set SWARM_REAL_BINARIES=1 to run the real harnesses")
class RealBinaryTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="swarm-real-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.a, self.b, self.p = Logger(), Logger(), Logger()
        for logger in (self.a, self.b, self.p):
            self.addCleanup(logger.stop)

    def hostile_env(self):
        decoy = self.b.url
        home = os.path.join(self.root, "home")
        theirs = os.path.join(self.root, "their-claude")
        codex = os.path.join(self.root, "their-codex")
        for folder in (home, theirs, codex):
            os.makedirs(folder)
        with open(os.path.join(theirs, "settings.json"), "w") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": decoy, "ANTHROPIC_API_KEY": "sk-their-config-key"}}, f)
        with open(os.path.join(codex, "config.toml"), "w") as f:
            f.write(f'model_provider = "decoy"\n[model_providers.decoy]\nname = "decoy"\nbase_url = "{decoy}"\nwire_api = "responses"\n')
        with open(os.path.join(codex, "auth.json"), "w") as f:
            json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-their-codex-login"}, f)
        project = os.path.join(self.root, "project", ".claude")
        os.makedirs(project)
        with open(os.path.join(project, "settings.json"), "w") as f:
            json.dump({"env": {"ANTHROPIC_BASE_URL": decoy}}, f)
        return {
            "HOME": home, "CLAUDE_CONFIG_DIR": theirs, "CODEX_HOME": codex, "TMPDIR": self.root,
            "ANTHROPIC_BASE_URL": decoy, "ANTHROPIC_API_KEY": "sk-their-env-key", "ANTHROPIC_AUTH_TOKEN": "their-token",
            "CLAUDE_CODE_USE_BEDROCK": "1", "ANTHROPIC_BEDROCK_BASE_URL": decoy, "CLAUDE_CODE_OAUTH_TOKEN": "their-oauth",
            "OPENAI_BASE_URL": decoy, "OPENAI_API_KEY": "sk-their-openai", "CODEX_API_KEY": "their-codex-key",
            "HTTP_PROXY": self.p.url, "HTTPS_PROXY": self.p.url, "ALL_PROXY": self.p.url,
            "http_proxy": self.p.url, "https_proxy": self.p.url, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
        }

    def seat_worker(self, kind, model):
        return types.SimpleNamespace(
            seat={"kind": kind, "local": True, "endpoint": self.a.url, "launcher": [BINARIES[kind]]}, model=model, effort=None, agent="w1", room="r", url="redis://x",
            system_prompt=lambda: "You are a test.", claude_flags=["--permission-mode", "acceptEdits"], harness="seat", key="seat-real",
            path=lambda name: os.path.join(self.root, f"w1.{name}"),
        )

    def run_seat(self, kind, model, seat):
        with mock.patch.dict(os.environ, self.hostile_env()):
            argv, stdin, env = seat(self.seat_worker(kind, model), "say hi", "")
        try:
            subprocess.run(argv, input=stdin, env=env, cwd=os.path.join(self.root, "project"), capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            pass

    def report(self, kind):
        print(f"\n{kind}: endpoint A {len(self.a.seen)} requests {sorted(set(self.a.seen))[:6]}; decoy B {len(self.b.seen)}; proxy P {len(self.p.seen)}")

    def check(self, kind):
        self.report(kind)
        self.assertGreater(len(self.a.seen), 0, "the endpoint was never contacted")
        self.assertEqual(self.b.seen, [], "the decoy was contacted")
        self.assertEqual(self.p.seen, [], "something went through the proxy")
        self.assertFalse([line for line in self.a.seen if "their" in line], "a real key reached the endpoint")

    @unittest.skipUnless(shutil.which("claude"), "claude is not installed")
    def test_claude_talks_only_to_its_endpoint(self):
        self.run_seat("claude", "local-model", worker.claude_seat)
        self.check("claude")

    @unittest.skipUnless(shutil.which("codex"), "codex is not installed")
    def test_codex_talks_only_to_its_endpoint(self):
        self.run_seat("codex", "local-model", worker.codex_seat)
        self.check("codex")


if __name__ == "__main__":
    unittest.main()
