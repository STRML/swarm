"""Permanent CI speed ratchets: guard against regressions in test-suite latency."""
import ast
import glob
import os
import tempfile
import unittest

try:
    from tests.conftest import parse_shard, partition_shard
    from tests.inproc_cli import _needs_subprocess, run_cli_inproc
except ModuleNotFoundError:
    from conftest import parse_shard, partition_shard
    from inproc_cli import _needs_subprocess, run_cli_inproc

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


class TestCIRatchet(unittest.TestCase):
    def test_no_testcase_subclass_accidentally_duplicates_parent_test_methods(self):
        """Concrete TestCase classes must not inherit test_* methods from another TestCase.

        Extract a non-TestCase mixin (like TokenSavingsE2EBase) for shared fixtures instead of
        subclassing a concrete TestCase and silently re-running its entire test suite.
        """
        classes = {}
        by_name = {}
        for path in sorted(glob.glob(os.path.join(TESTS_DIR, "test_*.py"))):
            rel = os.path.relpath(path, TESTS_DIR)
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=rel)
            for node in tree.body:
                if isinstance(node, ast.ClassDef):
                    tests = [
                        n.name
                        for n in node.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_")
                    ]
                    bases = [ast.unparse(b) for b in node.bases]
                    classes[(rel, node.name)] = (bases, tests)
                    by_name.setdefault(node.name, []).append((rel, bases, tests))

        duplicates = []
        for (rel, name), (bases, _) in sorted(classes.items()):
            for base in bases:
                short = base.split(".")[-1]
                for parent_rel, _, parent_tests in by_name.get(short, []):
                    if parent_tests:
                        duplicates.append(f"{rel}::{name} inherits {len(parent_tests)} tests from {parent_rel}::{short}")
        self.assertEqual(duplicates, [], "Accidental duplicate test inheritance:\n" + "\n".join(duplicates))

    def test_no_bare_http_serve_forever_without_short_poll_interval(self):
        """HTTPServer.serve_forever() defaults to poll_interval=0.5s, adding 0.5s per shutdown()."""
        offenders = []
        for path in sorted(glob.glob(os.path.join(TESTS_DIR, "*.py"))):
            rel = os.path.relpath(path, TESTS_DIR)
            if rel == os.path.basename(__file__):
                continue
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = ast.unparse(node.func)
                    if fn.endswith("Thread"):
                        target_kw = next((kw for kw in node.keywords if kw.arg == "target"), None)
                        if target_kw and "serve_forever" in ast.unparse(target_kw.value):
                            has_poll = any(
                                kw.arg == "kwargs" and "poll_interval" in ast.unparse(kw.value)
                                for kw in node.keywords
                            )
                            if not has_poll:
                                offenders.append(f"{rel}:{node.lineno}: {ast.unparse(node)}")
        self.assertEqual(offenders, [], "serve_forever threads missing poll_interval:\n" + "\n".join(offenders))

    def test_no_multi_second_blind_sleep_in_test_code(self):
        """Disallow literal time.sleep(>= 1.5) in test bodies; wait on conditions or shorten timeouts."""
        offenders = []
        for path in sorted(glob.glob(os.path.join(TESTS_DIR, "test_*.py"))):
            rel = os.path.relpath(path, TESTS_DIR)
            if rel == os.path.basename(__file__):
                continue
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = ast.unparse(node.func)
                    if fn.endswith("sleep") and node.args and isinstance(node.args[0], ast.Constant):
                        val = node.args[0].value
                        if isinstance(val, (int, float)) and val >= 1.5:
                            offenders.append(f"{rel}:{node.lineno}: {ast.unparse(node)}")
        self.assertEqual(offenders, [], "Multi-second blind sleeps found in tests:\n" + "\n".join(offenders))

    def test_shard_partition_is_exact_disjoint_and_balanced(self):
        items = [f"tests/test_{i // 10:02d}.py::Cls::test_{i:03d}" for i in range(137)]
        for total in (1, 2, 3, 4, 7):
            shards = [partition_shard(items, k, total) for k in range(1, total + 1)]
            combined = [x for shard in shards for x in shard]
            self.assertEqual(len(combined), len(items))
            self.assertEqual(set(combined), set(items))
            sizes = [len(shard) for shard in shards]
            self.assertLessEqual(max(sizes) - min(sizes), 1)
        for bad in ("", "0/4", "5/4", "1/0", "a/b", "1/2/3", "1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_shard(bad)
        self.assertEqual(parse_shard("2/4"), (2, 4))

    def test_inproc_cli_fidelity_and_subprocess_fallbacks(self):
        res = run_cli_inproc(["--version"])
        self.assertEqual(res.returncode, 0)
        self.assertIn("thebees", res.stdout)

        bad = run_cli_inproc(["--definitely-not-a-flag"])
        self.assertEqual(bad.returncode, 2)
        self.assertTrue(bad.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            before = os.getcwd()
            res_cwd = run_cli_inproc(["--version"], cwd=tmp)
            self.assertEqual(res_cwd.returncode, 0)
            self.assertEqual(os.getcwd(), before)

        self.assertTrue(_needs_subprocess(["headroom", "tee", "--", "true"], None))
        self.assertFalse(_needs_subprocess(["send", "--from", "headroom", "--to", "tee", "hi"], None))
        self.assertTrue(_needs_subprocess(["--version"], {"PYTHONPATH": "/tmp/other-pkg"}))

    def test_offline_cli_and_core_imports_do_not_eagerly_import_redis(self):
        """Lazy redis imports keep CLI startup and unit-test imports free of redis.asyncio (~45ms)."""
        import subprocess
        import sys

        src_dir = os.path.join(os.path.dirname(TESTS_DIR), "src")
        env = {**os.environ, "PYTHONPATH": src_dir}
        for expr in (
            "import sys, thebees.cli, thebees.store, thebees.worker; assert 'redis' not in sys.modules",
            "import sys; from thebees import cli; assert cli.main(['lenses']) == 0; assert 'redis' not in sys.modules",
        ):
            res = subprocess.run([sys.executable, "-c", expr], capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
