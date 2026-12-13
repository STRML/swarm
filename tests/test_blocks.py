"""Only the structured error parser needs isolated cases."""
import json
import unittest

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
