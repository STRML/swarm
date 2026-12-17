from __future__ import annotations

import datetime
import http.server
import io
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

from thebees import cli, config, queens, queens_board, queens_discord


class _MockDiscordState:
    def __init__(self) -> None:
        self.bots: dict[str, dict] = {
            "tok-alice": {"id": "100000000000000001", "username": "alice-queens-bot", "bot": True},
            "tok-alice-fresh": {"id": "100000000000000001", "username": "alice-queens-bot", "bot": True},
            "tok-bob": {"id": "100000000000000002", "username": "bob-queens-bot", "bot": True},
        }
        self.channels: dict[str, list[dict]] = {}
        self.known_channels: set[str] = {
            "123456789012345678",
            "987654321098765432",
            "223456789012345678",
        }
        self.threads: dict[str, dict] = {}
        self.pins: dict[str, list[str]] = {}
        self.uploads: list[tuple[str, bytes]] = []
        self.payloads: list[dict] = []
        self._ms_base = 1797400000000 - 1420070400000
        self._seq = 0
        self.rate_limit_once = False
        self.fail_get_502_once = False
        self.forbid_pins = False
        self.forbid_threads = False
        self.forbid_thread_post_tokens: set[str] = set()
        self.fail_thread_create_500_once = False
        self.lock = threading.Lock()

    def alloc_id(self) -> str:
        with self.lock:
            self._seq += 1
            # Realistic time-shaped Discord snowflake spaced 1s apart (ms << 22)
            ms = self._ms_base + self._seq * 1000
            return str((ms << 22) + (self._seq & 0xFFF))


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

    def _auth_bot(self) -> dict | None:
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bot "):
            self._send_json(401, {"message": "401: Unauthorized"})
            return None
        bot = self.state.bots.get(auth[4:])
        if bot is None:
            self._send_json(401, {"message": "401: Unauthorized"})
            return None
        return bot

    def _read_body_payload(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length)
        ctype = self.headers.get("Content-Type") or ""
        if ctype.startswith("multipart/form-data"):
            payload, files = _extract_multipart_parts(raw, ctype)
            with self.state.lock:
                self.state.uploads.extend(files)
                self.state.payloads.append(payload)
            return payload
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        with self.state.lock:
            self.state.payloads.append(payload)
        return payload

    def do_GET(self) -> None:
        bot = self._auth_bot()
        if bot is None:
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/users/@me":
            self._send_json(200, bot)
            return
        parts = parsed.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "channels" and parts[2] == "pins":
            cid = parts[1]
            with self.state.lock:
                pin_ids = set(self.state.pins.get(cid, []))
                pinned = [m for m in self.state.channels.get(cid, []) if m["id"] in pin_ids]
            self._send_json(200, list(reversed(pinned)))
            return
        if len(parts) == 3 and parts[0] == "channels" and parts[2] == "messages":
            cid = parts[1]
            with self.state.lock:
                if self.state.fail_get_502_once:
                    self.state.fail_get_502_once = False
                    self._send_json(502, {"message": "Bad Gateway"})
                    return
                if cid not in self.state.known_channels and cid not in self.state.threads:
                    self._send_json(404, {"code": 10003, "message": "Unknown Channel"})
                    return
                msgs = list(self.state.channels.get(cid, []))
            qs = urllib.parse.parse_qs(parsed.query)
            after = int(qs["after"][0]) if "after" in qs else 0
            before = int(qs["before"][0]) if "before" in qs else 0
            limit = int(qs["limit"][0]) if "limit" in qs else 100
            if after > 0:
                # Discord `after` returns the oldest `limit` messages strictly after `after`, newest-first
                newer = [m for m in msgs if int(m["id"]) > after][:limit]
                self._send_json(200, list(reversed(newer)))
            elif before > 0:
                older = [m for m in msgs if int(m["id"]) < before]
                self._send_json(200, list(reversed(older))[:limit])
            else:
                self._send_json(200, list(reversed(msgs))[:limit])
            return
        self._send_json(404, {"message": "Not Found"})

    def do_PUT(self) -> None:
        bot = self._auth_bot()
        if bot is None:
            return
        parts = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "channels" and parts[2] == "pins":
            with self.state.lock:
                if self.state.forbid_pins:
                    self._send_json(403, {"message": "Missing Permissions"})
                    return
                cid, mid = parts[1], parts[3]
                pins = self.state.pins.setdefault(cid, [])
                if mid not in pins:
                    pins.append(mid)
            self.send_response(204)
            self.end_headers()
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
        if len(parts) == 5 and parts[0] == "channels" and parts[2] == "messages" and parts[4] == "threads":
            cid, mid = parts[1], parts[3]
            payload = self._read_body_payload()
            with self.state.lock:
                if self.state.fail_thread_create_500_once:
                    self.state.fail_thread_create_500_once = False
                    self._send_json(500, {"message": "Internal Server Error"})
                    return
                if self.state.forbid_threads:
                    self._send_json(403, {"message": "Missing Permissions"})
                    return
                starter = next((m for m in self.state.channels.get(cid, []) if m["id"] == mid), None)
                if starter is None:
                    self._send_json(404, {"message": "Unknown Message"})
                    return
                thread_obj = {
                    "id": mid,
                    "parent_id": cid,
                    "name": payload.get("name") or "room",
                    "archived": False,
                    "locked": False,
                    "message_count": 0,
                    "last_message_id": None,
                }
                self.state.threads[mid] = thread_obj
                self.state.channels.setdefault(mid, [])
                starter["thread"] = thread_obj
            self._send_json(201, thread_obj)
            return
        if len(parts) == 3 and parts[0] == "channels" and parts[2] == "messages":
            cid = parts[1]
            payload = self._read_body_payload()
            tok = (self.headers.get("Authorization") or "")[4:]
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
            new_id = self.state.alloc_id()
            with self.state.lock:
                if cid not in self.state.known_channels and cid not in self.state.threads:
                    self._send_json(404, {"code": 10003, "message": "Unknown Channel"})
                    return
                thread_obj = self.state.threads.get(cid)
                if thread_obj is not None and tok in self.state.forbid_thread_post_tokens:
                    self._send_json(403, {"code": 50013, "message": "Missing Permissions"})
                    return
                if thread_obj is not None and thread_obj.get("archived"):
                    self._send_json(400, {"code": 50083, "message": "Thread is archived"})
                    return
                msg = {
                    "id": new_id,
                    "channel_id": cid,
                    "author": dict(bot),
                    "embeds": payload.get("embeds") or [],
                    "timestamp": now_iso,
                    "edited_timestamp": None,
                }
                self.state.channels.setdefault(cid, []).append(msg)
                if thread_obj is not None:
                    thread_obj["message_count"] += 1
                    thread_obj["last_message_id"] = msg["id"]
            self._send_json(200, msg)
            return
        self._send_json(404, {"message": "Not Found"})

    def do_PATCH(self) -> None:
        bot = self._auth_bot()
        if bot is None:
            return
        parts = urllib.parse.urlsplit(self.path).path.strip("/").split("/")
        if len(parts) == 2 and parts[0] == "channels":
            tid = parts[1]
            payload = self._read_body_payload()
            with self.state.lock:
                thread_obj = self.state.threads.get(tid)
                if thread_obj is None:
                    self._send_json(404, {"message": "Unknown Channel"})
                    return
                if "archived" in payload:
                    if thread_obj.get("locked"):
                        self._send_json(403, {"message": "Thread is locked"})
                        return
                    thread_obj["archived"] = bool(payload["archived"])
            self._send_json(200, thread_obj)
            return
        if len(parts) == 4 and parts[0] == "channels" and parts[2] == "messages":
            cid, mid = parts[1], parts[3]
            payload = self._read_body_payload()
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
                        if mid in self.state.pins.get(cid, []):
                            self.state.pins[cid].remove(mid)
                        self.send_response(204)
                        self.end_headers()
                        return
            self._send_json(404, {"message": "Unknown Message"})
            return
        self._send_json(404, {"message": "Not Found"})


class TestQueensDiscord(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_env = {k: os.environ.get(k) for k in ("THEBEES_AGENT", "SWARM_AGENT", "QUEENS_STATE", "QUEENS_TOKEN", "QUEENS_URL")}
        for k in ("THEBEES_AGENT", "SWARM_AGENT", "QUEENS_TOKEN", "QUEENS_URL"):
            os.environ.pop(k, None)
        os.environ["QUEENS_STATE"] = os.path.join(self._tmp.name, "queens.json")
        self.state = _MockDiscordState()
        handler = type("Handler", (_MockDiscordHandler,), {"state": self.state})
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.api_base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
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
        self._tmp.cleanup()

    def _run_queens_cli(self, argv: list[str], *, token: str = "tok-alice", sse_timeout: float = 0.05) -> tuple[int, str, str]:
        orig_cls = queens_discord.DiscordClient

        def factory(url, **kw):
            kw.setdefault("api_base", self.api_base)
            kw.setdefault("sse_timeout", sse_timeout)
            return orig_cls(url, **kw)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"QUEENS_TOKEN": token}, clear=False), mock.patch.object(
            queens_discord, "DiscordClient", side_effect=factory
        ), mock.patch.object(queens, "_load_queens_config", return_value={}), mock.patch(
            "sys.stdout", out
        ), mock.patch("sys.stderr", err):
            rc = cli.main(["queens", *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_parse_discord_url_api_base_tls_and_config_integration(self) -> None:
        ok = queens_discord.parse_discord_url(
            "discord://123456789012345678?presence=987654321098765432&ttl=600&poll=2.5"
        )
        self.assertEqual(ok["channel_id"], "123456789012345678")
        self.assertEqual(ok["presence_channel_id"], "987654321098765432")
        self.assertEqual(ok["ttl"], 600)
        self.assertEqual(ok["poll"], 2.5)
        self.assertTrue(ok["threads"])
        flat = queens_discord.parse_discord_url("discord://123456789012345678?threads=0")
        self.assertFalse(flat["threads"])
        self.assertEqual(flat["url"], "discord://123456789012345678?threads=0")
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
            "discord://123456789012345678?threads=2",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    config.validate_queens_url(bad)

        with self.assertRaises(queens.QueensError) as ctx:
            queens_discord.DiscordClient("discord://123456789012345678", token="")
        self.assertEqual(ctx.exception.code, 2)

        # Non-loopback cleartext http:// api_base must fail closed
        with self.assertRaises(queens.QueensError) as ctx2:
            queens_discord.DiscordClient(
                "discord://123456789012345678", token="tok-alice", api_base="http://evil.example/api"
            )
        self.assertEqual(ctx2.exception.code, 2)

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

    def test_cli_and_board_end_to_end_with_snowflakes_and_reconnect(self) -> None:
        chan = "123456789012345678"
        url = f"discord://{chan}?ttl=120&poll=1"

        rc, out, err = self._run_queens_cli([
            "join", "--hub", url, "--id", "alice:api", "--repo", "org/app",
            "--env", "staging", "--branch", "feat/a", "--summary", "running tests", "--json",
        ])
        self.assertEqual(rc, 0, err)
        joined = json.loads(out)
        self.assertEqual(joined["owner"], "alice-queens-bot#100000000000000001")
        self.assertEqual(joined["rooms"], ["repo:org/app"])
        self.assertEqual(len(self.state.pins.get(chan, set())), 0)
        self.assertEqual(self.state.payloads[-1]["allowed_mentions"], {"parse": []})

        # `queens status` updates the pinned presence card in place with a fresh PNG upload
        rc, out, err = self._run_queens_cli(["status", "--hub", url, "--id", "alice:api", "tests green", "--state", "waiting"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.state.channels[chan]), 1)
        self.assertEqual(len(self.state.uploads), 2)

        # Send 5 messages through real `queens send` (verifies `ts` contract + 429 retry)
        self.state.rate_limit_once = True
        sent_ids = []
        for i in range(5):
            rc, out, err = self._run_queens_cli([
                "send", "--hub", url, "--room", "repo:org/app", "--id", "alice:api",
                "--to", "bob:ui", "--kind", "handoff", "--topic", "deploy", "--ref", f"n={i}",
                "--json", f"msg-{i}",
            ])
            self.assertEqual(rc, 0, err)
            rec = json.loads(out)
            self.assertTrue(rec["ts"])
            self.assertEqual(rec["owner"], "alice-queens-bot#100000000000000001")
            sent_ids.append(rec["id"])

        # `queens rooms` reports exact queens/messages counts (not 0)
        rc, out, err = self._run_queens_cli(["rooms", "--hub", url, "--json"])
        self.assertEqual(rc, 0, err)
        rooms = json.loads(out)["rooms"]
        self.assertEqual(rooms[0]["room"], "repo:org/app")
        self.assertEqual(rooms[0]["queens"], 1)
        self.assertEqual(rooms[0]["messages"], 5)

        # `queens_board` snapshot & preview with sparse snowflakes return ALL 5 posts (not 1)
        bob_client = queens_discord.DiscordClient(url, token="tok-bob", api_base=self.api_base, sse_timeout=0.05)
        snap = queens_board.fetch_room_snapshot(bob_client, "repo:org/app", limit=50)
        self.assertEqual([p.body for p in snap.posts], [f"msg-{i}" for i in range(5)])
        preview = queens_board.fetch_room_preview(bob_client, "repo:org/app", limit=12, last_id=sent_ids[-1])
        self.assertEqual([p.body for p in preview["posts"]], [f"msg-{i}" for i in range(5)])
        hub_snap = queens_board.fetch_hub_snapshot(bob_client)
        self.assertEqual(hub_snap.rooms[0]["queens"], 1)
        self.assertEqual(hub_snap.rooms[0]["messages"], 5)

        # `queens tail` honors --to filter and --limit newest-first slicing
        rc, out, err = self._run_queens_cli([
            "tail", "--hub", url, "--room", "repo:org/app", "--to", "carol:x", "--json",
        ], token="tok-bob")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["messages"], [])

        rc, out, err = self._run_queens_cli([
            "tail", "--hub", url, "--room", "repo:org/app", "--to", "bob:ui", "--limit", "2", "--json",
        ], token="tok-bob")
        self.assertEqual(rc, 0, err)
        self.assertEqual([m["body"] for m in json.loads(out)["messages"]], ["msg-3", "msg-4"])

        # Continuous `queens watch` reconnects on a transient 502 instead of exiting
        self.state.fail_get_502_once = True
        sleep_calls = [0]

        def fake_sleep(_sec):
            sleep_calls[0] += 1
            if sleep_calls[0] >= 2:
                raise KeyboardInterrupt

        with mock.patch.object(queens.time, "sleep", side_effect=fake_sleep):
            rc, out, err = self._run_queens_cli([
                "watch", "--hub", url, "--room", "repo:org/app", "--to", "bob:ui", "--json",
            ], token="tok-bob")
        self.assertEqual(rc, 0, err)
        self.assertIn("reconnecting", err)
        self.assertIn("msg-4", out)

        # `queens leave` removes alice's card and cleans up local state
        rc, out, err = self._run_queens_cli(["leave", "--hub", url, "--id", "alice:api"])
        self.assertEqual(rc, 0, err)
        rc, out, err = self._run_queens_cli(["who", "--hub", url, "--json"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["queens"], [])

    def test_pagination_past_100_non_matching_messages_and_single_channel_pin_durability(self) -> None:
        chan = "123456789012345678"
        url = f"discord://{chan}?ttl=300&poll=1&pin=1&threads=0"
        alice = queens_discord.DiscordClient(url, token="tok-alice", api_base=self.api_base, sse_timeout=0.05)

        alice.call("PUT", "/v1/queens/alice:api", {
            "repos": ["org/app"], "summary": "holding staging", "status": "working",
        })
        first = alice.call("POST", "/v1/rooms/repo:org/app/messages", {
            "from": "alice:api", "to": ["bob:ui"], "kind": "fyi", "body": "first-a",
        })
        # Flood 110 messages in another room so the presence card and `first` scroll past 100 messages
        for i in range(110):
            alice.call("POST", "/v1/rooms/repo:other/noise/messages", {
                "from": "alice:api", "to": [], "kind": "fyi", "body": f"noise-{i}",
            })
        second = alice.call("POST", "/v1/rooms/repo:org/app/messages", {
            "from": "alice:api", "to": ["bob:ui"], "kind": "fyi", "body": "second-a",
        })

        # Single-channel pinned presence card is still visible in `who` past 110 messages
        who = alice.call("GET", "/v1/queens")["queens"]
        self.assertEqual([q["queen_id"] for q in who], ["alice:api"])

        # Fresh client instance (empty in-memory cache) finds the pinned card and PATCHes in place
        fresh_alice = queens_discord.DiscordClient(url, token="tok-alice", api_base=self.api_base, sse_timeout=0.05)
        before_count = len(self.state.channels[chan])
        fresh_alice.call("PUT", "/v1/queens/alice:api", {
            "repos": ["org/app"], "summary": "still here", "status": "waiting",
        })
        self.assertEqual(len(self.state.channels[chan]), before_count)

        # `events()` pages forward across all 110 noise messages and delivers `second-a`
        bob = queens_discord.DiscordClient(url, token="tok-bob", api_base=self.api_base, sse_timeout=0.05)
        streamed = list(bob.events("repo:org/app", after=first["id"], to="bob:ui"))
        self.assertEqual([m["id"] for m in streamed], [second["id"]])

        burst_cursor = second["id"]
        now_iso = queens_discord._now_iso()
        burst_ids = []
        for i in range(150):
            emb, _, _ = queens_discord._build_message_embed(
                "repo:org/burst", "alice:api", "100000000000000001", "fyi", [], [], "", {}, f"burst-{i}",
            )
            mid = self.state.alloc_id()
            burst_ids.append(int(mid))
            self.state.channels[chan].append({
                "id": mid, "channel_id": chan, "author": dict(self.state.bots["tok-alice"]),
                "embeds": [emb], "timestamp": now_iso, "edited_timestamp": None,
            })
        bob_fast = queens_discord.DiscordClient(url, token="tok-bob", api_base=self.api_base, sse_timeout=0.3)
        bob_fast.poll_interval = 0.01
        got_burst = []
        for msg in bob_fast.events("repo:org/burst", after=burst_cursor):
            got_burst.append(msg["id"])
            if len(got_burst) >= 150:
                break
        self.assertEqual(got_burst, burst_ids)

        gap_cursor = burst_ids[-1]
        for i in range(2150):
            emb, _, _ = queens_discord._build_message_embed(
                "repo:other/flood", "alice:api", "100000000000000001", "fyi", [], [], "", {}, f"flood-{i}",
            )
            self.state.channels[chan].append({
                "id": self.state.alloc_id(), "channel_id": chan, "author": dict(self.state.bots["tok-alice"]),
                "embeds": [emb], "timestamp": now_iso, "edited_timestamp": None,
            })
        tail_msg = alice.call("POST", "/v1/rooms/repo:org/burst/messages", {
            "from": "alice:api", "kind": "fyi", "body": "after-2150-gap",
        })
        snap1 = queens_board.fetch_room_snapshot(bob, "repo:org/burst", after=gap_cursor, limit=50)
        self.assertEqual(snap1.posts, [])
        self.assertGreater(snap1.last_id, gap_cursor)
        snap2 = queens_board.fetch_room_snapshot(bob, "repo:org/burst", after=snap1.last_id, limit=50)
        self.assertEqual([p.msg_id for p in snap2.posts], [tail_msg["id"]])

        self.state.forbid_pins = True
        self.state.pins[chan] = []
        warn_err = io.StringIO()
        with mock.patch("sys.stderr", warn_err):
            alice2 = queens_discord.DiscordClient(url, token="tok-alice", api_base=self.api_base)
            alice2.call("PUT", "/v1/queens/alice:nopin", {"repos": ["org/app"], "summary": "v1", "status": "working"})
            self.assertIn("could not pin presence card", warn_err.getvalue())
            old_card_id = alice2._presence_msg_ids["alice:nopin"]
            for i in range(105):
                emb, _, _ = queens_discord._build_message_embed(
                    "repo:other/scroll", "alice:api", "100000000000000001", "fyi", [], [], "", {}, f"s-{i}",
                )
                self.state.channels[chan].append({
                    "id": self.state.alloc_id(), "channel_id": chan, "author": dict(self.state.bots["tok-alice"]),
                    "embeds": [emb], "timestamp": now_iso, "edited_timestamp": None,
                })
            # Foreign shadow card while Alice's card scrolled off must NOT 403 Alice's heartbeat or send
            bob.call("PUT", "/v1/queens/alice:nopin", {"repos": ["org/app"], "summary": "shadow", "status": "done"})
            alice2.call("PUT", "/v1/queens/alice:nopin", {"repos": ["org/app"], "summary": "v2", "status": "working"})
            alice2.call("POST", "/v1/rooms/repo:org/app/messages", {"from": "alice:nopin", "kind": "fyi", "body": "still-ok"})
            self.assertNotIn(old_card_id, [m["id"] for m in self.state.channels[chan]])
            who_ids = [q["queen_id"] for q in alice2.call("GET", "/v1/queens")["queens"]]
            self.assertIn("alice:nopin@0001", who_ids)
            self.assertIn("alice:nopin@0002", who_ids)

    def test_security_ownership_webhooks_tampering_validation_and_refresh(self) -> None:
        chan = "123456789012345678"
        pres = "987654321098765432"
        url = f"discord://{chan}?presence={pres}&ttl=120&poll=1"

        alice = queens_discord.DiscordClient(url, token="tok-alice", api_base=self.api_base)
        bob = queens_discord.DiscordClient(url, token="tok-bob", api_base=self.api_base)

        alice.call("PUT", "/v1/queens/alice:api", {
            "repos": ["org/app"], "env": "staging", "summary": "mine", "touching": ["a.py"], "status": "working",
        })

        # Cross-bot DELETE fails closed with 403; missing queen returns 404
        with self.assertRaises(queens.QueensError) as c_del:
            bob.call("DELETE", "/v1/queens/alice:api")
        self.assertEqual(c_del.exception.status, 403)

        with self.assertRaises(queens.QueensError) as c_404:
            alice.call("DELETE", "/v1/queens/alice:missing")
        self.assertEqual(c_404.exception.status, 404)

        # Backdated PATCH of an earlier Bob card disambiguates BOTH on who & board (never replaces Alice)
        bob_embed, _, _, _ = queens_discord._build_presence_embed(
            "alice:api", "100000000000000002", {"repos": ["org/app"], "status": "done", "summary": "forged"}
        )
        now_iso = queens_discord._now_iso()
        old_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        self.state.channels[pres].append({
            "id": self.state.alloc_id(),
            "author": dict(self.state.bots["tok-bob"]),
            "embeds": [bob_embed],
            "timestamp": old_iso,
            "edited_timestamp": now_iso,
        })
        # Tampered presence card (valid v2 footer, wrong fp8) must be dropped by fp check
        bad_pres_embed = {**bob_embed, "footer": {"text": "thebees queen · fp:00000000"}}
        self.state.channels[pres].append({
            "id": self.state.alloc_id(),
            "author": dict(self.state.bots["tok-bob"]),
            "embeds": [bad_pres_embed],
            "timestamp": now_iso,
            "edited_timestamp": now_iso,
        })
        who = alice.call("GET", "/v1/queens")["queens"]
        self.assertEqual({q["queen_id"] for q in who}, {"alice:api@0001", "alice:api@0002"})
        st = queens_board.QueensBoardState("repo:org/app", url)
        st.apply(queens_board.RoomSnapshot(room="repo:org/app", queens=who, all_queens=who))
        self.assertEqual(st.queens["alice:api@0001"]["summary"], "mine")
        self.assertEqual(st.queens["alice:api@0002"]["summary"], "forged")
        alice.call("PUT", "/v1/queens/alice:api", {"repos": ["org/app"], "env": "staging", "summary": "still mine", "status": "working"})
        self.assertEqual(self.state.payloads[-1]["attachments"][0]["id"], 0)

        good = alice.call("POST", "/v1/rooms/repo:org/app/messages", {
            "from": "alice:api", "kind": "fyi", "body": "clean\r\nline2",
        })
        self.assertEqual(good["body"], "clean\nline2")
        app_tid = next(iter(self.state.threads))
        orig_msg = dict(self.state.channels[app_tid][-1])
        wh_msg = {**orig_msg, "id": self.state.alloc_id(), "webhook_id": "999999999999999999"}
        human_msg = {**orig_msg, "id": self.state.alloc_id(), "author": {**orig_msg["author"], "bot": False}}
        tampered = {
            **orig_msg,
            "id": self.state.alloc_id(),
            "embeds": [{**orig_msg["embeds"][0], "description": "TAMPERED"}],
        }
        self.state.channels[app_tid].extend([wh_msg, human_msg, tampered])
        forged_tid = self.state.alloc_id()
        forged_thread = {"id": forged_tid, "parent_id": chan, "name": "repo:org/app", "archived": False}
        self.state.threads[forged_tid] = forged_thread
        self.state.channels[forged_tid] = [{**orig_msg, "id": self.state.alloc_id(), "channel_id": forged_tid}]
        bad_starter = {
            "id": forged_tid,
            "author": dict(self.state.bots["tok-bob"]),
            "embeds": [{"footer": {"text": "thebees room · repo:org/app · fp:00000000"}, "description": "forged"}],
            "thread": forged_thread,
            "timestamp": now_iso,
        }
        self.state.channels[chan].append(bad_starter)
        msgs = bob.call("GET", "/v1/rooms/repo:org/app/messages")["messages"]
        self.assertEqual([m["id"] for m in msgs], [good["id"]])

        dup_embed, _, _, _ = queens_discord._build_presence_embed(
            "alice:api", "100000000000000001", {"repos": ["org/app"], "summary": "dup", "status": "working"}
        )
        self.state.channels[pres].append({
            "id": self.state.alloc_id(), "author": dict(self.state.bots["tok-alice"]),
            "embeds": [dup_embed], "timestamp": now_iso, "edited_timestamp": now_iso,
        })
        alice.call("DELETE", "/v1/queens/alice:api")
        self.assertEqual([q for q in alice.call("GET", "/v1/queens")["queens"] if q["owner"].startswith("alice-")], [])
        msgs_after_leave = bob.call("GET", "/v1/rooms/repo:org/app/messages")["messages"]
        self.assertEqual([m["id"] for m in msgs_after_leave], [good["id"]])
        self.assertEqual(msgs_after_leave[0]["owner"], "alice-queens-bot#100000000000000001")

        # Egress rejects control chars, bare \r, \t in metadata, Unicode tag smuggling, bad rooms, and >6000 combined embed
        for bad_payload in (
            {"from": "alice:api", "kind": "fyi", "body": "hi \U000e0049hidden"},
            {"from": "alice:api", "kind": "fyi", "body": "hi \x1b]52;c;abc\x07"},
            {"from": "alice:api", "kind": "fyi", "body": "ok\rFAKE"},
            {"from": "alice:api", "kind": "fyi", "topic": "bad\ttopic", "body": "ok"},
            {"from": "alice:api", "kind": "fyi", "body": "x" * 4001},
            {"from": "alice:api", "kind": "fyi", "body": "x" * 3990, "refs": {f"k{i}": "v" * 40 for i in range(25)}, "to": [f"u:q{i}" for i in range(40)]},
        ):
            with self.assertRaises(queens.QueensError) as ctx:
                alice.call("POST", "/v1/rooms/repo:org/app/messages", bad_payload)
            self.assertEqual(ctx.exception.code, 2)

        with self.assertRaises(queens.QueensError) as bad_room:
            alice.call("POST", "/v1/rooms/repo:org/..%2Fevil/messages", {"from": "alice:api", "kind": "fyi", "body": "ok"})
        self.assertEqual(bad_room.exception.code, 2)

        alice.call("PUT", "/v1/queens/alice:solo", {"repos": ["org/app"], "summary": "ok", "status": "working"})
        alice.call("POST", "/v1/rooms/repo:org/app/messages", {
            "from": "alice:solo", "kind": "fyi", "refs": {"note": "a` [link](https://x) `b"}, "body": "safe",
        })
        refs_field = self.state.channels[app_tid][-1]["embeds"][0]["fields"][-1]["value"]
        self.assertIn("`` a` [link](https://x) `b ``", refs_field)
        fetched = bob.call("GET", "/v1/rooms/repo:org/app/messages")["messages"]
        self.assertEqual(fetched[-1]["refs"]["note"], "a` [link](https://x) `b")

        # Direct PATCH 404 (card deleted between scan and PATCH) falls back to POST creating a fresh card
        orig_scan = alice._scan_presence

        def scan_then_delete(*, own_bot_id=""):
            res = orig_scan(own_bot_id=own_bot_id)
            self.state.channels[pres].clear()
            return res

        with mock.patch.object(alice, "_scan_presence", side_effect=scan_then_delete):
            alice.call("PUT", "/v1/queens/alice:solo", {"repos": ["org/app"], "summary": "recreated", "status": "working"})
        self.assertEqual(len(self.state.channels[pres]), 1)

        # 401 refresh rotates token and clears cached bot identity
        refreshed = queens_discord.DiscordClient(
            url, token="tok-stale", token_refresher=lambda: "tok-alice-fresh", api_base=self.api_base,
        )
        res = refreshed.call("GET", "/v1/queens")
        self.assertEqual(len(res["queens"]), 1)
        self.assertEqual(refreshed.token, "tok-alice-fresh")

        # Lazy TTL hides stale presence cards
        stale_iso = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
        self.state.channels[pres][0]["timestamp"] = stale_iso
        self.state.channels[pres][0]["edited_timestamp"] = stale_iso
        self.assertEqual(alice.call("GET", "/v1/queens")["queens"], [])

    def test_build_client_routes_discord_url_to_discord_client(self) -> None:
        args = queens.argparse.Namespace(hub="discord://123456789012345678", cert="", key="", ca="")
        with mock.patch.dict(os.environ, {"QUEENS_TOKEN": "tok-alice"}, clear=False):
            client = queens._build_client(args, {})
        self.assertIsInstance(client, queens_discord.DiscordClient)
        self.assertEqual(client.channel_id, "123456789012345678")


    def test_v2_clean_embeds_table_formatting_and_v1_compat(self) -> None:
        chan = "123456789012345678"
        url = f"discord://{chan}?ttl=300&poll=1"
        alice = queens_discord.DiscordClient(url, token="tok-alice", api_base=self.api_base)

        # Clean v2 presence embed: no raw JSON in footer, no thumbnail, compact author icon_url, no auto-pin
        alice.call("PUT", "/v1/queens/alice:api", {
            "repos": ["org/app"], "branch": "feat/clean", "env": "staging",
            "harness": "agy", "model": "gemini-4-neon", "touching": ["src/a.py", "src/b.py"],
            "summary": "collecting traces", "status": "working",
        })
        self.assertEqual(len(self.state.pins.get(chan, set())), 0)
        pres_embed = self.state.channels[chan][-1]["embeds"][0]
        self.assertNotIn("{", pres_embed["footer"]["text"])
        self.assertTrue(pres_embed["footer"]["text"].startswith("thebees queen · fp:"))
        self.assertNotIn("thumbnail", pres_embed)
        self.assertTrue(pres_embed["author"]["icon_url"].startswith("attachment://fp-"))
        who = alice.call("GET", "/v1/queens")["queens"]
        self.assertEqual(len(who), 1)
        self.assertEqual(who[0]["branch"], "feat/clean")
        self.assertEqual(who[0]["env"], "staging")
        self.assertEqual(who[0]["harness"], "agy")
        self.assertEqual(who[0]["model"], "gemini-4-neon")
        self.assertEqual(who[0]["touching"], ["src/a.py", "src/b.py"])

        # Narrow GFM table becomes aligned monospace code block; wide benchmark table becomes scannable bold rows
        narrow_md = "Results:\n| Arm | tok/s |\n|---|---|\n| base | 130.2 |\n| opt | 184.5 |"
        wide_md = (
            "Probe:\n"
            "| Arm | code tok/s (avg_acc) | prose tok/s (avg_acc) | agent tok/s (avg_acc) | Verdict |\n"
            "|---|---|---|---|---|\n"
            "| baseline_clean | 130.2 (2.56, 79.3%) | 110.5 (1.81, 64.0%) | 109.4 (1.78, 70.1%) | baseline |\n"
        )
        m_narrow = alice.call("POST", "/v1/rooms/mlx-sushi/messages", {
            "from": "alice:api", "kind": "fyi", "topic": "narrow", "refs": {"sha": "abc1234", "note": "k:v"}, "body": narrow_md,
        })
        m_wide = alice.call("POST", "/v1/rooms/mlx-sushi/messages", {
            "from": "alice:api", "kind": "fyi", "topic": "wide", "body": wide_md,
        })
        self.assertIn("```\nArm   tok/s", m_narrow["body"])
        self.assertIn("**baseline_clean** — `baseline`", m_wide["body"])
        thread_id = next(iter(self.state.threads))
        msg_embed = self.state.channels[thread_id][-1]["embeds"][0]
        self.assertNotIn("{", msg_embed["footer"]["text"])
        self.assertEqual(msg_embed["author"]["name"], "alice:api")
        self.assertEqual(msg_embed["title"], "wide")
        self.assertNotIn("thumbnail", msg_embed)

        starter_msg = next(m for m in self.state.channels[chan] if m["id"] == thread_id)
        starter_embed = starter_msg["embeds"][0]
        self.assertEqual(starter_embed["author"]["name"], "🧵 mlx-sushi")
        self.assertEqual(starter_embed["title"], "wide")
        self.assertIn("**baseline_clean** — `baseline`", starter_embed["description"])

        v1_body = "legacy v1 message"
        v1_meta = {"r": "mlx-sushi", "f": "alice:api", "k": "fyi", "to": [], "cc": [], "tp": "old", "rf": {}}
        v1_fp8 = queens_discord.canonical_fingerprint("msg", {**v1_meta, "a": "100000000000000001", "b": v1_body})[:8]
        v1_footer = f"{queens_discord.ENVELOPE_PREFIX}msg|{v1_fp8}|{json.dumps(v1_meta, sort_keys=True, separators=(',', ':'))}"
        self.state.channels[chan].append({
            "id": self.state.alloc_id(),
            "author": dict(self.state.bots["tok-alice"]),
            "embeds": [{"description": v1_body, "footer": {"text": v1_footer}}],
            "timestamp": queens_discord._now_iso(),
        })
        msgs = alice.call("GET", "/v1/rooms/mlx-sushi/messages")["messages"]
        self.assertEqual([m["topic"] for m in msgs], ["narrow", "wide", "old"])
        self.assertEqual(msgs[0]["refs"], {"sha": "abc1234", "note": "k:v"})
        self.assertEqual(msgs[2]["body"], v1_body)

    def test_room_threads_multibot_unarchive_and_403_fallback(self) -> None:
        chan = "123456789012345678"
        url = f"discord://{chan}?ttl=300&poll=1"
        alice = queens_discord.DiscordClient(url, token="tok-alice", api_base=self.api_base)
        bob = queens_discord.DiscordClient(url, token="tok-bob", api_base=self.api_base)

        m1 = alice.call("POST", "/v1/rooms/task-a/messages", {
            "from": "alice:api", "kind": "fyi", "topic": "step-1", "body": "initial baseline",
        })
        self.assertEqual(len(self.state.channels[chan]), 1)
        self.assertEqual(len(self.state.threads), 1)
        tid = next(iter(self.state.threads))
        self.assertEqual(len(self.state.channels[tid]), 1)

        m2 = bob.call("POST", "/v1/rooms/task-a/messages", {
            "from": "bob:ui", "to": ["alice:api"], "kind": "handoff", "topic": "step-2", "body": "bob reply in thread",
        })
        self.assertEqual(len(self.state.channels[chan]), 1)
        self.assertEqual(len(self.state.channels[tid]), 2)

        self.state.threads[tid]["archived"] = True
        m3 = alice.call("POST", "/v1/rooms/task-a/messages", {
            "from": "alice:api", "kind": "fyi", "topic": "step-3", "body": "after unarchive",
        })
        self.assertFalse(self.state.threads[tid]["archived"])
        self.assertEqual(len(self.state.channels[tid]), 3)
        starter_embed = self.state.channels[chan][0]["embeds"][0]
        self.assertEqual(starter_embed["title"], "step-3")
        self.assertEqual(starter_embed["description"], "after unarchive")

        tail_bob = bob.call("GET", "/v1/rooms/task-a/messages")["messages"]
        self.assertEqual([m["id"] for m in tail_bob], [m1["id"], m2["id"], m3["id"]])
        rooms = bob.call("GET", "/v1/rooms")["rooms"]
        self.assertEqual(rooms[0]["room"], "task-a")
        self.assertEqual(rooms[0]["messages"], 3)

        chan2 = "223456789012345678"
        self.state.forbid_threads = True
        alice_no_perm = queens_discord.DiscordClient(f"discord://{chan2}?ttl=300&poll=1", token="tok-alice", api_base=self.api_base)
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            flat_m = alice_no_perm.call("POST", "/v1/rooms/task-b/messages", {
                "from": "alice:api", "kind": "fyi", "body": "flat fallback",
            })
            flat_m2 = alice_no_perm.call("POST", "/v1/rooms/task-c/messages", {
                "from": "alice:api", "kind": "fyi", "body": "second flat",
            })
        self.assertIn("falling back to flat channel", err_buf.getvalue())
        self.assertEqual(len(self.state.channels[chan2]), 2)
        self.assertTrue(alice_no_perm.use_threads)
        self.assertFalse(alice_no_perm._can_create_threads)
        self.assertEqual(
            [m["id"] for m in alice_no_perm.call("GET", "/v1/rooms/task-b/messages")["messages"]],
            [flat_m["id"]],
        )
        self.assertEqual(
            [m["id"] for m in alice_no_perm.call("GET", "/v1/rooms/task-c/messages")["messages"]],
            [flat_m2["id"]],
        )

    def test_room_threads_resilience_cursors_races_and_chaos_matrix(self) -> None:
        chan = "123456789012345678"
        url = f"discord://{chan}?ttl=300&poll=1"

        def mk(tok: str) -> queens_discord.DiscordClient:
            return queens_discord.DiscordClient(url, token=tok, api_base=self.api_base, sse_timeout=0.02)

        cursor0 = int(self.state.alloc_id())
        self.state.fail_thread_create_500_once = True
        with self.assertRaises(queens.QueensError) as c500:
            mk("tok-alice").call("POST", "/v1/rooms/task-500/messages", {"from": "alice:api", "kind": "fyi", "body": "lost"})
        self.assertEqual(c500.exception.status, 500)
        self.assertEqual(len(self.state.channels.get(chan, [])), 0)
        r1 = mk("tok-alice").call("POST", "/v1/rooms/task-500/messages", {"from": "alice:api", "kind": "fyi", "body": "retry-1"})
        r2 = mk("tok-alice").call("POST", "/v1/rooms/task-500/messages", {"from": "alice:api", "kind": "fyi", "body": "retry-2"})
        reader = mk("tok-bob")
        self.assertEqual([m["body"] for m in reader.call("GET", f"/v1/rooms/task-500/messages?after={cursor0}")["messages"]], ["retry-1", "retry-2"])
        r3 = mk("tok-alice").call("POST", "/v1/rooms/task-500/messages", {"from": "alice:api", "kind": "fyi", "body": "retry-3"})
        self.assertEqual([m["body"] for m in reader.events("task-500", after=r2["id"])], ["retry-3"])
        self.assertEqual(r3["body"], "retry-3")

        tid_500 = next(iter(self.state.threads))
        self.state.channels[tid_500].append({
            "id": self.state.alloc_id(), "channel_id": tid_500,
            "author": {"id": "999", "username": "human", "bot": False},
            "content": "nice!", "embeds": [], "timestamp": queens_discord._now_iso(),
        })
        rooms_list = reader.call("GET", "/v1/rooms")["rooms"]
        self.assertEqual(next(r["messages"] for r in rooms_list if r["room"] == "task-500"), 3)

        self.state.threads.pop(tid_500)
        self.state.channels.pop(tid_500)
        writer_404 = mk("tok-alice")
        r4 = writer_404.call("POST", "/v1/rooms/task-500/messages", {"from": "alice:api", "kind": "fyi", "body": "after-delete"})
        self.assertIn(tid_500, writer_404._unwritable_threads)
        self.assertEqual([m["body"] for m in mk("tok-bob").call("GET", f"/v1/rooms/task-500/messages?after={r3['id']}")["messages"]], ["after-delete"])
        self.assertEqual(r4["body"], "after-delete")
        self.assertGreaterEqual(len(mk("tok-bob").call("GET", "/v1/rooms")["rooms"]), 1)

        self.state.forbid_thread_post_tokens.add("tok-bob")
        alice = mk("tok-alice")
        bob = mk("tok-bob")
        m1 = alice.call("POST", "/v1/rooms/task-403/messages", {"from": "alice:api", "kind": "fyi", "body": "m1"})
        tid_403 = alice._room_threads["task-403"][0]
        with mock.patch("sys.stderr", io.StringIO()):
            m2 = bob.call("POST", "/v1/rooms/task-403/messages", {"from": "bob:ui", "kind": "fyi", "body": "m2-bob-flat"})
        self.assertIn(tid_403, bob._unwritable_threads)
        self.assertEqual([m["body"] for m in alice.call("GET", f"/v1/rooms/task-403/messages?after={m1['id']}")["messages"]], ["m2-bob-flat"])
        m3 = alice.call("POST", "/v1/rooms/task-403/messages", {"from": "alice:api", "kind": "fyi", "body": "m3-alice-thread"})
        self.assertEqual([m["body"] for m in bob.call("GET", f"/v1/rooms/task-403/messages?after={m2['id']}")["messages"]], ["m3-alice-thread"])
        self.assertEqual([m["body"] for m in bob.call("GET", "/v1/rooms/task-403/messages")["messages"]], ["m1", "m2-bob-flat", "m3-alice-thread"])
        self.assertEqual(m3["body"], "m3-alice-thread")
        self.state.forbid_thread_post_tokens.discard("tok-bob")

        self.state.threads[tid_403]["archived"] = True
        self.state.threads[tid_403]["locked"] = True
        with mock.patch("sys.stderr", io.StringIO()):
            m4 = alice.call("POST", "/v1/rooms/task-403/messages", {"from": "alice:api", "kind": "fyi", "body": "after-lock"})
        self.assertIn(tid_403, alice._unwritable_threads)
        self.assertEqual([m["body"] for m in bob.call("GET", f"/v1/rooms/task-403/messages?after={m3['id']}")["messages"]], ["after-lock"])
        self.assertEqual(m4["body"], "after-lock")

        carol = mk("tok-alice")
        racer = mk("tok-bob")
        c_cursor = int(self.state.alloc_id())
        orig_scan = racer._scan_room_threads
        raced: dict[str, object] = {}

        def racing_scan(raw_parent=None):
            res = orig_scan(raw_parent)
            if not raced:
                raced["m1"] = alice.call("POST", "/v1/rooms/task-race/messages", {"from": "alice:api", "kind": "fyi", "body": "m1-alice"})
                raced["poll1"] = [m["body"] for m in carol.call("GET", f"/v1/rooms/task-race/messages?after={c_cursor}")["messages"]]
                with racer._room_lock:
                    racer._room_threads.clear()
            return res

        racer._scan_room_threads = racing_scan
        racer.call("POST", "/v1/rooms/task-race/messages", {"from": "bob:ui", "kind": "fyi", "body": "m2-bob"})
        self.assertEqual(raced["poll1"], ["m1-alice"])
        self.assertEqual(
            [m["body"] for m in carol.call("GET", f"/v1/rooms/task-race/messages?after={raced['m1']['id']}")["messages"]],
            ["m2-bob"],
        )
        fresh_bob = mk("tok-bob")
        orig_patch = fresh_bob._discord_request
        patch_paths: list[str] = []

        def spy_req(method, path, **kw):
            if method == "PATCH":
                patch_paths.append(path)
            return orig_patch(method, path, **kw)

        with mock.patch.object(fresh_bob, "_discord_request", side_effect=spy_req):
            fresh_bob.call("POST", "/v1/rooms/task-race/messages", {"from": "bob:ui", "kind": "fyi", "body": "m3-bob-converged"})
        self.assertEqual(patch_paths, [])
        alice_race_tid = alice._room_threads["task-race"][0]
        bob_race_tid = racer._room_threads["task-race"][2][-1]
        self.assertIn("m3-bob-converged", [m["embeds"][0]["description"] for m in self.state.channels[alice_race_tid]])

        fresh_bob._unwritable_threads.add(alice_race_tid)
        fresh_bob.call("POST", "/v1/rooms/task-race/messages", {"from": "bob:ui", "kind": "fyi", "body": "m4-alt-thread"})
        self.assertIn("m4-alt-thread", [m["embeds"][0]["description"] for m in self.state.channels[bob_race_tid]])

        same1, same2 = mk("tok-alice"), mk("tok-alice")
        orig_same_scan = same2._scan_room_threads
        same_raced: dict[str, object] = {}

        def same_bot_race(raw_parent=None):
            res = orig_same_scan(raw_parent)
            if not same_raced:
                same_raced["m1"] = same1.call("POST", "/v1/rooms/task-same/messages", {"from": "alice:a", "kind": "fyi", "body": "same-1"})
                with same2._room_lock:
                    same2._room_threads.pop("task-same", None)
            return res

        same2._scan_room_threads = same_bot_race
        sm2 = same2.call("POST", "/v1/rooms/task-same/messages", {"from": "alice:b", "kind": "fyi", "body": "same-2"})
        same2._scan_room_threads = orig_same_scan
        sm3 = same2.call("POST", "/v1/rooms/task-same/messages", {"from": "alice:b", "kind": "fyi", "body": "same-3"})
        same1.call("POST", "/v1/rooms/task-same/messages", {"from": "alice:a", "kind": "fyi", "body": "same-4"})
        self.assertEqual([m["body"] for m in mk("tok-bob").call("GET", "/v1/rooms/task-same/messages")["messages"]], ["same-1", "same-2", "same-3", "same-4"])
        self.assertEqual([m["body"] for m in mk("tok-bob").call("GET", f"/v1/rooms/task-same/messages?after={sm2['id']}")["messages"]], ["same-3", "same-4"])
        self.assertEqual([m["body"] for m in same2.call("GET", f"/v1/rooms/task-same/messages?after={sm3['id']}")["messages"]], ["same-4"])
        self.assertEqual([m["body"] for m in same1.call("GET", f"/v1/rooms/task-same/messages?after={sm2['id']}")["messages"]], ["same-3", "same-4"])

        mid_alice, mid_carol = mk("tok-alice"), mk("tok-bob")
        mid_cur = int(self.state.alloc_id())
        mid_carol.call("GET", f"/v1/rooms/task-mid/messages?after={mid_cur}")
        orig_mid_req = mid_alice._discord_request
        mid_seen: dict[str, object] = {}

        def mid_spy(method, path, **kw):
            if method == "POST" and path.endswith("/threads") and not mid_seen:
                mid_seen["resp"] = mid_carol.call("GET", f"/v1/rooms/task-mid/messages?after={mid_cur}")
            return orig_mid_req(method, path, **kw)

        with mock.patch.object(mid_alice, "_discord_request", side_effect=mid_spy):
            mid_alice.call("POST", "/v1/rooms/task-mid/messages", {"from": "alice:api", "kind": "fyi", "body": "mid-1"})
        mid_next = mid_seen["resp"].get("next_after", mid_cur)
        self.assertEqual(mid_seen["resp"]["messages"], [])
        self.assertGreater(mid_next, mid_cur)
        mid_alice.call("POST", "/v1/rooms/task-mid/messages", {"from": "alice:api", "kind": "fyi", "body": "mid-2"})
        mid_got = mid_carol.call("GET", f"/v1/rooms/task-mid/messages?after={mid_next}")["messages"]
        self.assertEqual([m["body"] for m in mid_got], ["mid-1", "mid-2"])

        mid0_alice, mid0_carol = mk("tok-alice"), mk("tok-bob")
        orig_mid0 = mid0_alice._discord_request
        mid0_seen: dict[str, object] = {}

        def mid0_spy(method, path, **kw):
            if method == "POST" and path.endswith("/threads") and not mid0_seen:
                mid0_seen["resp"] = mid0_carol.call("GET", "/v1/rooms/task-mid0/messages")
            return orig_mid0(method, path, **kw)

        with mock.patch.object(mid0_alice, "_discord_request", side_effect=mid0_spy):
            mid0_alice.call("POST", "/v1/rooms/task-mid0/messages", {"from": "alice:api", "kind": "fyi", "body": "m0-1"})
        mid0_next = mid0_seen["resp"].get("next_after", 0)
        self.assertEqual(mid0_seen["resp"]["messages"], [])
        self.assertGreater(mid0_next, 0)
        mid0_alice.call("POST", "/v1/rooms/task-mid0/messages", {"from": "alice:api", "kind": "fyi", "body": "m0-2"})
        mid0_got = mid0_carol.call("GET", f"/v1/rooms/task-mid0/messages?after={mid0_next}")["messages"]
        self.assertEqual([m["body"] for m in mid0_got], ["m0-1", "m0-2"])

        w_before = int(self.state.alloc_id())
        w_m1 = mk("tok-alice").call("POST", "/v1/rooms/task-502/messages", {"from": "alice:api", "kind": "fyi", "body": "after-502"})
        w_reader = mk("tok-bob")
        w_reader._me()
        orig_scan_502 = w_reader._scan_room_threads

        def fail_once_scan(raw_parent=None):
            w_reader._scan_room_threads = orig_scan_502
            raise queens.QueensError(1, "502 Bad Gateway", transient=True, status=502)

        w_reader._scan_room_threads = fail_once_scan
        with self.assertRaises(queens.QueensError):
            w_reader.call("GET", f"/v1/rooms/task-502/messages?after={w_m1['id'] - 1}")
        self.assertEqual(w_reader._parent_watermark, 0)
        w_got = w_reader.call("GET", f"/v1/rooms/task-502/messages?after={w_before}")["messages"]
        self.assertEqual([m["body"] for m in w_got], ["after-502"])

        # Starter validation: missing/mismatched thread, wrong parent_id, locked ordering, and per-room cap
        valid_emb, _, _ = queens_discord._build_room_starter_embed("task-cap", "100000000000000001", "alice:a", "fyi", "", "body", [])
        base_author = dict(self.state.bots["tok-alice"])
        s_bad_id = self.state.alloc_id()
        s_bad_parent = self.state.alloc_id()
        s_locked = self.state.alloc_id()
        s_open = [self.state.alloc_id() for _ in range(5)]
        synthetic = [
            {"id": self.state.alloc_id(), "author": base_author, "embeds": [valid_emb]},
            {"id": s_bad_id, "author": base_author, "embeds": [valid_emb], "thread": {"id": self.state.alloc_id(), "parent_id": chan}},
            {"id": s_bad_parent, "author": base_author, "embeds": [valid_emb], "thread": {"id": s_bad_parent, "parent_id": "999999999999999999"}},
            {"id": s_locked, "author": base_author, "embeds": [valid_emb], "thread": {"id": s_locked, "parent_id": chan, "locked": True}},
            *[{"id": sid, "author": base_author, "embeds": [valid_emb], "thread": {"id": sid, "parent_id": chan, "locked": False}} for sid in s_open],
        ]
        found_cap = mk("tok-bob")._collect_room_starters(synthetic)["task-cap"]
        self.assertEqual([q[0] for q in found_cap], s_open[:queens_discord.MAX_ROOM_STARTERS])
        found_lock = mk("tok-bob")._collect_room_starters([synthetic[3], synthetic[4]])["task-cap"]
        self.assertEqual([q[0] for q in found_lock], [s_open[0], s_locked])

        m_old = mk("tok-alice").call("POST", "/v1/rooms/task-deep/messages", {"from": "alice:api", "kind": "fyi", "body": "deep-1"})
        for i in range(105):
            self.state.channels[chan].append({
                "id": self.state.alloc_id(), "channel_id": chan,
                "author": {"id": "5", "username": "human", "bot": False},
                "content": f"chat {i}", "embeds": [], "timestamp": queens_discord._now_iso(),
            })
        mk("tok-bob").call("POST", "/v1/rooms/task-deep/messages", {"from": "bob:ui", "kind": "fyi", "body": "deep-2"})
        self.assertEqual([m["body"] for m in mk("tok-bob").call("GET", "/v1/rooms/task-deep/messages")["messages"]], ["deep-1", "deep-2"])
        self.assertEqual([m["body"] for m in mk("tok-bob").call("GET", f"/v1/rooms/task-deep/messages?after={m_old['id']}")["messages"]], ["deep-2"])
        rooms_deep = mk("tok-bob").call("GET", "/v1/rooms")["rooms"]
        self.assertEqual(next(r["messages"] for r in rooms_deep if r["room"] == "task-deep"), 2)

        idle_w = mk("tok-bob")
        idle_cursor = int(self.state.alloc_id())
        idle_w.call("GET", f"/v1/rooms/task-empty/messages?after={idle_cursor}")
        get_calls: list[str] = []
        orig_idle_req = idle_w._discord_request

        def spy_idle(method, path, **kw):
            if method == "GET":
                get_calls.append(path)
            return orig_idle_req(method, path, **kw)

        with mock.patch.object(idle_w, "_discord_request", side_effect=spy_idle):
            idle_w.call("GET", f"/v1/rooms/task-empty/messages?after={idle_cursor}")
        self.assertEqual(len(get_calls), 1)

        for prefix_len in range(40, 50):
            sample = "a" * prefix_len + "```\ncode line\nmore code\n```\ntrailing"
            clamped = queens_discord._clamp_preview(sample, 50)
            self.assertLessEqual(len(clamped), 50)
            self.assertEqual(clamped.count("```") % 2, 0, f"unbalanced fence for prefix_len={prefix_len}: {clamped!r}")


if __name__ == "__main__":
    unittest.main()
