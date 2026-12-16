"""Tests for interactive coordinator/session model tracking and `thebees state --model`."""
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from thebees import board, session_model, spawn, store
try:
    from tests.test_worker_e2e import ThebeesE2E, redis_up
except ModuleNotFoundError:
    from test_worker_e2e import ThebeesE2E, redis_up


class SessionModelUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        session_model.clear_cache()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        session_model.clear_cache()

    def write_jsonl(self, name, records):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec) + "\n")
        return path

    def test_normalize_claude_model_display_names_and_edge_cases(self):
        cases = [
            ("Opus 5.5", "claude-opus-5-5"),
            ("Sonnet 5.5", "claude-sonnet-5-5"),
            ("Haiku 5.5", "claude-haiku-5-5"),
            ("Fable 5.2", "claude-fable-5-2"),
            ("Opus 5.5 (1M context)", "claude-opus-5-5"),
            ("default (Opus 5.5)", "claude-opus-5-5"),
            ("claude-opus-5-5", "claude-opus-5-5"),
            ("claude-sonnet-4-6[1m]", "claude-sonnet-4-6"),
            ("claude-opus-4-6 (1M context)[1m]", "claude-opus-4-6"),
            ("claude-opus-4-6[1m] (1M context)", "claude-opus-4-6"),
            ("opus", "opus"),
            ("default", None),
            ("<synthetic>", None),
            ("", None),
            ("claude-opus\nbad", None),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(session_model.normalize_claude_model(raw), expected)

    def test_claude_transcript_prefers_latest_real_turn_or_slash_model(self):
        path = self.write_jsonl("sess-1.jsonl", [
            {"type": "assistant", "message": {"model": "claude-sonnet-5-5", "content": []}},
            {"type": "assistant", "isSidechain": True, "message": {"model": "claude-haiku-5-5", "content": []}},
            {"type": "assistant", "message": {"model": "<synthetic>", "content": []}},
        ])
        self.assertEqual(session_model.transcript_model(path, "claude"), "claude-sonnet-5-5")

        # User runs `/model` -> Opus 5.5 BEFORE the next assistant turn.
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "user",
                "message": {
                    "content": "<local-command-stdout>Set model to `Opus 5.5` for this session only</local-command-stdout>",
                },
            }) + "\n")
        self.assertEqual(session_model.transcript_model(path, "claude"), "claude-opus-5-5")

        # User switches again via `/model` -> Fable 5.2 without sending a prompt.
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "user",
                "message": {
                    "content": "<local-command-stdout>Set model to `Fable 5.2` and saved as your default for new sessions</local-command-stdout>",
                },
            }) + "\n")
        self.assertEqual(session_model.transcript_model(path, "claude"), "claude-fable-5-2")

        # Canonical assistant turn takes over once Claude responds.
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "assistant",
                "message": {"model": "claude-opus-5-5", "content": []},
            }) + "\n")
        self.assertEqual(session_model.transcript_model(path, "claude"), "claude-opus-5-5")

    def test_tail_reader_handles_large_file_and_multibyte_utf8_boundaries(self):
        path = os.path.join(self.tmp, "big.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-5-5"}}) + "\n")
            # Exceed two 64 KiB reverse chunks with multibyte UTF-8 noise after the latest model.
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5"}}) + "\n")
            filler = json.dumps({"type": "attachment", "text": "🚀" * 2000}) + "\n"
            for _ in range(25):
                f.write(filler)
        self.assertEqual(session_model.transcript_model(path, "claude"), "claude-opus-5-5")

    def test_codex_rollout_reads_latest_turn_context_model(self):
        path = self.write_jsonl("rollout-2026-t1.jsonl", [
            {"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}},
            {"type": "event_msg", "payload": {"type": "other"}},
            {"type": "turn_context", "payload": {"model": "gpt-6.2-astra"}},
        ])
        self.assertEqual(session_model.transcript_model(path, "codex"), "gpt-6.2-astra")

    def test_quoted_local_command_stdout_in_user_chat_is_ignored(self):
        path = self.write_jsonl("sess-quote.jsonl", [
            {"type": "assistant", "message": {"model": "claude-sonnet-5-5"}},
            {
                "type": "user",
                "message": {
                    "content": "Here is what I saw: <local-command-stdout>Set model to `Opus 5.5` for this session only</local-command-stdout>",
                },
            },
        ])
        self.assertEqual(session_model.transcript_model(path, "claude"), "claude-sonnet-5-5")

    def test_is_valid_session_file_confines_to_session_dir_and_rejects_symlinks_and_fifos(self):
        claude_dir = os.path.join(self.tmp, "claude")
        proj_dir = os.path.join(claude_dir, "projects", "-tmp-demo")
        outside_dir = os.path.join(self.tmp, "outside")
        os.makedirs(proj_dir, exist_ok=True)
        os.makedirs(outside_dir, exist_ok=True)

        good = os.path.join(proj_dir, "sess-1.jsonl")
        with open(good, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5"}}) + "\n")
        self.assertTrue(session_model.is_valid_session_file(good, "claude", "sess-1", claude_dir))

        # Matching basename outside session_dir is rejected.
        outside = os.path.join(outside_dir, "sess-1.jsonl")
        with open(outside, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5"}}) + "\n")
        self.assertFalse(session_model.is_valid_session_file(outside, "claude", "sess-1", claude_dir))

        # Relative / tilde / traversal session_dir is rejected.
        self.assertFalse(session_model.is_valid_session_file(good, "claude", "sess-1", "~/claude"))
        self.assertFalse(session_model.is_valid_session_file(good, "claude", "sess-1", os.path.join(claude_dir, "..", "claude")))

        # Symlink inside projects/ is rejected.
        link = os.path.join(proj_dir, "sess-link.jsonl")
        os.symlink(outside, link)
        self.assertFalse(session_model.is_valid_session_file(link, "claude", "sess-link", claude_dir))
        self.assertIsNone(session_model.transcript_model(link, "claude"))

        # FIFO inside projects/ is rejected without blocking.
        fifo = os.path.join(proj_dir, "sess-fifo.jsonl")
        os.mkfifo(fifo)
        self.assertFalse(session_model.is_valid_session_file(fifo, "claude", "sess-fifo", claude_dir))
        self.assertIsNone(session_model.transcript_model(fifo, "claude"))

        # Oversized <pid>.json is ignored safely.
        sessions_dir = os.path.join(claude_dir, "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        big_meta = os.path.join(sessions_dir, "99999.json")
        with open(big_meta, "w", encoding="utf-8") as f:
            f.write(" " * (session_model.SESSION_META_MAX_BYTES + 128))
        self.assertIsNone(session_model._live_claude_session_id(claude_dir, "99999"))

    def test_tail_cache_is_thread_safe_under_concurrent_eviction(self):
        files = [
            self.write_jsonl(f"t-{i}.jsonl", [{"type": "assistant", "message": {"model": f"claude-opus-{i}"}}])
            for i in range(40)
        ]
        errors = []

        def worker(offset):
            try:
                for step in range(80):
                    idx = (offset + step) % len(files)
                    got = session_model.cached_transcript_model(files[idx], "claude")
                    if got != f"claude-opus-{idx}":
                        errors.append(f"unexpected {got} for {idx}")
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        with mock.patch.object(session_model, "CACHE_MAX_ENTRIES", 8):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        self.assertEqual(errors, [])


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class CoordinatorModelSyncE2E(ThebeesE2E):
    def _setup_claude_session(self, sid="sess-coord-1", model="claude-sonnet-5-5", pid=None):
        claude_dir = self.env["CLAUDE_CONFIG_DIR"]
        sessions_dir = os.path.join(claude_dir, "sessions")
        proj_dir = os.path.join(claude_dir, "projects", "-tmp-demo")
        os.makedirs(sessions_dir, exist_ok=True)
        os.makedirs(proj_dir, exist_ok=True)
        owner_pid = os.getpid() if pid is None else pid
        session_json = os.path.join(sessions_dir, f"{owner_pid}.json")
        with open(session_json, "w", encoding="utf-8") as f:
            json.dump({"pid": owner_pid, "sessionId": sid, "cwd": "/tmp/demo"}, f)
        transcript = os.path.join(proj_dir, f"{sid}.jsonl")
        with open(transcript, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": model}}) + "\n")
        return session_json, transcript

    def _claude_env(self):
        return {**self.env, "CLAUDECODE": "1"}

    def _run(self, *args, env=None, rc=0):
        try:
            from tests.inproc_cli import run_cli_inproc
        except ModuleNotFoundError:
            from inproc_cli import run_cli_inproc
        real_ancestors = session_model.ancestor_pids

        def _child_ancestors(start_pid=None):
            if start_pid is None:
                yield os.getpid()
            yield from real_ancestors(start_pid)

        with mock.patch.object(session_model, "ancestor_pids", side_effect=_child_ancestors):
            res = run_cli_inproc(args, env=self.env if env is None else env, timeout=20)
        if rc is not None:
            self.assertEqual(res.returncode, rc, f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}")
        return res

    def test_claude_slash_model_updates_board_and_roster_automatically(self):
        _, transcript = self._setup_claude_session(sid="sess-101", model="claude-sonnet-5-5")
        cenv = self._claude_env()

        # Coordinator joins on Sonnet 5.5 inside Claude Code.
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", "--model", "claude-sonnet-5-5", env=cenv)
        roster = json.loads(self._run("--json", "roster").stdout)
        coord = next(m for m in roster if m["agent"] == "coordinator")
        self.assertEqual(coord["model"], "claude-sonnet-5-5")
        self.assertEqual(coord["conversation"], "sess-101")
        # Private session tracking keys never leak to public roster JSON.
        for priv in ("session_kind", "session_dir", "session_file", "session_pid", "session_model"):
            self.assertNotIn(priv, coord)

        # User runs `/model` -> Opus 5.5 in Claude Code WITHOUT running any further thebees CLI command.
        with open(transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "user",
                "message": {
                    "content": "<local-command-stdout>Set model to `Opus 5.5` for this session only</local-command-stdout>",
                },
            }) + "\n")

        # `thebees board` live fetch immediately picks up the new model and updates Redis.
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "claude-opus-5-5")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-opus-5-5")

        # Next assistant turn confirms the canonical API model id on `thebees send`.
        with open(transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-fable-5-2"}}) + "\n")
        self._run("send", "--from", "coordinator", "--to", "all", "switching to fable", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-fable-5-2")

    def test_coordinator_acting_on_worker_never_clobbers_worker_model(self):
        self._setup_claude_session(sid="sess-202", model="claude-opus-5-5")
        cenv = self._claude_env()

        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        # Worker joined separately on another harness/model.
        self._run("join", "--as", "w1", "--role", "worker", "--harness", "claude-rush", "--model", "claude-sonnet-5-5")

        # Coordinator marks w1 retired from inside Claude Code -> must NOT overwrite w1's model!
        self._run("state", "--as", "w1", "retired", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "w1"), "model"), "claude-sonnet-5-5")
        self.assertIsNone(self.r.hget(store.k_member(self.room, "w1"), "conversation"))

    def test_claude_clear_same_pid_follows_new_session_and_model(self):
        session_json, _ = self._setup_claude_session(sid="sess-old", model="claude-sonnet-5-5")
        cenv = self._claude_env()
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-sonnet-5-5")

        # User runs `/clear` in the same Claude Code process -> sessions/<pid>.json points at new sessionId.
        new_transcript = os.path.join(self.env["CLAUDE_CONFIG_DIR"], "projects", "-tmp-demo", "sess-new.jsonl")
        with open(new_transcript, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5"}}) + "\n")
        with open(session_json, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "sessionId": "sess-new", "cwd": "/tmp/demo"}, f)

        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "claude-opus-5-5")
        self.assertEqual(snap.members["coordinator"]["conversation"], "sess-new")

    def test_state_model_flag_and_manual_override_respected_until_next_switch(self):
        _, transcript = self._setup_claude_session(sid="sess-303", model="claude-sonnet-5-5")
        cenv = self._claude_env()
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-sonnet-5-5")

        # Explicit `thebees state --as coordinator --model ...` works without requiring a positional state.
        self._run("state", "--as", "coordinator", "working", "--doing", "triaging")
        self._run("state", "--as", "coordinator", "--model", "custom-model-v1")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "state"), "working")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "doing"), "triaging")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "custom-model-v1")

        # Unchanged transcript does NOT overwrite the manual override.
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "custom-model-v1")

        # A subsequent real `/model` switch in Claude Code DOES take over.
        with open(transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "user",
                "message": {
                    "content": "<local-command-stdout>Set model to `Opus 5.5` for this session only</local-command-stdout>",
                },
            }) + "\n")
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "claude-opus-5-5")

        # Validation: `thebees state --as coordinator` with nothing fails with exit 2, as does blank --model.
        self._run("state", "--as", "coordinator", rc=2)
        self._run("state", "--as", "coordinator", "--model", "   ", rc=2)

    def test_room_roll_preserves_coordinator_model_tracking_without_resurrecting_old_room(self):
        _, transcript = self._setup_claude_session(sid="sess-404", model="claude-sonnet-5-5")
        cenv = self._claude_env()
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        self._run("send", "--from", "coordinator", "--to", "all", "starting room", env=cenv)
        new_room = f"{self.room}-2"
        self.addCleanup(lambda: store.clear_room(self.r, new_room))
        self._run("room", "roll", self.room, new_room)

        with open(transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "user",
                "message": {
                    "content": "<local-command-stdout>Set model to `Opus 5.5` for this session only</local-command-stdout>",
                },
            }) + "\n")

        snap = board.fetch(self.r, new_room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "claude-opus-5-5")
        self.assertFalse(self.r.exists(store.k_member(self.room, "coordinator")))

    def test_codex_coordinator_syncs_model_from_rollout(self):
        rollout_dir = os.path.join(self.env["CODEX_HOME"], "sessions", "2026", "12", "03")
        os.makedirs(rollout_dir, exist_ok=True)
        tid = "codex-thread-99"
        rollout = os.path.join(rollout_dir, f"rollout-2026-{tid}.jsonl")
        with open(rollout, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}) + "\n")
        codex_env = {**self.env, "CODEX_THREAD_ID": tid}

        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "codex", env=codex_env)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "gpt-6.2-sol")

        with open(rollout, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-astra"}}) + "\n")
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "gpt-6.2-astra")

    def test_worker_shell_with_thebees_agent_skips_interactive_session_binding(self):
        self._setup_claude_session(sid="sess-505", model="claude-opus-5-5")
        worker_env = {**self._claude_env(), "THEBEES_AGENT": "w1"}
        self._run("join", "--as", "w1", "--role", "worker", "--harness", "claude", "--model", "claude-sonnet-5-5", env=worker_env)
        self.assertEqual(self.r.hget(store.k_member(self.room, "w1"), "model"), "claude-sonnet-5-5")
        self.assertIsNone(self.r.hget(store.k_member(self.room, "w1"), "conversation"))

    def test_unjoined_coordinator_retiring_exited_worker_never_hijacks_worker_model(self):
        self._setup_claude_session(sid="sess-606", model="claude-opus-5-5")
        cenv = self._claude_env()
        # Coordinator has NOT joined the room yet; w1 joined as a worker (and has no live .pid file).
        self._run("join", "--as", "w1", "--role", "worker", "--harness", "claude-sigint", "--model", "claude-sonnet-5-5")

        self._run("state", "--as", "w1", "working", "--doing", "manual check", env=cenv)
        self._run("state", "--as", "w1", "retired", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "w1"), "model"), "claude-sonnet-5-5")
        self.assertIsNone(self.r.hget(store.k_member(self.room, "w1"), "conversation"))

        # Coordinator can still bind its own session cleanly when it joins afterward.
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-opus-5-5")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "conversation"), "sess-606")

    def test_rejoin_other_harness_and_retired_member_do_not_keep_stale_session_binding(self):
        session_json, transcript = self._setup_claude_session(sid="sess-707", model="claude-sonnet-5-5")
        cenv = self._claude_env()
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-sonnet-5-5")

        # Rejoin same member id on an incompatible harness (agy) -> stale Claude session_* AND conversation are cleared.
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "agy", "--model", "gemini-4-neon-high")
        with open(transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-5"}}) + "\n")
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "gemini-4-neon-high")
        self.assertIsNone(self.r.hget(store.k_member(self.room, "coordinator"), "session_kind"))
        self.assertIsNone(self.r.hget(store.k_member(self.room, "coordinator"), "conversation"))

        # Rebind on Claude, then retire -> subsequent /clear + /model on that PID never mutates retired member.
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-opus-5-5")
        self._run("state", "--as", "coordinator", "retired", env=cenv)
        new_transcript = os.path.join(self.env["CLAUDE_CONFIG_DIR"], "projects", "-tmp-demo", "sess-708.jsonl")
        with open(new_transcript, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "message": {"model": "claude-fable-5-2"}}) + "\n")
        with open(session_json, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "sessionId": "sess-708", "cwd": "/tmp/demo"}, f)
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "claude-opus-5-5")
        self.assertEqual(snap.members["coordinator"]["conversation"], "sess-707")

    def test_issue_61_coordinator_rebind_after_usage_turns_and_unjoined_peer_protection(self):
        # Unjoined coordinator running `state --as peer working` on a non-worker peer must NOT hijack peer.
        self._setup_claude_session(sid="sess-909", model="claude-opus-5-5")
        cenv = self._claude_env()
        self._run("join", "--as", "peer", "--harness", "claude", "--model", "custom-peer-model")
        self._run("state", "--as", "peer", "working", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "peer"), "model"), "custom-peer-model")
        self.assertIsNone(self.r.hget(store.k_member(self.room, "peer"), "conversation"))

        # Coordinator with usage `turns > 0` still rebinds cleanly after a dead window PID restart.
        self._run("join", "--as", "coordinator", "--role", "coordinator", "--harness", "claude", env=cenv)
        self._run("usage", "--as", "coordinator", "--tokens-in", "100", "--tokens-out", "20")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "turns"), "1")
        # Simulate previous window dead (dead PID + old conversation) and current process as new window.
        self.r.hset(store.k_member(self.room, "coordinator"), mapping={"conversation": "sess-dead", "session_pid": "999999"})
        self._setup_claude_session(sid="sess-rebound", model="claude-fable-5-2")
        self._run("send", "--from", "coordinator", "--to", "all", "back in new window", env=cenv)
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "conversation"), "sess-rebound")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-fable-5-2")

        # Embedded NUL in Redis `session_file` is rejected safely without crashing board.fetch.
        self.r.hset(store.k_member(self.room, "coordinator"), "session_file", "/tmp/\x00bad.jsonl")
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "claude-fable-5-2")

    def test_nested_codex_inside_claude_prefers_codex_unless_claude_harness_named(self):
        self._setup_claude_session(sid="sess-808", model="claude-opus-5-5")
        rollout_dir = os.path.join(self.env["CODEX_HOME"], "sessions", "2026", "12", "03")
        os.makedirs(rollout_dir, exist_ok=True)
        tid = "codex-nested-88"
        rollout = os.path.join(rollout_dir, f"rollout-2026-{tid}.jsonl")
        with open(rollout, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-astra"}}) + "\n")
        nested_env = {**self._claude_env(), "CODEX_THREAD_ID": tid}

        self._run("join", "--as", "codex-lead", "--role", "coordinator", env=nested_env)
        self.assertEqual(self.r.hget(store.k_member(self.room, "codex-lead"), "model"), "gpt-6.2-astra")
        self.assertEqual(self.r.hget(store.k_member(self.room, "codex-lead"), "conversation"), tid)

        self._run("join", "--as", "claude-lead", "--role", "coordinator", "--harness", "claude", env=nested_env)
        self.assertEqual(self.r.hget(store.k_member(self.room, "claude-lead"), "model"), "claude-opus-5-5")
        self.assertEqual(self.r.hget(store.k_member(self.room, "claude-lead"), "conversation"), "sess-808")


if __name__ == "__main__":
    unittest.main()
