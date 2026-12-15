import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

try:
    import fakeredis
except ImportError:
    fakeredis = None

from thebees import build_cache, cli, panel_cmd, store


def _git(repo, *args):
    res = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(path):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    with open(os.path.join(path, "app.py"), "w", encoding="utf-8") as handle:
        handle.write("x = 1\n")
    _git(path, "add", "app.py")
    _git(path, "commit", "-q", "-m", "init")
    return _git(path, "rev-parse", "HEAD")


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class ThebeesGcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="thebees-gc-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.tmp], check=False))
        self.state = os.path.join(self.tmp, "state")
        self.cache = os.path.join(self.tmp, "cache")
        self.repo = os.path.join(self.tmp, "repo")
        self.cfg_path = os.path.join(self.tmp, "config.yaml")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(self.cache, exist_ok=True)
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            handle.write(f"build_cache:\n  enabled: true\n  dir: {self.cache}\n  max_age_days: 7\n")
        self.head = _init_repo(self.repo)
        self.r = fakeredis.FakeRedis(decode_responses=True)
        self.env_patch = mock.patch.dict(os.environ, {
            "THEBEES_STATE_DIR": self.state,
            "THEBEES_BUILD_CACHE_DIR": self.cache,
            "THEBEES_CONFIG": self.cfg_path,
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)

    def run_gc(self, *argv, redis_obj=None):
        target_r = self.r if redis_obj is None else redis_obj
        out, err = io.StringIO(), io.StringIO()
        connect_mock = (
            mock.patch.object(store, "connect", side_effect=ConnectionError("no redis"))
            if target_r == "FAIL"
            else mock.patch.object(store, "connect", return_value=target_r)
        )
        with connect_mock, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--json", "gc", *argv])
        parsed = json.loads(out.getvalue()) if out.getvalue().strip().startswith("{") else None
        return code, parsed, out.getvalue(), err.getvalue()

    def test_gc_refuses_worker_invocation(self):
        for var in ("THEBEES_AGENT", "SWARM_AGENT"):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: "worker-1"}):
                code, _, _, err = self.run_gc("--dry-run")
                self.assertEqual(code, 2)
                self.assertIn("worker", err.lower())

    def test_gc_rejects_invalid_max_age(self):
        for bad in ("-1", "nan", "inf"):
            with self.subTest(max_age=bad):
                code, _, _, err = self.run_gc("--dry-run", "--max-age", bad)
                self.assertEqual(code, 2)
                self.assertIn("--max-age", err)

    def test_gc_removes_inactive_and_orphan_panels_but_protects_active_verifier(self):
        active_wt = os.path.join(self.state, "room-live", f"{panel_cmd.WORKTREE_PREFIX}t1-{self.head[:12]}")
        stale_wt = os.path.join(self.state, "room-done", f"{panel_cmd.WORKTREE_PREFIX}t2-{self.head[:12]}")
        orphan_wt = os.path.join(self.state, "room-dead", f"{panel_cmd.WORKTREE_PREFIX}orphan-deadbeef")
        os.makedirs(os.path.dirname(active_wt), exist_ok=True)
        os.makedirs(os.path.dirname(stale_wt), exist_ok=True)
        os.makedirs(orphan_wt, exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", active_wt, self.head)
        _git(self.repo, "worktree", "add", "-q", "--detach", stale_wt, self.head)
        with open(os.path.join(orphan_wt, "junk.bin"), "wb") as handle:
            handle.write(b"0" * 4096)

        # Register active verifier in Redis for room-live.
        store.join_member(
            self.r, "room-live", "v-exec", role="verifier", workspace=active_wt, harness="claude", model="m",
        )
        store.touch_presence(self.r, "room-live", "v-exec")

        # Dry run reports stale + orphan, leaves everything untouched.
        code, data, _, err = self.run_gc("--dry-run", "--panels")
        self.assertEqual(code, 0, err)
        removed_paths = {x["path"] for x in data["removed"]}
        self.assertEqual(removed_paths, {stale_wt, orphan_wt})
        self.assertTrue(os.path.isdir(stale_wt) and os.path.isdir(orphan_wt) and os.path.isdir(active_wt))

        # Real run removes stale + orphan and keeps active_wt.
        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.lexists(stale_wt))
        self.assertFalse(os.path.lexists(orphan_wt))
        self.assertTrue(os.path.isdir(active_wt))
        listed = _git(self.repo, "worktree", "list", "--porcelain")
        self.assertNotIn(os.path.realpath(stale_wt), listed)
        self.assertIn(os.path.realpath(active_wt), listed)

    def test_gc_prunes_old_caches_and_keeps_recent_and_active_caches(self):
        old_cache = os.path.join(self.cache, "cargo", "old-repo-1111111111")
        recent_cache = os.path.join(self.cache, "cargo", "recent-repo-2222222222")
        active_id, _ = build_cache.repo_identity(self.repo)
        active_cache = os.path.join(self.cache, "cargo", active_id)

        for d in (old_cache, recent_cache, active_cache):
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "artifact.rlib"), "wb") as handle:
                handle.write(b"x" * 2048)
            stamp = os.path.join(d, build_cache.STAMP_FILE)
            with open(stamp, "wb"):
                pass

        old_ts = time.time() - 20 * 86400
        os.utime(os.path.join(old_cache, build_cache.STAMP_FILE), (old_ts, old_ts))
        os.utime(os.path.join(active_cache, build_cache.STAMP_FILE), (old_ts, old_ts))

        store.join_member(
            self.r, "room-live", "builder", role="builder", workspace=self.repo, harness="codex", model="m",
        )
        store.touch_presence(self.r, "room-live", "builder")

        code, data, _, err = self.run_gc("--caches", "--max-age", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["path"] for x in data["removed"]], [old_cache])
        self.assertFalse(os.path.lexists(old_cache))
        self.assertTrue(os.path.isdir(recent_cache), "recent cache is kept")
        self.assertTrue(os.path.isdir(active_cache), "active repo cache is kept even if stamp is old")

        # --all-caches removes recent_cache too, still keeping active_cache.
        code, data, _, err = self.run_gc("--caches", "--all-caches")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["path"] for x in data["removed"]], [recent_cache])
        self.assertFalse(os.path.lexists(recent_cache))
        self.assertTrue(os.path.isdir(active_cache))

    def test_gc_skips_panels_when_redis_down_unless_forced(self):
        stale_wt = os.path.join(self.state, "room-x", f"{panel_cmd.WORKTREE_PREFIX}offline-123456")
        os.makedirs(stale_wt, exist_ok=True)
        code, data, _, _ = self.run_gc("--panels", redis_obj="FAIL")
        self.assertEqual(code, 0)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(stale_wt))

        code, data, _, _ = self.run_gc("--panels", "--force", redis_obj="FAIL")
        self.assertEqual(code, 0)
        self.assertEqual([x["path"] for x in data["removed"]], [stale_wt])
        self.assertFalse(os.path.lexists(stale_wt))

    def test_gc_logs_prunes_only_old_inactive_rooms_and_protects_reserved_dirs(self):
        old_room = os.path.join(self.state, "old-room")
        live_pid_room = os.path.join(self.state, "pid-room")
        blocked_dir = os.path.join(self.state, "blocked")
        headroom_dir = os.path.join(self.state, ".headroom")
        for d in (old_room, live_pid_room, blocked_dir, headroom_dir):
            os.makedirs(d, exist_ok=True)
        old_log = os.path.join(old_room, "worker.log")
        with open(old_log, "w", encoding="utf-8") as handle:
            handle.write("done\n")
        pid_file = os.path.join(live_pid_room, "worker.pid")
        with open(pid_file, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
        block_file = os.path.join(blocked_dir, "claude.json")
        with open(block_file, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        headroom_file = os.path.join(headroom_dir, "cache.json")
        with open(headroom_file, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        old_ts = time.time() - 30 * 86400
        for p in (old_log, old_room, pid_file, live_pid_room, block_file, blocked_dir, headroom_file, headroom_dir):
            os.utime(p, (old_ts, old_ts))

        code, data, _, err = self.run_gc("--logs", "--max-age", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["path"] for x in data["removed"]], [old_room])
        self.assertFalse(os.path.lexists(old_room))
        self.assertTrue(os.path.isdir(live_pid_room))
        self.assertTrue(os.path.isdir(blocked_dir), "reserved blocked/ directory must never be pruned")
        self.assertTrue(os.path.isdir(headroom_dir), "reserved .headroom/ directory must never be pruned")


if __name__ == "__main__":
    unittest.main()
