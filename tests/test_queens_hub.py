"""Tests for the optional Queens hub server (`src/thebees/queens_hub.py` & `thebees queens serve`)."""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HAS_HUB_DEPS = all(importlib.util.find_spec(m) is not None for m in ("fastapi", "httpx", "uvicorn"))

if HAS_HUB_DEPS:
    import httpx
    from fastapi.testclient import TestClient
    from thebees import cli, queens_hub


class _Clock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


ALICE_XFCC = {
    "X-Forwarded-Client-Cert": 'By=spiffe://cluster.local/ns/mesh/sa/queens;Hash=abc;Subject="CN=alice@example.com,O=Example"'
}
BOB_XFCC = {
    "X-Forwarded-Client-Cert": 'By=spiffe://cluster.local/ns/mesh/sa/queens;Hash=def;Subject="CN=bob@example.com,O=Example"'
}
OUTSIDER_XFCC = {
    "X-Forwarded-Client-Cert": 'By=spiffe://cluster.local/ns/mesh/sa/queens;Hash=ghi;Subject="CN=eve@evil.org,O=Evil"'
}


@unittest.skipUnless(HAS_HUB_DEPS, "optional thebees[hub] dependencies not installed")
class TestQueensHub(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in ("THEBEES_AGENT", "SWARM_AGENT")}
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _make_client(
        self,
        *,
        allowed_domains: str = "example.com",
        trust_xfcc: bool = True,
        verifier=None,
        **overrides,
    ) -> tuple["TestClient", _Clock]:
        clock = _Clock()
        settings = queens_hub.Settings(
            allowed_domains=allowed_domains,
            trust_xfcc=trust_xfcc,
            allow_dev_auth=False,
            dev_owner="",
            **overrides,
        )
        app = queens_hub.create_app(settings, verifier=verifier, clock=clock)
        return TestClient(app), clock

    def test_health_and_board_csp(self) -> None:
        c, _ = self._make_client()
        r = c.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "healthy", "service": "queens", "active_queens": 0, "active_rooms": 0})
        html = c.get("/")
        self.assertEqual(html.status_code, 200)
        self.assertIn("sha256-", html.headers["content-security-policy"])
        self.assertEqual(html.headers["x-frame-options"], "DENY")
        self.assertEqual(html.headers["x-content-type-options"], "nosniff")

    def test_xfcc_disabled_by_default_blocks_forged_header(self) -> None:
        # Fail-closed default: Settings() must NOT trust X-Forwarded-Client-Cert unless opted in.
        self.assertFalse(queens_hub.Settings().trust_xfcc)
        c, _ = self._make_client(trust_xfcc=False)
        r = c.get("/v1/queens", headers=ALICE_XFCC)
        self.assertEqual(r.status_code, 401)

    def test_xfcc_auth_domain_and_malformed_rejection(self) -> None:
        c, _ = self._make_client(allowed_domains="example.com", trust_xfcc=True)
        self.assertEqual(c.get("/v1/queens").status_code, 401)
        self.assertEqual(c.get("/v1/queens", headers=ALICE_XFCC).status_code, 200)
        self.assertEqual(c.get("/v1/queens", headers=OUTSIDER_XFCC).status_code, 403)
        # Multiple non-empty subjects fail closed
        multi = {"X-Forwarded-Client-Cert": 'Subject="CN=alice@example.com",Subject="CN=bob@example.com"'}
        self.assertEqual(c.get("/v1/queens", headers=multi).status_code, 401)
        # Backslash escape fails closed
        esc = {"X-Forwarded-Client-Cert": r'Subject="CN=alice@example.com\,CN=bob@example.com"'}
        self.assertEqual(c.get("/v1/queens", headers=esc).status_code, 401)
        # Workload-only Subject="" without bearer fails closed
        mesh_only = {"X-Forwarded-Client-Cert": 'By=spiffe://cluster.local/ns/gw;Subject=""'}
        self.assertEqual(c.get("/v1/queens", headers=mesh_only).status_code, 401)

    def test_bearer_verifier_and_workload_xfcc_fallthrough(self) -> None:
        async def fake_verify(token: str):
            return {"good-tok": "alice@example.com", "evil-tok": "eve@evil.org"}.get(token)

        c, _ = self._make_client(allowed_domains="example.com", trust_xfcc=True, verifier=fake_verify)
        # Direct Bearer works
        self.assertEqual(c.get("/v1/queens", headers={"Authorization": "Bearer good-tok"}).status_code, 200)
        self.assertEqual(c.get("/v1/queens", headers={"Authorization": "Bearer bad-tok"}).status_code, 401)
        self.assertEqual(c.get("/v1/queens", headers={"Authorization": "Bearer evil-tok"}).status_code, 403)
        # Workload-only Istio XFCC (Subject="") falls through to Bearer
        headers = {
            "X-Forwarded-Client-Cert": 'By=spiffe://cluster.local/ns/gw;Subject=""',
            "Authorization": "Bearer good-tok",
        }
        r = c.put("/v1/queens/alice:coord", json={"summary": "mesh"}, headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["owner"], "alice@example.com")
        # Non-empty malformed XFCC NEVER falls through even with a valid Bearer token
        bad_headers = {
            "X-Forwarded-Client-Cert": 'Subject="CN=not-an-email"',
            "Authorization": "Bearer good-tok",
        }
        self.assertEqual(c.get("/v1/queens", headers=bad_headers).status_code, 401)

    def test_allowed_domains_empty_permits_any_valid_email(self) -> None:
        c, _ = self._make_client(allowed_domains="", trust_xfcc=True)
        self.assertEqual(c.get("/v1/queens", headers=OUTSIDER_XFCC).status_code, 200)

    def test_queen_lifecycle_ownership_ttl_and_post_refresh(self) -> None:
        c, clock = self._make_client()
        self.assertEqual(queens_hub.Settings().queen_ttl, 300)

        # Username scoping enforced
        self.assertEqual(c.put("/v1/queens/bob:spoof", json={}, headers=ALICE_XFCC).status_code, 403)
        self.assertEqual(c.put("/v1/queens/bad-no-colon", json={}, headers=ALICE_XFCC).status_code, 400)

        r = c.put(
            "/v1/queens/alice:payments",
            json={"repos": ["org/payments"], "branch": "main", "env": "staging", "summary": "migrating"},
            headers=ALICE_XFCC,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["owner"], "alice@example.com")
        self.assertEqual(r.json()["rooms"], ["repo:org/payments"])
        self.assertEqual(c.put("/v1/queens/bob:infra", json={"repos": ["org/payments"]}, headers=BOB_XFCC).status_code, 200)
        # Cross-owner delete refused
        self.assertEqual(c.delete("/v1/queens/alice:payments", headers=BOB_XFCC).status_code, 403)

        # Auto-room created for repo:org/payments
        rooms = c.get("/v1/rooms", headers=ALICE_XFCC).json()["rooms"]
        self.assertEqual(rooms, [{"room": "repo:org/payments", "queens": 2, "messages": 0, "last_id": 0}])

        # Advance 250s (within 300s TTL): Alice posts a message -> refreshes ONLY alice:payments
        clock.t += 250
        msg_r = c.post(
            "/v1/rooms/repo:org/payments/messages",
            json={"from": "alice:payments", "to": ["bob:infra"], "kind": "handoff", "topic": "cutover", "body": "ready", "refs": {"sha": "abc1234"}},
            headers=ALICE_XFCC,
        )
        self.assertEqual(msg_r.status_code, 201)
        self.assertEqual(msg_r.json()["id"], 1)
        # Alice cannot post as bob:infra
        self.assertEqual(
            c.post("/v1/rooms/repo:org/payments/messages", json={"from": "bob:infra", "body": "spoof"}, headers=ALICE_XFCC).status_code,
            403,
        )

        # Advance another 100s (total 350s for bob, 100s since post for alice)
        clock.t += 100
        qids = [q["queen_id"] for q in c.get("/v1/queens", headers=ALICE_XFCC).json()["queens"]]
        self.assertEqual(qids, ["alice:payments"])

        # Advance another 201s -> alice expires too
        clock.t += 201
        self.assertEqual(c.get("/v1/queens", headers=ALICE_XFCC).json()["queens"], [])

    def test_messages_filtering_room_validation_and_size_caps(self) -> None:
        c, _ = self._make_client(body_max_bytes=64)
        # Path traversal room rejected
        self.assertEqual(
            c.get("/v1/rooms/repo:org%2F..%2Fetc/messages", headers=ALICE_XFCC).status_code,
            400,
        )
        self.assertEqual(
            c.post("/v1/rooms/repo:org/app/messages", json={"from": "alice:a", "body": "x" * 65}, headers=ALICE_XFCC).status_code,
            413,
        )
        # ASGI 64 KiB body cap enforced even on large JSON
        big = json.dumps({"from": "alice:a", "body": "x" * (70 * 1024)}).encode("utf-8")
        self.assertEqual(
            c.post("/v1/rooms/repo:org/app/messages", content=big, headers={**ALICE_XFCC, "Content-Type": "application/json"}).status_code,
            413,
        )
        # Broadcast vs targeted filtering
        c.post("/v1/rooms/repo:org/app/messages", json={"from": "alice:a", "body": "broadcast"}, headers=ALICE_XFCC)
        c.post("/v1/rooms/repo:org/app/messages", json={"from": "alice:a", "to": ["bob:b"], "body": "for bob"}, headers=ALICE_XFCC)
        c.post("/v1/rooms/repo:org/app/messages", json={"from": "alice:a", "to": ["carol:c"], "body": "for carol"}, headers=ALICE_XFCC)
        bob_msgs = c.get("/v1/rooms/repo:org/app/messages?to=bob:b", headers=BOB_XFCC).json()["messages"]
        self.assertEqual([m["body"] for m in bob_msgs], ["broadcast", "for bob"])

    def test_sse_stream_and_slot_release(self) -> None:
        c, _ = self._make_client(max_sse_per_owner=1)
        c.post("/v1/rooms/repo:org/app/messages", json={"from": "alice:a", "body": "hello sse"}, headers=ALICE_XFCC)
        with c.stream("GET", "/v1/rooms/repo:org/app/stream?after=0&limit=1", headers=ALICE_XFCC) as resp:
            self.assertEqual(resp.status_code, 200)
            self.assertIn("text/event-stream", resp.headers["content-type"])
            raw = "".join(resp.iter_text())
        self.assertIn(": connected", raw)
        self.assertIn('"body":"hello sse"', raw)
        # Slot was released so a second stream succeeds
        with c.stream("GET", "/v1/rooms/repo:org/app/stream?after=0&limit=1", headers=ALICE_XFCC) as resp2:
            self.assertEqual(resp2.status_code, 200)

    def test_run_server_guards_loopback_and_auth_backend(self) -> None:
        # No auth backend configured -> ValueError
        with self.assertRaisesRegex(ValueError, "no authentication backend"):
            queens_hub.run_server(
                host="127.0.0.1",
                port=8000,
                settings=queens_hub.Settings(trust_xfcc=False, auth_verify_url="", allow_dev_auth=False, dev_owner=""),
            )
        # --dev-owner on 0.0.0.0 without QUEENS_ALLOW_DEV_AUTH=1 -> ValueError
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("QUEENS_ALLOW_DEV_AUTH", None)
            with self.assertRaisesRegex(ValueError, "loopback"):
                queens_hub.run_server(
                    host="0.0.0.0",
                    port=8000,
                    settings=queens_hub.Settings(allow_dev_auth=True, dev_owner="dev@localhost"),
                )

    def test_cli_serve_worker_guard_and_port_validation(self) -> None:
        # Worker guard blocks `thebees queens serve`
        with mock.patch.dict(os.environ, {"THEBEES_AGENT": "w-1"}):
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(["queens", "serve", "--dev-owner", "dev@localhost"])
            self.assertEqual(rc, 2)
        # Invalid port rejected cleanly without starting uvicorn
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli.main(["queens", "serve", "--port", "70000", "--dev-owner", "dev@localhost"])
        self.assertEqual(rc, 2)
        self.assertIn("--port", err.getvalue())

    def test_bearer_verifier_caching_and_errors(self) -> None:
        calls = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if req.headers.get("authorization") == "Bearer valid":
                return httpx.Response(200, json={"email": "Alice@Example.com"})
            return httpx.Response(401, json={"detail": "nope"})

        async def run() -> None:
            v = queens_hub.BearerVerifier("https://auth.example.com/verify", ttl=60.0)
            await v.client.aclose()
            v.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                self.assertEqual(await v("valid"), "alice@example.com")
                self.assertEqual(await v("valid"), "alice@example.com")
                self.assertEqual(calls, 1)  # cached
                self.assertIsNone(await v("invalid"))
                self.assertEqual(calls, 2)  # negative not cached
                self.assertIsNone(await v("invalid"))
                self.assertEqual(calls, 3)
            finally:
                await v.client.aclose()

        asyncio.run(run())

    def test_cli_client_roundtrip_against_real_queens_hub(self) -> None:
        """End-to-end check: `thebees queens` CLI talking to real `queens_hub` over loopback HTTP."""
        import socket
        import threading
        import time
        import uvicorn

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        cfg = queens_hub.Settings(allow_dev_auth=True, dev_owner="alice@example.com", allowed_domains="example.com")
        server = uvicorn.Server(uvicorn.Config(queens_hub.create_app(cfg), host="127.0.0.1", port=port, log_level="error"))
        server.install_signal_handlers = lambda: None
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 5.0
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(server.started, "queens_hub uvicorn server did not start")

            with tempfile.TemporaryDirectory() as td:
                env = {
                    "QUEENS_URL": f"http://127.0.0.1:{port}",
                    "QUEENS_STATE": str(Path(td) / "queens.json"),
                }
                with mock.patch.dict(os.environ, env, clear=False):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(["queens", "join", "--id", "alice:e2e", "--repo", "org/demo", "--summary", "live e2e", "--json"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(out.getvalue())["owner"], "alice@example.com")

                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(["queens", "send", "--room", "repo:org/demo", "--kind", "handoff", "hello from cli", "--json"])
                    self.assertEqual(rc, 0)
                    self.assertEqual(json.loads(out.getvalue())["id"], 1)

                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(["queens", "tail", "--room", "repo:org/demo", "--json"])
                    self.assertEqual(rc, 0)
                    msgs = json.loads(out.getvalue())["messages"]
                    self.assertEqual([m["body"] for m in msgs], ["hello from cli"])

                    out = io.StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(["queens", "leave", "--id", "alice:e2e", "--json"])
                    self.assertEqual(rc, 0)
        finally:
            server.should_exit = True
            t.join(timeout=5.0)
