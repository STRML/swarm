"""Issue 5 leftovers and read-only agy seat tests."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from swarm import config as swarm_config
from swarm import setup as swarm_setup
from swarm import spawn, store, worker

try:
    from tests.test_worker_e2e import SRC, URL, SwarmE2E, redis_up
except ModuleNotFoundError:
    from test_worker_e2e import SRC, URL, SwarmE2E, redis_up


class BandModelValidationTest(unittest.TestCase):
    def cfg_with(self, band):
        return {
            "seats": {"codex": {"kind": "codex"}, "claude": {"kind": "claude"}},
            "models": [
                {"model": "gpt-6.2-sol", "index": 55, "seats": ["codex"], "effort": "medium"},
                {"model": "claude-sonnet-5-5", "index": 52, "seats": ["claude"], "effort": "high"},
            ],
            "roles": {"worker": band},
            "unknown_score": 0,
            "spread_penalty": 0,
            "pareto_weight": 0,
            "pareto_margin": 0,
        }

    def test_band_model_raises_same_error_as_choose_for_non_numeric_min_or_max(self):
        bad_bands = (
            {"max": 58},
            {"min": 40},
            {"min": "low", "max": 58},
            {"min": 40, "max": "high"},
            {"min": True, "max": 58},
            {"min": 40, "max": False},
            {"min": float("nan"), "max": 58},
            {},
        )
        for band in bad_bands:
            with self.subTest(band=band):
                cfg = self.cfg_with(band)
                with self.assertRaises(SystemExit) as choose_err:
                    swarm_config.choose(cfg, "worker", {})
                with self.assertRaises(SystemExit) as band_err:
                    swarm_config.band_model(cfg, "worker", "codex")
                self.assertEqual(str(band_err.exception), str(choose_err.exception))

    def test_band_model_returns_empty_when_role_has_no_entry(self):
        cfg = self.cfg_with({"min": 40, "max": 60})
        self.assertEqual(swarm_config.band_model(cfg, "no-such-role", "codex"), {})


class InitCodexCatalogFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "bin")
        self.codex_home = os.path.join(self.tmp, "codex")
        self.config = os.path.join(self.tmp, "config.yaml")
        for folder in (self.home, self.bin, self.codex_home):
            os.makedirs(folder, exist_ok=True)
        self.env = {
            "HOME": self.home,
            "SWARM_HOME": self.home,
            "SWARM_CONFIG": self.config,
            "CODEX_HOME": self.codex_home,
            "SWARM_RATINGS": os.path.join(self.tmp, "no-ratings.json"),
            "PATH": self.bin,
            "PYTHONPATH": os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH", "")) if p),
        }

    def install(self, *names):
        for name in names:
            path = os.path.join(self.bin, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n")
            os.chmod(path, 0o755)

    def write_catalog(self, slugs):
        path = os.path.join(self.codex_home, "models_cache.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"models": [{"slug": s} for s in slugs]}, f)

    def run_init(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "swarm", "--url", "redis://127.0.0.1:1/0", "init", *args],
            capture_output=True, text=True, env=self.env, timeout=30,
        )

    def test_init_without_codex_catalog_leaves_spawnable_config_and_tells_user(self):
        self.install("codex")
        res = self.run_init()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        # Must print one note line explaining why concrete models were written
        catalog_notes = [line for line in res.stdout.splitlines() if "catalog" in line.lower() or "models_cache" in line.lower()]
        self.assertEqual(len(catalog_notes), 1, res.stdout)
        cfg = swarm_config.load(self.config)
        with mock.patch.dict(os.environ, {"CODEX_HOME": self.codex_home, "SWARM_RATINGS": self.env["SWARM_RATINGS"]}):
            for role in ("simple", "worker", "deep", "verifier", "verifier-lite"):
                with self.subTest(role=role):
                    chosen = swarm_config.choose(cfg, role, {})
                    resolved = swarm_config.resolve_model(cfg, chosen["harness"], chosen["model"])
                    self.assertTrue(resolved)
                    self.assertNotIn("*", resolved)

    def test_init_with_partial_codex_catalog_keeps_matching_patterns_and_falls_back_for_missing(self):
        self.install("codex")
        self.write_catalog(["gpt-6.5-sol"])
        res = self.run_init()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        cfg = swarm_config.load(self.config)
        models = [m["model"] for m in cfg["models"]]
        self.assertIn("gpt-*-sol", models)
        with mock.patch.dict(os.environ, {"CODEX_HOME": self.codex_home, "SWARM_RATINGS": self.env["SWARM_RATINGS"]}):
            for role in ("simple", "worker", "deep", "verifier", "verifier-lite"):
                chosen = swarm_config.choose(cfg, role, {})
                resolved = swarm_config.resolve_model(cfg, chosen["harness"], chosen["model"])
                self.assertTrue(resolved)
                self.assertNotIn("*", resolved)
        catalog_notes = [line for line in res.stdout.splitlines() if "catalog" in line.lower() or "models_cache" in line.lower()]
        self.assertEqual(len(catalog_notes), 1, res.stdout)

    def test_init_with_complete_codex_catalog_keeps_wildcard_patterns_with_no_catalog_note(self):
        self.install("codex")
        self.write_catalog(["gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra"])
        res = self.run_init()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        cfg = swarm_config.load(self.config)
        self.assertEqual([m["model"] for m in cfg["models"]], ["gpt-*-terra", "gpt-*-sol", "gpt-*-astra"])
        catalog_notes = [line for line in res.stdout.splitlines() if "catalog" in line.lower() or "models_cache" in line.lower()]
        self.assertEqual(catalog_notes, [], res.stdout)


class SeatEffortContractTest(unittest.TestCase):
    def fake_worker(self, seat, model="m", effort="high"):
        return types.SimpleNamespace(
            agent="w1", room="r", coordinator="coordinator", seat=seat, model=model, effort=effort,
            workspace=None, claude_flags=["--permission-mode", "acceptEdits"],
            system_prompt=lambda: "sys", path=lambda name: f"/state/{name}", key="seat",
        )

    def test_every_seat_kind_effort_behavior_matches_docs(self):
        claude_argv, _, _ = worker.claude_seat(self.fake_worker({"kind": "claude"}), "hi", "")
        self.assertEqual(claude_argv[claude_argv.index("--effort") + 1], "high")

        codex_argv, _, _ = worker.codex_seat(self.fake_worker({"kind": "codex"}), "hi", "")
        self.assertIn("model_reasoning_effort=high", codex_argv)

        omp_argv, _, _ = worker.omp_seat(self.fake_worker({"kind": "omp"}), "hi", "")
        self.assertEqual(omp_argv[omp_argv.index("--thinking") + 1], "high")

        for writes in (False, True):
            agy_argv, _, _ = worker.agy_seat(self.fake_worker({"kind": "agy", "writes": writes}), "hi", "")
            self.assertNotIn("--effort", agy_argv)

        cmd_argv, _, _ = worker.cmd_seat(self.fake_worker({"kind": "cmd", "command": ["echo"]}), "hi", "")
        self.assertEqual(cmd_argv, ["echo"])


class AgyReadOnlySeatTest(unittest.TestCase):
    def fake_worker(self, model="gemini-4-neon-high", workspace=None, command=None):
        seat = {"kind": "agy"}
        if command is not None:
            seat["command"] = command
        return types.SimpleNamespace(
            agent="rev", room="r", coordinator="coordinator", seat=seat, model=model, effort=None,
            workspace=workspace, system_prompt=lambda: "sys",
        )

    def test_readonly_agy_seat_uses_sandbox_plan_json_model_print_without_stdin_or_resume(self):
        ws = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ws, True)
        with open(os.path.join(ws, "note.txt"), "w", encoding="utf-8") as f:
            f.write("hello workspace\n")
        w = self.fake_worker(model="gemini-4-hydrogen-low", workspace=ws, command=["/usr/local/bin/agy"])
        argv, stdin, _ = worker.agy_seat(w, "review this", "old-conv-id")
        self.assertIsNone(stdin)
        self.assertEqual(argv[0], "/usr/local/bin/agy")
        self.assertIn("--sandbox", argv)
        self.assertIn("--mode", argv)
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("--output-format", argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-hydrogen-low")
        self.assertNotIn("-m", argv)
        self.assertNotIn("--resume", argv)
        self.assertNotIn("old-conv-id", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertTrue(argv[-1].startswith("--print="))
        body = argv[-1][len("--print="):]
        self.assertIn("sys", body)
        self.assertIn(worker.AGY_NOTE, body)
        self.assertIn("review this", body)
        self.assertIn("hello workspace", body)

    def test_readonly_agy_seat_omits_model_flag_when_model_is_none(self):
        argv, stdin, _ = worker.agy_seat(self.fake_worker(model=None), "check", "")
        self.assertIsNone(stdin)
        self.assertNotIn("--model", argv)
        self.assertNotIn("-m", argv)

    def seat_body(self, name, data):
        ws = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ws, True)
        with open(os.path.join(ws, name), "wb") as f:
            f.write(data)
        argv, _, _ = worker.agy_seat(self.fake_worker(workspace=ws, command=[sys.executable, "-c", "pass"]), "review this", "")
        subprocess.run(argv, check=True, timeout=30)
        return argv[-1]

    def test_an_untracked_binary_file_does_not_stop_the_turn(self):
        body = self.seat_body("image.png", b"PNG" + bytes(2) + b"after")
        self.assertIn("review this", body)
        self.assertIn("after", body)

    def test_a_large_multibyte_snapshot_is_cut_to_fit_one_argument(self):
        body = self.seat_body("text.md", (chr(0x4E2D) * 70_000).encode())
        self.assertIn("review this", body)
        self.assertIn("snapshot truncated", body)

    def test_agy_seat_refuses_text_too_large_for_one_argv_with_clear_message(self):
        huge = "x" * 200_000
        for writes in (False, True):
            with self.subTest(writes=writes):
                w = self.fake_worker(model="gemini-4-hydrogen-low")
                w.seat["writes"] = writes
                with self.assertRaises(ValueError) as caught:
                    worker.agy_seat(w, huge, "")
                msg = str(caught.exception).lower()
                self.assertIn("agy", msg)
                self.assertIn("too large", msg)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class RespawnHarnessBandModelE2E(SwarmE2E):
    def tearDown(self):
        for pid in getattr(self, "pids", []):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        super().tearDown()

    def spawn(self, *args, config):
        path = os.path.join(self.tmp, "swarm.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(config)
        env = dict(self.env, SWARM_CONFIG=path)
        res = subprocess.run(
            [sys.executable, "-m", "swarm", "--url", URL, "--room", self.room, "spawn", *args],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        self.pids = getattr(self, "pids", []) + [out["pid"]]
        return out

    def test_respawn_with_harness_reapplies_the_bands_model(self):
        config_v1 = (
            "seats:\n  cmd: {kind: cmd}\n"
            "models:\n"
            "  - {model: worker-v1, index: 50, seats: [cmd], effort: medium}\n"
            "  - {model: deep-v1, index: 60, seats: [cmd], effort: high}\n"
            "roles:\n"
            "  worker: {min: 45, max: 55}\n"
            "  deep: {min: 56, max: 62}\n"
        )
        first = self.spawn("--as", "w1", "--harness", "cmd", "--model", "custom-old", "--role", "worker", config=config_v1)
        self.assertEqual(first["model"], "custom-old")
        self.assertEqual(self.member("w1")["model"], "custom-old")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting")

        self.swarm("stop", "w1", "respawn on band model")
        self.wait_for(lambda: subprocess.run(["kill", "-0", str(first["pid"])], capture_output=True).returncode)

        # Respawn without --model on --role deep: must re-apply deep band's model
        second = self.spawn("--as", "w1", "--harness", "cmd", "--role", "deep", config=config_v1)
        self.assertEqual(second["model"], "deep-v1")
        self.assertEqual(self.member("w1")["model"], "deep-v1")
        self.wait_for(lambda: self.member("w1").get("state") == "waiting")

        self.swarm("stop", "w1", "config updated")
        self.wait_for(lambda: subprocess.run(["kill", "-0", str(second["pid"])], capture_output=True).returncode)

        # Respawn on same role after config's band model changed: must pick up new band model
        config_v2 = config_v1.replace("deep-v1", "deep-v2")
        third = self.spawn("--as", "w1", "--harness", "cmd", "--role", "deep", config=config_v2)
        self.assertEqual(third["model"], "deep-v2")
        self.assertEqual(self.member("w1")["model"], "deep-v2")


if __name__ == "__main__":
    unittest.main()
