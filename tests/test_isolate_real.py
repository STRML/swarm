"""Opt-in: run the real claude, codex and omp binaries as local seats in a hostile environment and see who gets contacted.

THEBEES_REAL_BINARIES=1 python3 -m unittest tests.test_isolate_real -v

Three logging servers stand in for the network. A is the seat's endpoint and answers a valid turn, so the harness
finishes the way it does in a real run, first wake and resume. B is a decoy that every inherited variable, settings
file and config file points at. P is an HTTP proxy that every proxy variable points at, with no NO_PROXY set by the
test, so it logs anything not sent straight to A. Everything lives in scratch directories and every key is a dummy:
no real credential is read or needed."""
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

from thebees import isolate, omp_providers, worker

ENABLED = os.environ.get("THEBEES_REAL_BINARIES") == "1"


def binary(name):
    """The harness binary itself. A launcher script on PATH may look for it under HOME, which these runs move, so
    prefer the real file and let THEBEES_REAL_CLAUDE or THEBEES_REAL_CODEX name it when it lives somewhere unusual."""
    candidates = [os.environ.get(f"THEBEES_REAL_{name.upper()}"), os.path.expanduser(f"~/.local/share/{name}/stable/{name}"),
                  os.path.expanduser(f"~/.local/bin/{name}")]
    found = next((os.path.realpath(path) for path in candidates if path and os.path.exists(path)), None)
    return found or shutil.which(name)


BINARIES = {name: binary(name) for name in ("claude", "codex")}
REPLY = "hello from the local model"


def sse(events):
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


def responses_stream():
    item = {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": REPLY, "annotations": []}]}
    response = {"id": "resp_1", "object": "response", "status": "completed", "output": [item],
                "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8}}
    return sse([
        ("response.created", {"type": "response.created", "response": {**response, "status": "in_progress", "output": []}}),
        ("response.output_item.added", {"type": "response.output_item.added", "output_index": 0,
                                        "item": {**item, "status": "in_progress", "content": []}}),
        ("response.output_text.delta", {"type": "response.output_text.delta", "item_id": "msg_1", "output_index": 0,
                                        "content_index": 0, "delta": REPLY}),
        ("response.output_item.done", {"type": "response.output_item.done", "output_index": 0, "item": item}),
        ("response.completed", {"type": "response.completed", "response": response}),
    ])


def messages_stream(model):
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None,
               "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 1}}
    return sse([
        ("message_start", {"type": "message_start", "message": message}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": REPLY}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": 5}}),
        ("message_stop", {"type": "message_stop"}),
    ])


class Logger:
    """Logs every request. With `turns`, answers model requests the way a working server does; else a 401."""

    def __init__(self, turns=False):
        self.seen = []
        seen = self.seen

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def send(self, status, body, kind="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                auth = self.headers.get("x-api-key") or self.headers.get("authorization") or ""
                seen.append(f"{self.command} {self.path} auth={auth[:24]!r}")
                path = self.path.split("?")[0]
                if not turns:
                    return self.send(401, json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "probe"}}).encode())
                if self.command == "POST" and path.endswith("/responses"):
                    return self.send(200, responses_stream(), "text/event-stream")
                if self.command == "POST" and path.endswith("/messages"):
                    request = json.loads(body or b"{}")
                    if request.get("stream"):
                        return self.send(200, messages_stream(request.get("model", "local-model")), "text/event-stream")
                    message = json.loads(messages_stream("m").split(b"data: ")[1].split(b"\n")[0])["message"]
                    return self.send(200, json.dumps({**message, "content": [{"type": "text", "text": REPLY}], "stop_reason": "end_turn"}).encode())
                if self.command == "GET" and path.endswith("/models"):
                    return self.send(200, json.dumps({"data": [], "has_more": False, "object": "list"}).encode())
                self.send(404, b"{}")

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
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def session_of(stdout):
    for line in stdout.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        found = obj.get("session_id") or obj.get("thread_id")
        if found:
            return found
    return ""


@unittest.skipUnless(ENABLED, "set THEBEES_REAL_BINARIES=1 to run the real harnesses")
class RealBinaryTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="thebees-real-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.a, self.b, self.p = Logger(turns=True), Logger(), Logger()
        for logger in (self.a, self.b, self.p):
            self.addCleanup(logger.stop)
        self.hostile = self.hostile_env()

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
            "http_proxy": self.p.url, "https_proxy": self.p.url,
        }

    def seat_worker(self, kind, model):
        return types.SimpleNamespace(
            seat={"kind": kind, "local": True, "endpoint": self.a.url, "launcher": [BINARIES[kind]]}, model=model, effort=None,
            agent="w1", room="r", url="redis://x", system_prompt=lambda: "You are a test.",
            claude_flags=["--permission-mode", "acceptEdits"], harness="seat", key="seat-real",
            path=lambda name: os.path.join(self.root, f"w1.{name}"),
        )

    def run_seat(self, kind, model, seat, sid=""):
        with mock.patch.dict(os.environ, self.hostile):
            for name in ("NO_PROXY", "no_proxy"):
                os.environ.pop(name, None)
            argv, stdin, env = seat(self.seat_worker(kind, model), "say hi", sid)
        try:
            out = subprocess.run(argv, input=stdin, env=env, cwd=os.path.join(self.root, "project"), capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return types.SimpleNamespace(stdout="", stderr="timed out", returncode=-1)
        return out

    def first_wake_and_resume(self, kind, seat):
        first = self.run_seat(kind, "local-model", seat)
        self.report(kind, "first wake", first)
        self.assertIn(REPLY, first.stdout, first.stderr[-400:])
        sid = session_of(first.stdout)
        self.assertTrue(sid, "the first wake named no session")
        taken = len(self.a.seen)
        resumed = self.run_seat(kind, "local-model", seat, sid)
        self.report(kind, "resume", resumed)
        self.assertIn(REPLY, resumed.stdout, resumed.stderr[-400:])
        self.assertGreater(len(self.a.seen), taken, "the resume never reached the endpoint")

    def report(self, kind, phase, out):
        print(f"\n{kind} {phase}: exit {out.returncode}; endpoint A {len(self.a.seen)} requests "
              f"{sorted(set(self.a.seen))[:6]}; decoy B {len(self.b.seen)}; proxy P {len(self.p.seen)} {sorted(set(self.p.seen))[:6]}")

    def check_nothing_else_was_contacted(self):
        self.assertEqual(self.b.seen, [], "the decoy was contacted")
        self.assertEqual(self.p.seen, [], "something else was contacted through the proxy")
        self.assertFalse([line for line in self.a.seen if "their" in line], "a real key reached the endpoint")

    @unittest.skipUnless(BINARIES["claude"], "claude is not installed")
    def test_claude_finishes_a_turn_and_a_resume_talking_only_to_its_endpoint(self):
        self.first_wake_and_resume("claude", worker.claude_seat)
        self.check_nothing_else_was_contacted()

    @unittest.skipUnless(BINARIES["codex"], "codex is not installed")
    def test_codex_finishes_a_turn_and_a_resume_talking_only_to_its_endpoint(self):
        self.first_wake_and_resume("codex", worker.codex_seat)
        self.check_nothing_else_was_contacted()


def omp_rules():
    """omp's embedded provider rules: a zstd file inside its binary, found by trying each zstd frame."""
    path = shutil.which("omp")
    if not (path and shutil.which("zstd")):
        return None
    with open(os.path.realpath(path), "rb") as f:
        data = f.read()
    start = 0
    while (start := data.find(b"\x28\xb5\x2f\xfd", start)) >= 0:
        out = subprocess.run(["zstd", "-dc", "-q"], input=data[start:start + 6_000_000], capture_output=True).stdout
        if out[:1] == b"{" and b'"auth"' in out[:2_000_000]:
            return json.loads(out)
        start += 4
    return None


@unittest.skipUnless(ENABLED, "set THEBEES_REAL_BINARIES=1 to run the real harnesses")
class OmpProviderListTest(unittest.TestCase):
    def test_the_list_names_every_provider_the_installed_omp_ships_except_the_ones_that_run_here(self):
        rules = omp_rules()
        if rules is None:
            self.skipTest("omp or zstd is not installed, or its rules are not where they were in omp " + omp_providers.OMP_VERSION)
        shipped = {p["id"] for p in rules["auth"]["providers"]} | set(rules["providers"])
        missing = shipped - omp_providers.OMP_CLOUD_PROVIDERS - omp_providers.OMP_LOCAL_PROVIDERS
        self.assertEqual(missing, set(), "this omp ships providers src/thebees/omp_providers.py does not name; regenerate it")
        names = set()
        for provider in rules["providers"].values():
            names.update(provider.get("envVars") or [])
        self.assertEqual({n for n in names if n not in omp_providers.OMP_ENV and not n.startswith(isolate.OMP_PREFIXES)}, set())


if __name__ == "__main__":
    unittest.main()
