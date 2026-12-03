"""Tests for interactive coordinator/session model tracking and `swarm state --model`."""
import json
import os
import tempfile
import unittest
from unittest import mock

from swarm import board, session_model, store
try:
    from tests.test_worker_e2e import SwarmE2E, redis_up
except ModuleNotFoundError:
    from test_worker_e2e import SwarmE2E, redis_up


class SessionModelUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        session_model._TAIL_CACHE.clear()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)
        session_model._TAIL_CACHE.clear()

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

    def test_is_valid_session_file_rejects_mismatched_basename(self):
        evil = self.write_jsonl("other.jsonl", [{"type": "assistant", "message": {"model": "claude-opus-5-5"}}])
        self.assertFalse(session_model.is_valid_session_file(evil, "claude", "sess-1"))
        self.assertFalse(session_model.is_valid_session_file(evil, "claude", "../other"))


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class CoordinatorModelSyncE2E(SwarmE2E):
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
        import subprocess
        import sys
        res = subprocess.run(
            [sys.executable, "-m", "swarm", *args],
            env=self.env if env is None else env,
            text=True, capture_output=True, timeout=20,
        )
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

        # User runs `/model` -> Opus 5.5 in Claude Code WITHOUT running any further swarm CLI command.
        with open(transcript, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "user",
                "message": {
                    "content": "<local-command-stdout>Set model to `Opus 5.5` for this session only</local-command-stdout>",
                },
            }) + "\n")

        # `swarm board` live fetch immediately picks up the new model and updates Redis.
        snap = board.fetch(self.r, self.room, "-", 0)
        self.assertEqual(snap.members["coordinator"]["model"], "claude-opus-5-5")
        self.assertEqual(self.r.hget(store.k_member(self.room, "coordinator"), "model"), "claude-opus-5-5")

        # Next assistant turn confirms the canonical API model id on `swarm send`.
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

        # Explicit `swarm state --as coordinator --model ...` works without requiring a positional state.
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

        # Validation: `swarm state --as coordinator` with nothing fails with exit 2, as does blank --model.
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

    def test_worker_shell_with_swarm_agent_skips_interactive_session_binding(self):
        self._setup_claude_session(sid="sess-505", model="claude-opus-5-5")
        worker_env = {**self._claude_env(), "SWARM_AGENT": "w1"}
        self._run("join", "--as", "w1", "--role", "worker", "--harness", "claude", "--model", "claude-sonnet-5-5", env=worker_env)
        self.assertEqual(self.r.hget(store.k_member(self.room, "w1"), "model"), "claude-sonnet-5-5")
        self.assertIsNone(self.r.hget(store.k_member(self.room, "w1"), "conversation"))


if __name__ == "__main__":
    unittest.main()
