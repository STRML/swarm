from __future__ import annotations

import datetime
import http.server
import json
import os
import struct
import threading
import unittest
import urllib.parse
from unittest import mock

from thebees import config, queens, queens_board, queens_discord


class _MockDiscordState:
    def __init__(self) -> None:
        self.bots: dict[str, dict[str, str]] = {
            "tok-alice": {"id": "100000000000000001", "username": "alice-queens-bot"},
            "tok-bob": {"id": "100000000000000002", "username": "bob-queens-bot"},
        }
        self.channels: dict[str, list[dict]] = {}
        self.uploads: list[tuple[str, bytes]] = []
        self.next_id = 1700000000000000001
        self.rate_limit_once = False
        self.lock = threading.Lock()

    def alloc_id(self) -> str:
        with self.lock:
            val = self.next_id
            self.next_id += 1
            return str(val)


def _extract_multipart_parts(body: bytes, content_type: str) -> tuple[dict, list[tuple[str, bytes]]]:
    boundary = content_type.split("boundary=", 1)[1].strip().encode("ascii")
    payload: dict = {}
    files: list[tuple[str, bytes]] = []
    for raw_part in body.split(b"--" + boundary)[1:]:
        if raw_part.startswith(b"--"):
            break
        raw_part = raw_part.lstrip(b"\r\n")
        if raw_part.endswith(b"\r\n"):
            raw_part = raw_part[:-2]
        head_bytes, _, data = raw_part.partition(b"\r\n\r\n")
        head = head_bytes.decode("utf-8", errors="replace")
        if 'name="payload_json"' in head:
            payload = json.loads(data.decode("utf-8"))
        elif 'filename="' in head:
            fname = head.split('filename="', 1)[1].split('"', 1)[0]
            files.append((fname, data))
    return payload, files


class _MockDiscordHandler(http.server.BaseHTTPRequestHandler):
    state: _MockDiscordState

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, code: int, obj: object) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _auth_bot(self) -> dict[str, str] | None:
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bot "):
            self._send_json(401, {"message": "401: Unauthorized"})
            return None
        bot = self.state.bots.get(auth[4:])
        if bot is None:
            self._send_json(401, {"message": "401: Unauthorized"})
            return None
        return bot

    def do_GET(self) -> None:
        bot = self._auth_bot()
        if bot is None:
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/users/@me":
            self._send_json(200, bot)
            return
        parts = parsed.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "channels" and parts[2] == "messages":
            cid = parts[1]
            qs = urllib.parse.parse_qs(parsed.query)
            after = int(qs["after"][0]) if "after" in qs else 0
            limit = int(qs["limit"][0]) if "limit" in qs else 100
            with self.state.lock:
                msgs = list(self.state.channels.get(cid, []))
            if after > 0:
                msgs = [m for m in msgs if int(m["id"]) > after]
            msgs = list(reversed(msgs))[:limit]
            self._send_json(200, msgs)
            return
        self._send_json(404, {"message": "Not Found"})

    def do_POST(self) -> None:
        bot = self._auth_bot()
        if bot is None:
            return
        with self.state.lock:
            if self.state.rate_limit_once:
                self.state.rate_limit_once = False
                self._send_json(429, {"message": "You are being rate limited.", "retry_after": 0.01})
                return
        parts = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "channels" and parts[2] == "messages":
            cid = parts[1]
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            ctype = self.headers.get("Content-Type") or ""
            if ctype.startswith("multipart/form-data"):
                payload, files = _extract_multipart_parts(raw, ctype)
                with self.state.lock:
                    self.state.uploads.extend(files)
            else:
                payload = json.loads(raw.decode("utf-8"))
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            msg = {
                "id": self.state.alloc_id(),
                "channel_id": cid,
                "author": bot,
                "embeds": payload.get("embeds") or [],
                "timestamp": now_iso,
                "edited_timestamp": None,
            }
            with self.state.lock:
                self.state.channels.setdefault(cid, []).append(msg)
            self._send_json(200, msg)
            return
        self._send_json(404, {"message": "Not Found"})

    def do_PATCH(self) -> None:
        bot = self._auth_bot()
        if bot is None:
            return
        parts = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "channels" and parts[2] == "messages":
            cid, mid = parts[1], parts[3]
            length = int(self.headers.get("Content-Length") or "0")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            with self.state.lock:
                for msg in self.state.channels.get(cid, []):
                    if msg["id"] == mid:
                        if msg["author"]["id"] != bot["id"]:
                            self._send_json(403, {"message": "Cannot edit a message authored by another user"})
                            return
                        msg["embeds"] = payload.get("embeds") or []
                        msg["edited_timestamp"] = now_iso
                        self._send_json(200, msg)
                        return
            self._send_json(404, {"message": "Unknown Message"})
            return
        self._send_json(404, {"message": "Not Found"})

    def do_DELETE(self) -> None:
        bot = self._auth_bot()
        if bot is None:
            return
        parts = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "channels" and parts[2] == "messages":
            cid, mid = parts[1], parts[3]
            with self.state.lock:
                items = self.state.channels.get(cid, [])
                for i, msg in enumerate(items):
                    if msg["id"] == mid:
                        if msg["author"]["id"] != bot["id"]:
                            self._send_json(403, {"message": "Missing Permissions"})
                            return
                        items.pop(i)
                        self.send_response(204)
                        self.end_headers()
                        return
            self._send_json(404, {"message": "Unknown Message"})
            return
        self._send_json(404, {"message": "Not Found"})


class TestQueensDiscord(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = {k: os.environ.get(k) for k in ("THEBEES_AGENT", "SWARM_AGENT")}
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)
        self.state = _MockDiscordState()
        handler = type("Handler", (_MockDiscordHandler,), {"state": self.state})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.api_base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_parse_discord_url_validation_and_config_integration(self) -> None:
        ok = queens_discord.parse_discord_url(
            "discord://123456789012345678?presence=987654321098765432&ttl=600&poll=2.5"
        )
        self.assertEqual(ok["channel_id"], "123456789012345678")
        self.assertEqual(ok["presence_channel_id"], "987654321098765432")
        self.assertEqual(ok["ttl"], 600)
        self.assertEqual(ok["poll"], 2.5)
        self.assertEqual(
            config.validate_queens_url("discord://123456789012345678"),
            "discord://123456789012345678",
        )
        self.assertEqual(queens_board.hub_host("discord://123456789012345678"), "discord:#123456789012345678")

        for bad in (
            "discord://not-a-snowflake",
            "discord://12345",
            "discord://user@123456789012345678",
            "discord://123456789012345678/extra",
            "discord://123456789012345678#frag",
            "discord://123456789012345678?unknown=1",
            "discord://123456789012345678?presence=bad",
            "discord://123456789012345678?ttl=5",
            "discord://123456789012345678?poll=nan",
            "discord://123456789012345678?ttl=60&ttl=120",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.validate_queens_url(bad)

        with self.assertRaises(queens.QueensError) as ctx:
            queens_discord.DiscordClient("discord://123456789012345678", token="")
        self.assertEqual(ctx.exception.code, 2)

    def test_render_fingerprint_png_is_valid_deterministic_with_text_chunk(self) -> None:
        fp = queens_discord.canonical_fingerprint("msg", {"r": "repo:org/app", "b": "hello"})
        png1 = queens_discord.render_fingerprint_png("alice:api", fp, is_presence=False)
        png2 = queens_discord.render_fingerprint_png("alice:api", fp, is_presence=False)
        png_other = queens_discord.render_fingerprint_png("bob:api", fp, is_presence=False)
        self.assertEqual(png1, png2)
        self.assertNotEqual(png1, png_other)
        self.assertTrue(png1.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(png1.endswith(b"IEND\xaeB`\x82"))
        width, height = struct.unpack(">II", png1[16:24])
        self.assertEqual((width, height), (64, 64))
        self.assertIn(b"thebees-fp\x00" + fp.encode("ascii"), png1)

    def test_roundtrip_two_bots_presence_isolation_messages_watch_and_ttl(self) -> None:
        chan = "123456789012345678"
        pres = "987654321098765432"
        url = f"discord://{chan}?presence={pres}&ttl=120&poll=1"

        alice = queens_discord.DiscordClient(url, token="tok-alice", api_base=self.api_base, sse_timeout=0.05)
        bob = queens_discord.DiscordClient(url, token="tok-bob", api_base=self.api_base, sse_timeout=0.05)

        # Join both coordinators: each creates 1 presence card with a PNG fingerprint upload
        a_rec = alice.call("PUT", "/v1/queens/alice:api", {
            "repos": ["org/app"], "env": "staging", "branch": "feat/a",
            "summary": "running tests", "touching": ["src/a.py"], "status": "working",
        })
        self.assertEqual(a_rec["owner"], "alice-queens-bot")
        self.assertEqual(a_rec["rooms"], ["repo:org/app"])
        self.assertEqual(len(self.state.channels[pres]), 1)
        self.assertEqual(len(self.state.uploads), 1)
        self.assertTrue(self.state.uploads[0][0].startswith("fp-"))
        self.assertTrue(self.state.uploads[0][1].startswith(b"\x89PNG"))

        # Second PUT from alice edits her existing presence message in place (still 1 message)
        alice.call("PUT", "/v1/queens/alice:api", {
            "repos": ["org/app"], "env": "staging", "branch": "feat/a",
            "summary": "tests passed", "touching": ["src/a.py"], "status": "waiting",
        })
        self.assertEqual(len(self.state.channels[pres]), 1)

        # Bob registers separately; Discord verifies his bot owner and alice cannot delete bob's card
        b_rec = bob.call("PUT", "/v1/queens/bob:ui", {
            "repos": ["org/app"], "env": "prod", "branch": "main",
            "summary": "watching metrics", "touching": [], "status": "working",
        })
        self.assertEqual(b_rec["owner"], "bob-queens-bot")
        self.assertEqual(len(self.state.channels[pres]), 2)

        who = alice.call("GET", "/v1/queens?repo=org/app")
        self.assertEqual([q["queen_id"] for q in who["queens"]], ["alice:api", "bob:ui"])
        self.assertEqual(who["queens"][0]["summary"], "tests passed")

        # Alice trying to delete bob:ui does not touch bob's bot message
        alice.call("DELETE", "/v1/queens/bob:ui")
        self.assertEqual(len(self.state.channels[pres]), 2)

        # Rate-limited POST retries cleanly and uploads message fingerprint PNG
        self.state.rate_limit_once = True
        sent = alice.call("POST", "/v1/rooms/repo:org/app/messages", {
            "from": "alice:api", "to": ["bob:ui"], "cc": [], "kind": "handoff",
            "topic": "deploy", "refs": {"sha": "abc1234"}, "body": "Ready on staging",
        })
        self.assertEqual(sent["owner"], "alice-queens-bot")
        self.assertTrue(sent["fingerprint_ok"])
        self.assertGreater(sent["id"], 0)
        self.assertEqual(len(self.state.uploads), 3)

        # Bob reads via tail, rooms, and watch events()
        rooms = bob.call("GET", "/v1/rooms")["rooms"]
        self.assertEqual(rooms[0]["room"], "repo:org/app")
        self.assertEqual(rooms[0]["active_queens"], 2)
        self.assertEqual(rooms[0]["message_count"], 1)

        msgs = bob.call("GET", "/v1/rooms/repo:org/app/messages?to=bob:ui")["messages"]
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["body"], "Ready on staging")
        self.assertEqual(msgs[0]["owner"], "alice-queens-bot")
        self.assertTrue(msgs[0]["fingerprint_ok"])

        streamed = list(bob.events("repo:org/app", after=0, to="bob:ui"))
        self.assertEqual(len(streamed), 1)
        self.assertEqual(streamed[0]["id"], sent["id"])

        # Tampering with embed description in Discord triggers fingerprint mismatch flag on read
        self.state.channels[chan][0]["embeds"][0]["description"] = "TAMPERED BODY"
        tampered = bob.call("GET", "/v1/rooms/repo:org/app/messages")["messages"][0]
        self.assertFalse(tampered["fingerprint_ok"])
        self.assertIn("fp_mismatch", tampered["refs"])

        # Lazy TTL expiry hides stale queens on read without deleting them
        stale_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
        self.state.channels[pres][1]["timestamp"] = stale_iso
        self.state.channels[pres][1]["edited_timestamp"] = stale_iso
        who_after = alice.call("GET", "/v1/queens")
        self.assertEqual([q["queen_id"] for q in who_after["queens"]], ["alice:api"])

        # Leave deletes alice's own presence message
        alice.call("DELETE", "/v1/queens/alice:api")
        self.assertEqual(len(self.state.channels[pres]), 1)

    def test_build_client_routes_discord_url_to_discord_client(self) -> None:
        args = queens.argparse.Namespace(hub="discord://123456789012345678", cert="", key="", ca="")
        with mock.patch.dict(os.environ, {"QUEENS_TOKEN": "tok-alice"}, clear=False):
            client = queens._build_client(args, {})
        self.assertIsInstance(client, queens_discord.DiscordClient)
        self.assertEqual(client.channel_id, "123456789012345678")


if __name__ == "__main__":
    unittest.main()
