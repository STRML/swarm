"""The structured error parser and the multi-store block locks need isolated cases."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from thebees import blocks
from tests.fake_blocked_seat import CREDITS, RESET, STALE


class FatalSeatErrors(unittest.TestCase):
    def classify(self, kind, code, *events, stderr=""):
        from thebees.blocks import classify

        return classify(kind, code, "\n".join(json.dumps(event) for event in events), stderr)

    def test_codex_error_records_outrank_stale_stderr(self):
        for event in (
            {"type": "error", "message": CREDITS},
            {"type": "turn.failed", "error": {"message": CREDITS, "codex_error_info": "usage_limit_exceeded"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "error": {
                "message": CREDITS, "codex_error_info": "usage_limit_exceeded",
            }}},
        ):
            with self.subTest(event=event["type"]):
                fatal = self.classify("codex", 1, event, stderr=STALE)
                self.assertEqual((fatal.code, fatal.reason), ("billing", CREDITS))

    def test_claude_and_omp_error_records_return_seat_scoped_codes(self):
        for kind, code, message, event in (
            ("claude", "auth", "Not logged in · Please run /login", {
                "type": "result", "subtype": "success", "is_error": True,
            }),
            ("claude", "plan", "Your subscription plan does not include Claude Code.", {
                "type": "result", "subtype": "success", "is_error": True,
            }),
            ("omp", "auth", "401 Unauthorized: invalid API key", {"type": "turn_end"}),
            ("omp", "billing",
             "402 Insufficient AI credit. You requested up to 64000 output tokens (max_completion_tokens=64000) "
             "on vertex/gemini-4-hydrogen, but your balance cannot cover any. Please top up your balance. "
             "(type=insufficient_quota param=insufficient_quota)",
             {"type": "turn_end"}),
        ):
            with self.subTest(kind=kind, code=code):
                if kind == "omp":
                    event["message"] = {"role": "assistant", "stopReason": "error", "errorMessage": message}
                else:
                    event["result"] = message
                fatal = self.classify(kind, 1, event)
                self.assertEqual((fatal.code, fatal.reason), (code, message))

    def test_a_signed_out_agy_blocks_its_seat_and_a_quota_that_resets_does_not(self):
        def result(**fields):
            return {"conversation_id": "", "response": "", "num_turns": 0, **fields}

        signed_out = "authentication failed or timed out"
        fatal = self.classify("agy", 1, result(status="ERROR", error=signed_out, finished_reason="error"))
        self.assertEqual((fatal.code, fatal.reason), ("auth", signed_out))
        self.assertIsNone(self.classify("agy", 1, result(
            status="ERROR", error="Third-party quota reached. Please switch to Gemini models or upgrade your subscription to "
            "increase your limits. Resets in 2h9m34s.",
        )))
        self.assertIsNone(self.classify("agy", 1, result(status="SUCCESS", response=signed_out, error=signed_out)))
        self.assertIsNone(self.classify("agy", 1, result(status="ERROR", error=None), stderr=signed_out))

    def test_success_and_transient_structured_errors_cannot_block(self):
        self.assertIsNone(self.classify("codex", 0, {"type": "error", "message": CREDITS}))
        for reason in (RESET, "Rate limit exceeded. Resets in 45 minutes.", "connection reset"):
            with self.subTest(reason=reason):
                self.assertIsNone(self.classify("codex", 1, {
                    "type": "turn.failed", "error": {"message": reason, "codex_error_info": "usage_limit_exceeded"},
                }, stderr=CREDITS))

    def test_untrusted_json_records_never_supply_a_fatal_reason(self):
        records = (
            {"type": "item.completed", "item": {"type": "agent_message", "text": CREDITS}},
            {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": CREDITS}},
            {"type": "result", "is_error": False, "result": CREDITS},
            {"type": "turn_end", "message": {"role": "assistant", "stopReason": "stop", "errorMessage": CREDITS}},
        )
        for kind in ("codex", "claude", "omp"):
            with self.subTest(kind=kind):
                stderr = f"\x1b[31m{json.dumps(records[0])}\x1b[0m\n{STALE}"
                self.assertIsNone(self.classify(kind, 1, *records, stderr=stderr))

    def test_8_resettable_limits_stay_transient_even_with_upsells(self):
        for reason in (
            "You've hit your 5-hour limit · resets 3pm. Upgrade your plan to continue.",
            "Weekly limit reached. Resets Monday at 09:00 UTC. Add credits to continue.",
            "Usage limit reached. Resets at midnight UTC. Add credits to continue.",
            "Limit reached for this window. Add credits to continue.",
            "Limit reached. Try again tomorrow. Upgrade your plan to continue.",
        ):
            with self.subTest(reason=reason):
                self.assertIsNone(self.classify("codex", 1, {"type": "error", "message": reason}))

    def test_9_stderr_alone_never_restricts_a_seat(self):
        for stderr in (CREDITS, "401 passed, 2 failed", "HTTP 401", "invalid api key", STALE):
            with self.subTest(stderr=stderr):
                self.assertIsNone(self.classify("codex", 1, stderr=stderr))

    def test_10_only_the_last_structured_error_counts(self):
        self.assertIsNone(self.classify(
            "codex", 1,
            {"type": "error", "message": "oauth token expired"},
            {"type": "turn.failed", "error": {"message": RESET}},
        ))

    def test_timeout_and_signal_exits_are_never_fatal(self):
        error = {"type": "error", "message": "HTTP 401"}
        for code in (124, -9, -15):
            with self.subTest(code=code):
                self.assertIsNone(self.classify("codex", code, error))

    def test_only_progress_after_an_error_supersedes_it(self):
        for kind, error, progress in (
            ("codex", {"type": "error", "message": "HTTP 401"}, {"type": "item.completed"}),
            ("omp", {"type": "turn_end", "message": {
                "role": "assistant", "stopReason": "error", "errorMessage": "HTTP 401",
            }}, {"type": "turn_end", "message": {"role": "assistant", "stopReason": "stop"}}),
        ):
            with self.subTest(kind=kind):
                self.assertIsNone(self.classify(kind, 1, error, progress))
                self.assertEqual(self.classify(kind, 1, progress, error).code, "auth")


class MultiStoreLockTest(unittest.TestCase):
    """A block mark lives in the primary store and any legacy `<xdg>/swarm` store it predates."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("THEBEES_STATE_DIR", None)
        self.key = blocks.Key("seat", "claude")
        self.primary = Path(self.tmp) / "thebees" / "blocked" / "seat-claude.json"
        self.legacy = Path(self.tmp) / "swarm" / "blocked" / "seat-claude.json"

    def mark(self):
        now = time.time()
        return blocks.Mark("billing", "out of credits", now - 10, now + 900, 900)

    def write_mark(self, path, mark):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"code": mark.code, "reason": mark.reason, "created_at": mark.created_at,
                                    "next_probe_at": mark.next_probe_at, "delay": mark.delay}), encoding="utf-8")

    def hold(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def test_locking_a_key_locks_the_primary_and_an_existing_legacy_mark(self):
        self.legacy.parent.mkdir(parents=True, exist_ok=True)
        with blocks.locked(self.key) as acquired:
            self.assertTrue(acquired)
            self.assertTrue(self.primary.with_suffix(".mark.lock").exists())
            self.assertTrue(self.legacy.with_suffix(".mark.lock").exists())

    def test_a_legacy_worker_holding_the_legacy_lock_blocks_a_nonblocking_lock(self):
        self.hold(self.legacy.with_suffix(".mark.lock"))
        with blocks.locked(self.key, blocking=False) as acquired:
            self.assertFalse(acquired)

    def test_removal_waits_for_a_legacy_renewal_and_leaves_the_renewed_mark(self):
        old = self.mark()
        for path in (self.primary, self.legacy):
            self.write_mark(path, old)
        fd = self.hold(self.legacy.with_suffix(".mark.lock"))
        result = {}
        worker = threading.Thread(target=lambda: result.update(removed=blocks.remove(self.key, expected=old)))
        worker.start()
        self.addCleanup(worker.join, 5)
        time.sleep(0.2)
        self.assertTrue(worker.is_alive(), "remove did not wait for the legacy mark lock")
        renewed = blocks.Mark("billing", "out of credits", time.time(), old.next_probe_at + 30, old.delay)
        self.write_mark(self.legacy, renewed)
        fcntl.flock(fd, fcntl.LOCK_UN)
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(result.get("removed"))
        self.assertEqual(blocks.read(self.key), renewed)
        self.assertTrue(self.legacy.exists())
        self.assertTrue(self.primary.exists())

    def test_a_failed_nonblocking_acquire_releases_the_lock_it_already_held(self):
        self.legacy.parent.mkdir(parents=True, exist_ok=True)
        with blocks.locked(self.key):
            pass
        first, second = sorted(
            (self.primary.with_suffix(".mark.lock"), self.legacy.with_suffix(".mark.lock")),
            key=lambda path: (path.stat().st_dev, path.stat().st_ino),
        )
        self.hold(second)
        probe = os.open(first, os.O_RDWR)
        self.addCleanup(os.close, probe)
        with blocks.locked(self.key, blocking=False) as acquired:
            self.assertFalse(acquired)
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe, fcntl.LOCK_UN)

    def test_removing_a_primary_mark_tolerates_a_regular_file_at_the_legacy_blocked_path(self):
        self.write_mark(self.primary, self.mark())
        legacy_root = Path(self.tmp) / "swarm"
        legacy_root.mkdir(parents=True, exist_ok=True)
        (legacy_root / "blocked").write_text("not a directory", encoding="utf-8")
        self.assertTrue(blocks.remove(self.key))
        self.assertFalse(self.primary.exists())

    def test_a_read_only_legacy_lock_fails_closed_when_the_legacy_mark_exists(self):
        old = self.mark()
        for path in (self.primary, self.legacy):
            self.write_mark(path, old)
        lock_path = self.legacy.with_suffix(".mark.lock")
        fd = self.hold(lock_path)
        os.chmod(lock_path, 0o400)
        try:
            with self.assertRaises(PermissionError):
                blocks.remove(self.key, expected=old)
            self.assertTrue(self.legacy.exists())
            self.assertTrue(self.primary.exists())
        finally:
            os.chmod(lock_path, 0o600)
            fcntl.flock(fd, fcntl.LOCK_UN)
