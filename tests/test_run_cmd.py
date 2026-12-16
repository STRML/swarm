"""Unit tests for `thebees run` one-shot headroom-routed invocations."""
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from thebees import cli, run_cmd


SHA_A = "c" * 40


def _sample_cfg(cmd_script=None):
    seats = {
        "claude-sigint": {"kind": "claude", "launcher": ["claude-sigint"]},
        "codex": {"kind": "codex"},
        "agy": {"kind": "agy", "command": ["agy"]},
        "cmd": {"kind": "cmd", "command": cmd_script or [sys.executable, "-c", "import sys; print(sys.stdin.read())"]},
    }
    return {
        "seats": seats,
        "roles": {
            "worker": {"min": 40, "max": 60},
            "verifier-lite": {"min": 40, "max": 60, "writes": False},
            "verifier": {"min": 55, "max": 65, "writes": False},
        },
        "models": [],
        "claude_flags": ["--allowedTools", "Edit,Write,Read,Bash"],
    }


class RunCmdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.marker_dir = os.path.join(self.tmp.name, "markers")
        os.makedirs(self.marker_dir, exist_ok=True)
        self.env = mock.patch.dict(
            os.environ,
            {"REVIEW_GATE_MARKER_DIR": self.marker_dir},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        for k in ("THEBEES_AGENT", "SWARM_AGENT"):
            os.environ.pop(k, None)

    def _parse(self, *argv):
        return cli.build_parser().parse_args(["run", *argv])

    def test_dry_run_codex_readonly_and_claude_lockdown(self):
        cfg = _sample_cfg()
        # Codex readonly uses `-s read-only`.
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--harness", "codex", "--model", "gpt-6.3-astra", "--effort", "medium", "--readonly", "--workspace", self.tmp.name, "check diff")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["seat"], "codex")
        self.assertTrue(data["readonly"])
        self.assertIn("-s", data["argv"])
        self.assertEqual(data["argv"][data["argv"].index("-s") + 1], "read-only")

        # Claude readonly locks down Edit/Write/Bash(gh:*) and passes --no-session-persistence.
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--harness", "claude-sigint", "--model", "claude-sonnet-5-5", "--role", "verifier-lite", "--workspace", self.tmp.name, "review")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIn("--no-session-persistence", data["argv"])
        self.assertIn("--disallowedTools", data["argv"])
        self.assertIn("Edit", data["argv"])

    def test_headroom_pick_used_when_harness_omitted(self):
        cfg = _sample_cfg()
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--cloud-only", "--role", "verifier", "--workspace", self.tmp.name, "audit")
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.run_cmd.headroom.pick", return_value={"harness": "claude-sigint", "model": "claude-fable-5-2", "effort": "high"}) as pick_mock,
            mock.patch("sys.stdout", buf),
        ):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        pick_mock.assert_called_once()
        data = json.loads(buf.getvalue())
        self.assertEqual(data["seat"], "claude-sigint")
        self.assertEqual(data["model"], "claude-fable-5-2")
        self.assertTrue(data["readonly"])

    def test_lens_rejects_writing_role_and_promotes_min_role(self):
        cfg = _sample_cfg()
        args = self._parse("--dry-run", "--role", "worker", "--lens", "deslop", "--workspace", self.tmp.name)
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 2)

        # pentester lens requires verifier role -> auto-promotes from default verifier-lite.
        buf = io.StringIO()
        args = self._parse("--dry-run", "--json", "--cloud-only", "--lens", "pentester", "--workspace", self.tmp.name)
        with (
            mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg),
            mock.patch("thebees.run_cmd.headroom.pick", return_value={"harness": "claude-sigint", "model": "claude-fable-5-2", "effort": "high"}) as pick_mock,
            mock.patch("sys.stdout", buf),
        ):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(pick_mock.call_args.args[1], "verifier")

    def test_cmd_execution_and_mark_gate_sha(self):
        cfg = _sample_cfg([sys.executable, "-c", f"import sys; _ = sys.stdin.read(); print('Clean.\\nREVIEW-GATE: PASS {SHA_A}')"])
        buf = io.StringIO()
        args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--mark-gate-sha", SHA_A, "--json", "review it")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["marker"], os.path.join(self.marker_dir, SHA_A))
        self.assertTrue(os.path.isfile(data["marker"]))

        # Blocking output must NOT write a marker.
        sha_block = "d" * 40
        cfg_block = _sample_cfg([sys.executable, "-c", "print('REVIEW-GATE: BLOCK\\nP1 bug')"])
        buf = io.StringIO()
        args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--mark-gate-sha", sha_block, "--json", "review it")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg_block), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertIsNone(data["marker"])
        self.assertFalse(os.path.exists(os.path.join(self.marker_dir, sha_block)))

    def test_timeout_kills_process_and_returns_124(self):
        cfg = _sample_cfg([sys.executable, "-c", "import time; time.sleep(10)"])
        buf = io.StringIO()
        args = self._parse("--harness", "cmd", "--workspace", self.tmp.name, "--timeout", "0.2", "--json", "sleep")
        with mock.patch("thebees.run_cmd.thebees_config.load", return_value=cfg), mock.patch("sys.stdout", buf):
            rc = run_cmd.cmd_run(args)
        self.assertEqual(rc, 124)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["timed_out"])


if __name__ == "__main__":
    unittest.main()
