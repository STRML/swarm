"""Only the structured error parser needs isolated cases."""
import json
import unittest

from tests.fake_blocked_seat import CREDITS, RESET, STALE


class FatalSeatErrors(unittest.TestCase):
    def classify(self, kind, code, *events, stderr=""):
        from swarm.blocks import classify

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
        ):
            with self.subTest(kind=kind, code=code):
                if kind == "omp":
                    event["message"] = {"role": "assistant", "stopReason": "error", "errorMessage": message}
                else:
                    event["result"] = message
                fatal = self.classify(kind, 1, event)
                self.assertEqual((fatal.code, fatal.reason), (code, message))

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

    def test_fallback_uses_only_the_stderr_tail_of_a_failed_turn(self):
        fatal = self.classify("codex", 1, stderr=f"\x1b[31mError: {CREDITS}\x1b[0m")
        self.assertEqual(fatal.code, "billing")
        self.assertIn(CREDITS, fatal.reason)
        self.assertIsNone(self.classify("codex", 1, stderr=CREDITS + "\n" + "unrelated\n" * 80))
        for code in (124, 127, -9):
            with self.subTest(returncode=code):
                self.assertIsNone(self.classify("codex", code, stderr=STALE))
