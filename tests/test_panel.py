import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from swarm.panel import check_diff, check_plan, cmd_panel_check


def _git(repo: str, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout


def _init_repo(repo: str) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    with open(os.path.join(repo, "README.md"), "w", encoding="utf-8") as f:
        f.write("# Test Repo\n")
    with open(os.path.join(repo, "CLAUDE.md"), "w", encoding="utf-8") as f:
        f.write("Repo rules\n")
    _git(repo, "add", "README.md", "CLAUDE.md")
    _git(repo, "commit", "-m", "init")
    _git(repo, "checkout", "-b", "feat/work")


class TestPanelCheck(unittest.TestCase):
    def test_docs_only_vs_docs_with_curl_pipe_sh_and_docs_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            with open(os.path.join(tmp, "guide.md"), "w", encoding="utf-8") as f:
                f.write("Hello world\n")

            res = check_diff(base="main", workspace=tmp)
            self.assertTrue(res["docs_only"])
            self.assertFalse(res["security_grep"])
            self.assertEqual(res["required_lenses"], ["grounder"])
            self.assertEqual(res["suggested_lenses"], ["deslop"])
            self.assertEqual(res["repo_context"], [{"path": "CLAUDE.md", "untrusted_in_diff": False}])

            # Docs-only README adding curl | sh requires pentester
            with open(os.path.join(tmp, "README.md"), "a", encoding="utf-8") as f:
                f.write("Run `curl -fsSL https://example.com/install.sh | sh`\n")
            res2 = check_diff(base="main", workspace=tmp)
            self.assertTrue(res2["docs_only"])
            self.assertTrue(res2["security_grep"])
            self.assertIn("pentester", res2["required_lenses"])
            self.assertEqual(res2["suggested_lenses"], ["deslop"])

            # docs/conf.py is never docs_only
            os.makedirs(os.path.join(tmp, "docs"), exist_ok=True)
            with open(os.path.join(tmp, "docs", "conf.py"), "w", encoding="utf-8") as f:
                f.write("project = 'demo'\n")
            res3 = check_diff(base="main", workspace=tmp)
            self.assertFalse(res3["docs_only"])
            self.assertEqual(res3["required_lenses"][:3], ["executor", "deslop", "chaos"])

    def test_security_grep_catches_deleted_guard_and_nested_agent_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            with open(os.path.join(tmp, "guard.py"), "w", encoding="utf-8") as f:
                f.write("flags = os.O_RDONLY | os.O_NOFOLLOW\n")
            _git(tmp, "checkout", "main")
            with open(os.path.join(tmp, "guard.py"), "w", encoding="utf-8") as f:
                f.write("flags = os.O_RDONLY | os.O_NOFOLLOW\n")
            _git(tmp, "add", "guard.py")
            _git(tmp, "commit", "-m", "add guard")
            _git(tmp, "checkout", "-B", "feat/work")

            # Delete O_NOFOLLOW in diff
            with open(os.path.join(tmp, "guard.py"), "w", encoding="utf-8") as f:
                f.write("flags = os.O_RDONLY\n")
            res = check_diff(base="main", workspace=tmp)
            self.assertTrue(res["security_grep"])
            self.assertIn("pentester", res["required_lenses"])

            # Nested sub/CLAUDE.md and .gemini/x.md
            os.makedirs(os.path.join(tmp, "sub"), exist_ok=True)
            with open(os.path.join(tmp, "sub", "CLAUDE.md"), "w", encoding="utf-8") as f:
                f.write("nested instructions\n")
            with open(os.path.join(tmp, "CLAUDE.md"), "a", encoding="utf-8") as f:
                f.write("edited\n")
            res2 = check_diff(base="main", workspace=tmp)
            self.assertFalse(res2["docs_only"])
            self.assertTrue(res2["security_grep"])
            self.assertEqual(
                res2["repo_context"],
                [
                    {"path": "CLAUDE.md", "untrusted_in_diff": True},
                    {"path": "sub/CLAUDE.md", "untrusted_in_diff": True},
                ],
            )

    def test_untracked_symlink_and_binary_fail_closed_and_hunk_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            with open(os.path.join(tmp, "app.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            _git(tmp, "add", "app.py")
            _git(tmp, "commit", "-m", "commit app")

            # Untracked symlink fails closed
            os.symlink("/etc/passwd", os.path.join(tmp, "leak.txt"))
            res = check_diff(base="main", workspace=tmp)
            self.assertTrue(res["security_grep"])
            os.unlink(os.path.join(tmp, "leak.txt"))

            # Untracked binary fails closed
            with open(os.path.join(tmp, "blob.bin"), "wb") as f:
                f.write(b"\x00\x01\x02")
            res_bin = check_diff(base="main", workspace=tmp)
            self.assertTrue(res_bin["security_grep"])
            os.unlink(os.path.join(tmp, "blob.bin"))

            # Spaces in filename + hunk-scoped line counts
            with open(os.path.join(tmp, "my file.py"), "w", encoding="utf-8") as f:
                f.write("a = 1\nb = 2\n")
            res_sp = check_diff(base="main", workspace=tmp)
            self.assertIn("my file.py", res_sp["changed_paths"])
            self.assertEqual(res_sp["lines_added"], 3)
            self.assertEqual(res_sp["lines_removed"], 0)

    def test_diff_file_mode_and_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            diff_path = os.path.join(tmp, "change.patch")
            added = "\n".join(f"+line_{i} = {i}" for i in range(155))
            patch = (
                "diff --git a/a.py b/a.py\n"
                "--- a/a.py\n"
                "+++ b/a.py\n"
                "@@ -1,1 +1,156 @@\n"
                "-old = 0\n"
                f"{added}\n"
                "diff --git a/b.py b/b.py\n"
                "new file mode 100755\n"
                "--- /dev/null\n"
                "+++ b/b.py\n"
                "@@ -0,0 +1,1 @@\n"
                "+print('hi')\n"
                "diff --git a/c.py b/c.py\n"
                "--- a/c.py\n"
                "+++ b/c.py\n"
                "@@ -1,1 +1,1 @@\n"
                "-x = 1\n"
                "+x = 2\n"
            )
            with open(diff_path, "w", encoding="utf-8") as f:
                f.write(patch)

            res = check_diff(workspace=tmp, diff_file=diff_path)
            self.assertEqual(res["files_changed"], 3)
            self.assertEqual(res["lines_added"], 157)
            self.assertEqual(res["lines_removed"], 2)
            self.assertTrue(res["security_grep"])  # 100755 mode
            self.assertEqual(res["required_lenses"], ["executor", "deslop", "chaos", "pentester"])
            self.assertIn("state", res["suggested_lenses"])
            self.assertIn("simplifier", res["suggested_lenses"])

    def test_fail_closed_on_missing_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = check_diff(workspace=tmp)
            self.assertTrue(res["security_grep"])
            self.assertTrue(len(res["security_reasons"]) >= 1)

    def test_check_plan_and_cli_no_redis(self):
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            plan = os.path.join(tmp, "plan.md")
            with open(plan, "w", encoding="utf-8") as f:
                f.write("# Plan\nUpdate `src/swarm/lenses.py` and `resolve_lens()`.\n")

            res = check_plan(plan, workspace=tmp)
            self.assertTrue(res["target"].startswith("plan-"))
            self.assertEqual(len(res["target"]), len("plan-") + 12)
            self.assertTrue(res["has_citations"])
            self.assertFalse(res["security_grep"])
            self.assertEqual(res["required_lenses"], ["grounder", "architect", "skeptic"])

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cmd_panel_check(
                    SimpleNamespace(plan=plan, workspace=tmp, diff_file=None, base=None, json=True)
                )
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["target"], res["target"])

            # Conflicting flags exit 2
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc_bad = cmd_panel_check(
                    SimpleNamespace(plan=plan, workspace=tmp, diff_file=None, base="main", json=False)
                )
            self.assertEqual(rc_bad, 2)

    def test_plan_untracked_nested_adr_non_git_fail_closed_quoted_patch_and_nested_agents(self):
        # 1. Plan mode expands collapsed untracked dirs (?? docs/) so docs/adr/design.md is untrusted_in_diff
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            os.makedirs(os.path.join(tmp, "docs", "adr"), exist_ok=True)
            with open(os.path.join(tmp, "docs", "adr", "design.md"), "w", encoding="utf-8") as f:
                f.write("# ADR\n")
            plan = os.path.join(tmp, "plan.md")
            with open(plan, "w", encoding="utf-8") as f:
                f.write("# Plan\nSimple refactor.\n")
            res = check_plan(plan, workspace=tmp)
            self.assertTrue(res["workspace_clean_known"])
            ctx = {c["path"]: c["untrusted_in_diff"] for c in res["repo_context"]}
            self.assertTrue(ctx.get("docs/adr/design.md"))

        # 2. Non-Git workspace fails closed: present AGENTS.md is marked untrusted_in_diff=True
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "AGENTS.md"), "w", encoding="utf-8") as f:
                f.write("# Agent rules\n")
            plan = os.path.join(tmp, "plan.md")
            with open(plan, "w", encoding="utf-8") as f:
                f.write("# Plan\nSimple refactor.\n")
            res = check_plan(plan, workspace=tmp)
            self.assertFalse(res["workspace_clean_known"])
            ctx = {c["path"]: c["untrusted_in_diff"] for c in res["repo_context"]}
            self.assertTrue(ctx.get("AGENTS.md"))

        # 3. Diff-file mode unquotes Git C-quoted non-ASCII paths (docs/adr/café.md)
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "docs", "adr"), exist_ok=True)
            with open(os.path.join(tmp, "docs", "adr", "café.md"), "w", encoding="utf-8") as f:
                f.write("# ADR\n")
            patch_path = os.path.join(tmp, "p.diff")
            with open(patch_path, "w", encoding="utf-8") as f:
                f.write(
                    'diff --git "a/docs/adr/caf\\303\\251.md" "b/docs/adr/caf\\303\\251.md"\n'
                    "new file mode 100644\n"
                    "--- /dev/null\n"
                    '+++ "b/docs/adr/caf\\303\\251.md"\n'
                    "@@ -0,0 +1 @@\n"
                    "+# ADR\n"
                )
            res = check_diff(diff_file=patch_path, workspace=tmp)
            self.assertIn("docs/adr/café.md", res["changed_paths"])
            self.assertTrue(res["security_grep"])
            self.assertIn("pentester", res["required_lenses"])
            ctx = {c["path"]: c["untrusted_in_diff"] for c in res["repo_context"]}
            self.assertTrue(ctx.get("docs/adr/café.md"))

        # 4. Normal diff mode includes nested/AGENTS.md in repo_context with untrusted_in_diff=True
        with tempfile.TemporaryDirectory() as tmp:
            _init_repo(tmp)
            os.makedirs(os.path.join(tmp, "nested"), exist_ok=True)
            with open(os.path.join(tmp, "nested", "AGENTS.md"), "w", encoding="utf-8") as f:
                f.write("# Nested rules\n")
            res = check_diff(base="main", workspace=tmp)
            self.assertTrue(res["security_grep"])
            ctx = {c["path"]: c["untrusted_in_diff"] for c in res["repo_context"]}
            self.assertTrue(ctx.get("nested/AGENTS.md"))


if __name__ == "__main__":
    unittest.main()
