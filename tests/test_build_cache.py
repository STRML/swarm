import json
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from thebees import build_cache, config, panel, worker


def _git(repo, *args):
    res = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(path):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    with open(os.path.join(path, "Cargo.toml"), "w", encoding="utf-8") as handle:
        handle.write('[package]\nname = "demo"\nversion = "0.1.0"\n')
    _git(path, "add", "Cargo.toml")
    _git(path, "commit", "-q", "-m", "init")


class BuildCacheConfigTests(unittest.TestCase):
    def test_defaults_when_omitted(self):
        parsed = build_cache.parse_config(None)
        self.assertEqual(parsed["enabled"], False)
        self.assertEqual(parsed["cargo"], True)
        self.assertEqual(parsed["sccache"], "auto")
        self.assertEqual(parsed["max_age_days"], build_cache.DEFAULT_MAX_AGE_DAYS)
        self.assertEqual(parsed["env"], {})

    def test_valid_config_normalization(self):
        parsed = build_cache.parse_config({
            "enabled": True,
            "dir": "~/custom-cache",
            "cargo": True,
            "sccache": True,
            "max_age_days": 7,
            "env": {"UV_CACHE_DIR": "{cache_dir}/uv/{repo_id}"},
        })
        self.assertTrue(parsed["enabled"])
        self.assertEqual(parsed["sccache"], "true")
        self.assertEqual(parsed["max_age_days"], 7.0)
        self.assertTrue(parsed["dir"].endswith("/custom-cache"))
        self.assertEqual(parsed["env"], {"UV_CACHE_DIR": "{cache_dir}/uv/{repo_id}"})

    def test_rejects_invalid_values_and_malformed_templates(self):
        for bad in (
            "yes",
            {"unknown": 1},
            {"enabled": "yes"},
            {"sccache": "maybe"},
            {"max_age_days": -1},
            {"max_age_days": True},
            {"max_age_days": float("nan")},
            {"max_age_days": float("inf")},
            {"dir": "   "},
            {"dir": "/tmp/bad\x00dir"},
            {"env": {"123BAD": "x"}},
            {"env": {"OK": 42}},
            {"env": {"BAD_EMPTY": "{}"}},
            {"env": {"BAD_POS": "{0}"}},
            {"env": {"BAD_ATTR": "{cache_dir.missing}"}},
            {"env": {"BAD_IDX": "{cache_dir[foo]}"}},
            {"env": {"BAD_KEY": "{unknown}"}},
            {"env": {"BAD_SPEC": "{cache_dir!r}"}},
            {"env": {"BAD_NUL": "{cache_dir}/x\x00y"}},
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                build_cache.parse_config(bad)

    def test_config_load_exposes_build_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.yaml")
            with open(cfg_path, "w", encoding="utf-8") as handle:
                handle.write("build_cache:\n  enabled: true\n  max_age_days: 5\n")
            loaded = config.load(cfg_path)
            self.assertTrue(loaded["build_cache"]["enabled"])
            self.assertEqual(loaded["build_cache"]["max_age_days"], 5.0)


class BuildCacheEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="thebees-bcache-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.tmp], check=False))
        self.repo = os.path.join(self.tmp, "my-rust-app")
        self.wt = os.path.join(self.tmp, "wt-feature")
        self.panel_wt = os.path.join(self.tmp, "panel-wt-main-abcdef012345")
        self.cache = os.path.join(self.tmp, "cache")
        _init_repo(self.repo)
        _git(self.repo, "worktree", "add", "-q", "-b", "feat/x", self.wt)
        _git(self.repo, "worktree", "add", "-q", "--detach", self.panel_wt)
        self.cfg = {"build_cache": build_cache.parse_config({"enabled": True, "dir": self.cache})}

    def test_same_repo_identity_across_primary_and_linked_worktree_and_timeout_fallback(self):
        id_main, slug_main = build_cache.repo_identity(self.repo)
        id_wt, slug_wt = build_cache.repo_identity(self.wt)
        self.assertEqual(id_main, id_wt)
        self.assertEqual(slug_main, "my-rust-app")
        self.assertEqual(slug_wt, "my-rust-app")

        with mock.patch.object(panel, "hardened_git", side_effect=subprocess.TimeoutExpired(["git"], 10)):
            with self.assertRaises(RuntimeError):
                build_cache.repo_identity(self.repo)
            self.assertEqual(build_cache.env_for_workspace(self.cfg, self.repo, base_env={}), ({}, []))
        non_git = os.path.join(self.tmp, "plain-project")
        os.makedirs(non_git, exist_ok=True)
        plain_id, plain_slug = build_cache.repo_identity(non_git)
        self.assertEqual(plain_slug, "plain-project")
        self.assertTrue(plain_id.startswith("plain-project-"))

    def test_cargo_target_dir_shared_for_builders_and_isolated_for_panel_worktrees(self):
        env_main, w_main = build_cache.env_for_workspace(self.cfg, self.repo, base_env={}, seat_kind="claude")
        env_wt, w_wt = build_cache.env_for_workspace(self.cfg, self.wt, base_env={}, seat_kind="claude")
        env_panel, w_panel = build_cache.env_for_workspace(self.cfg, self.panel_wt, base_env={}, seat_kind="claude")
        self.assertEqual(env_main["CARGO_TARGET_DIR"], env_wt["CARGO_TARGET_DIR"])
        self.assertEqual(w_main, [env_main["CARGO_TARGET_DIR"]])
        self.assertEqual(w_wt, w_main)
        self.assertTrue(os.path.isfile(os.path.join(env_main["CARGO_TARGET_DIR"], build_cache.STAMP_FILE)))
        self.assertTrue(os.path.isfile(os.path.join(self.cache, build_cache.CACHE_ROOT_MARKER)))
        self.assertNotEqual(env_panel["CARGO_TARGET_DIR"], env_main["CARGO_TARGET_DIR"])
        self.assertIn(os.sep + build_cache.PANEL_CACHE_SUBDIR + os.sep, env_panel["CARGO_TARGET_DIR"])
        self.assertEqual(w_panel, [env_panel["CARGO_TARGET_DIR"]])

    def test_respects_existing_env_cargo_configs_non_cargo_and_disable_switch(self):
        for var in ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET_DIR"):
            with self.subTest(var=var):
                env_set, w_set = build_cache.env_for_workspace(self.cfg, self.repo, base_env={var: "/custom/target"})
                self.assertNotIn("CARGO_TARGET_DIR", env_set)
                self.assertEqual(w_set, [])

        # Non-Cargo project does not get CARGO_TARGET_DIR.
        non_cargo = os.path.join(self.tmp, "plain-dir")
        os.makedirs(non_cargo)
        self.assertEqual(build_cache.env_for_workspace(self.cfg, non_cargo, base_env={}), ({}, []))

        with mock.patch.dict(os.environ, {"THEBEES_NO_BUILD_CACHE": "1"}):
            env_off, w_off = build_cache.env_for_workspace(self.cfg, self.repo, base_env={})
            self.assertEqual((env_off, w_off), ({}, []))

        # Standard table, dotted key, and quoted key in .cargo/config.toml are all honored.
        os.makedirs(os.path.join(self.wt, ".cargo"), exist_ok=True)
        cfg_file = os.path.join(self.wt, ".cargo", "config.toml")
        for body in (
            '[build]\ntarget-dir = "custom-target"\n',
            'build.target-dir = "custom-target"\n',
            '[build]\n"target-dir" = "custom-target"\n',
        ):
            with self.subTest(body=body):
                with open(cfg_file, "w", encoding="utf-8") as handle:
                    handle.write(body)
                env_pinned, w_pinned = build_cache.env_for_workspace(self.cfg, self.wt, base_env={})
                self.assertNotIn("CARGO_TARGET_DIR", env_pinned)
                self.assertEqual(w_pinned, [])

        # Parent-directory .cargo/config.toml is also honored.
        os.unlink(cfg_file)
        sub_pkg = os.path.join(self.wt, "subpkg")
        os.makedirs(sub_pkg)
        with open(os.path.join(sub_pkg, "Cargo.toml"), "w", encoding="utf-8") as handle:
            handle.write('[package]\nname = "sub"\nversion = "0.1.0"\n')
        with open(cfg_file, "w", encoding="utf-8") as handle:
            handle.write('[build]\ntarget-dir = "parent-target"\n')
        env_parent, w_parent = build_cache.env_for_workspace(self.cfg, sub_pkg, base_env={})
        self.assertNotIn("CARGO_TARGET_DIR", env_parent)
        self.assertEqual(w_parent, [])

    def test_sccache_auto_skips_codex_and_respects_existing_rustc_wrapper(self):
        with mock.patch("shutil.which", return_value="/usr/local/bin/sccache"):
            env_claude, _ = build_cache.env_for_workspace(self.cfg, self.repo, base_env={}, seat_kind="claude")
            env_codex, _ = build_cache.env_for_workspace(self.cfg, self.repo, base_env={}, seat_kind="codex")
            env_keep, _ = build_cache.env_for_workspace(
                self.cfg, self.repo, base_env={"RUSTC_WRAPPER": "/custom/wrapper"}, seat_kind="claude",
            )
        self.assertEqual(env_claude.get("RUSTC_WRAPPER"), "/usr/local/bin/sccache")
        self.assertNotIn("RUSTC_WRAPPER", env_codex)
        self.assertNotIn("RUSTC_WRAPPER", env_keep)

    def test_custom_env_template_expansion_respects_existing_and_blocks_traversal_and_symlinks(self):
        outside = os.path.join(self.tmp, "outside-target")
        os.makedirs(outside, exist_ok=True)
        cfg = {
            "build_cache": build_cache.parse_config({
                "enabled": True,
                "dir": self.cache,
                "cargo": False,
                "env": {
                    "CUSTOM_CACHE": "{cache_dir}/custom/{repo_id}",
                    "ESCAPE_DOTDOT": "{cache_dir}/../outside-target",
                    "ESCAPE_ROOT": "{cache_dir}",
                    "KEEP_EXISTING": "{cache_dir}/keep/{repo_id}",
                },
            })
        }
        env_out, writable = build_cache.env_for_workspace(
            cfg, self.repo, base_env={"KEEP_EXISTING": "/preset/path"},
        )
        repo_id, _ = build_cache.repo_identity(self.repo)
        expected = os.path.join(self.cache, "custom", repo_id)
        self.assertEqual(env_out["CUSTOM_CACHE"], expected)
        self.assertNotIn("KEEP_EXISTING", env_out)
        self.assertEqual(writable, [expected], "traversal and root paths must never be granted writable")
        self.assertTrue(os.path.isfile(os.path.join(expected, build_cache.STAMP_FILE)))
        self.assertFalse(os.path.exists(os.path.join(outside, build_cache.STAMP_FILE)))
        self.assertFalse(os.path.exists(os.path.join(self.cache, build_cache.STAMP_FILE)))

        # Intermediate directory symlink and .last_used stamp symlink must never be followed.
        sym_tool = os.path.join(self.cache, "symtool")
        os.symlink(outside, sym_tool)
        sym_cfg = {
            "build_cache": build_cache.parse_config({
                "enabled": True, "dir": self.cache, "cargo": False,
                "env": {"SYM_CACHE": "{cache_dir}/symtool/{repo_id}"},
            })
        }
        _, sym_writable = build_cache.env_for_workspace(sym_cfg, self.repo, base_env={})
        self.assertEqual(sym_writable, [])
        self.assertFalse(os.path.exists(os.path.join(outside, repo_id)))

        # Leaf .last_used symlink inside a valid cache dir must not touch outside file.
        victim = os.path.join(outside, "victim.txt")
        with open(victim, "w", encoding="utf-8") as handle:
            handle.write("untouched")
        os.utime(victim, (1000, 1000))
        stamp_path = os.path.join(expected, build_cache.STAMP_FILE)
        os.unlink(stamp_path)
        os.symlink(victim, stamp_path)
        self.assertFalse(build_cache._touch_stamp(expected, root=self.cache))
        self.assertEqual(os.stat(victim).st_mtime, 1000)

    def test_codex_seat_writable_dirs_isolated_local_env_and_non_bmp_unicode_path(self):
        unicode_cache = os.path.join(self.tmp, "cache \U0001f980")
        cfg = {
            "build_cache": build_cache.parse_config({
                "enabled": True,
                "dir": unicode_cache,
                "cargo": True,
                "env": {"OPENAI_CACHE_DIR": "{cache_dir}/openai/{repo_id}"},
            })
        }
        w = types.SimpleNamespace(
            agent="builder",
            room="r1",
            url="redis://127.0.0.1:6379/0",
            workspace=self.wt,
            cfg=cfg,
            seat={"kind": "codex", "local": True, "endpoint": "http://127.0.0.1:8080/v1"},
            model="local-model",
            effort="medium",
            compact_tokens=0,
            system_prompt=lambda: "sys",
        )
        with mock.patch.dict(os.environ, {"OPENAI_CACHE_DIR": "/outer/stripped"}, clear=False):
            os.environ.pop("CARGO_TARGET_DIR", None)
            os.environ.pop("CARGO_BUILD_TARGET_DIR", None)
            with mock.patch("thebees.isolate.prepare_codex_home", return_value=os.path.join(self.tmp, "codex-home")):
                argv_fresh, _, env_fresh = worker.codex_seat(w, "hello", "")
                argv_resume, _, env_resume = worker.codex_seat(w, "again", "sess-123")
        cargo_target = env_fresh["CARGO_TARGET_DIR"]
        openai_target = env_fresh["OPENAI_CACHE_DIR"]
        self.assertEqual(env_resume["CARGO_TARGET_DIR"], cargo_target)
        self.assertEqual(env_resume["OPENAI_CACHE_DIR"], openai_target)
        # Both dirs must appear in --add-dir even though outer OPENAI_CACHE_DIR was set before isolate.clean_env.
        add_indices = [i for i, a in enumerate(argv_fresh) if a == "--add-dir"]
        added = [argv_fresh[i + 1] for i in add_indices]
        self.assertEqual(added, [cargo_target, openai_target])
        # Resume TOML override must emit raw UTF-8 non-BMP characters, never JSON \uXXXX surrogate pairs.
        roots_arg = f"sandbox_workspace_write.writable_roots={json.dumps([cargo_target, openai_target], ensure_ascii=False)}"
        self.assertIn(roots_arg, argv_resume)
        self.assertNotIn("\\ud83e", roots_arg)

    def test_symlinked_cargo_config_honored_and_panel_slug_isolated(self):
        cfg = {
            "build_cache": build_cache.parse_config({
                "enabled": True,
                "dir": self.cache,
                "cargo": True,
                "env": {
                    "UV_CACHE_DIR": "{cache_dir}/uv/{repo_slug}",
                    "SHARED_CACHE_DIR": "{cache_dir}/uv/shared",
                },
            })
        }
        panel_wt = os.path.join(self.tmp, f"{build_cache.PANEL_WORKTREE_PREFIX}main-123456")
        _git(self.repo, "worktree", "add", "-q", "--detach", panel_wt, "HEAD")
        _, slug = build_cache.repo_identity(self.repo)
        real_cache = os.path.realpath(self.cache)
        env_builder, _ = build_cache.env_for_workspace(cfg, self.wt, base_env={})
        env_panel, _ = build_cache.env_for_workspace(cfg, panel_wt, base_env={})
        self.assertEqual(env_builder["UV_CACHE_DIR"], os.path.join(real_cache, "uv", slug))
        self.assertEqual(env_panel["UV_CACHE_DIR"], os.path.join(real_cache, build_cache.PANEL_CACHE_SUBDIR, "uv", slug))
        self.assertNotEqual(env_builder["UV_CACHE_DIR"], env_panel["UV_CACHE_DIR"])
        self.assertNotEqual(env_builder["SHARED_CACHE_DIR"], env_panel["SHARED_CACHE_DIR"])

        # Nested subdirectory inside a panel-wt-* checkout must also receive the isolated _panel cache.
        nested = os.path.join(panel_wt, "subproject")
        os.makedirs(nested, exist_ok=True)
        with open(os.path.join(nested, "Cargo.toml"), "w", encoding="utf-8") as handle:
            handle.write('[package]\nname = "sub"\nversion = "0.1.0"\n')
        env_nested, _ = build_cache.env_for_workspace(cfg, nested, base_env={})
        self.assertEqual(env_nested["UV_CACHE_DIR"], env_panel["UV_CACHE_DIR"])
        self.assertEqual(env_nested["CARGO_TARGET_DIR"], env_panel["CARGO_TARGET_DIR"])

        # Monorepo deeply nested Cargo.toml (depth > 3) is detected without a root Cargo.toml.
        mono = os.path.join(self.tmp, "monorepo")
        deep_crate = os.path.join(mono, "a", "b", "c", "d")
        os.makedirs(deep_crate, exist_ok=True)
        with open(os.path.join(deep_crate, "Cargo.toml"), "w", encoding="utf-8") as handle:
            handle.write('[package]\nname = "mono"\nversion = "0.1.0"\n')
        env_mono, _ = build_cache.env_for_workspace(cfg, mono, base_env={})
        self.assertIn("CARGO_TARGET_DIR", env_mono)

        # Literal and relative cache paths outside _panel are refused for panel verifiers.
        lit_cfg = {
            "build_cache": build_cache.parse_config({
                "enabled": True, "dir": self.cache, "cargo": False,
                "env": {
                    "LIT_CACHE": os.path.join(real_cache, "uv", "shared"),
                    "REL_CACHE": "../shared",
                },
            })
        }
        env_lit_builder, _ = build_cache.env_for_workspace(lit_cfg, self.wt, base_env={})
        env_lit_panel, _ = build_cache.env_for_workspace(lit_cfg, panel_wt, base_env={})
        self.assertIn("LIT_CACHE", env_lit_builder)
        self.assertIn("REL_CACHE", env_lit_builder)
        self.assertNotIn("LIT_CACHE", env_lit_panel, "panel verifier must never share literal non-_panel cache path")
        self.assertNotIn("REL_CACHE", env_lit_panel, "panel verifier must never share relative non-_panel cache path")

        # Non-zero git rev-parse exit in a git workspace skips cache injection instead of inventing a hash.
        bad_git = types.SimpleNamespace(returncode=128, stdout=b"", stderr=b"fatal")
        with mock.patch.object(panel, "hardened_git", return_value=bad_git):
            self.assertEqual(build_cache.env_for_workspace(cfg, self.repo, base_env={}), ({}, []))

        # Symlinked .cargo/config.toml pinning target-dir must suppress CARGO_TARGET_DIR injection.
        real_cfg = os.path.join(self.tmp, "shared-cargo-config.toml")
        with open(real_cfg, "w", encoding="utf-8") as handle:
            handle.write('[build]\ntarget-dir = "/opt/pinned-target"\n')
        dot_cargo = os.path.join(self.wt, ".cargo")
        os.makedirs(dot_cargo, exist_ok=True)
        os.symlink(real_cfg, os.path.join(dot_cargo, "config.toml"))
        env_pinned, _ = build_cache.env_for_workspace(cfg, self.wt, base_env={})
        self.assertNotIn("CARGO_TARGET_DIR", env_pinned)

        # Cache root reached through a symlinked parent directory (e.g. macOS /tmp or /var/folders) must work.
        real_parent = os.path.join(self.tmp, "real-parent")
        os.makedirs(real_parent, exist_ok=True)
        link_parent = os.path.join(self.tmp, "link-parent")
        os.symlink(real_parent, link_parent)
        sym_parent_cache = os.path.join(link_parent, "cache-root")
        sym_cfg = {"build_cache": build_cache.parse_config({"enabled": True, "dir": sym_parent_cache, "cargo": True})}
        env_sym, writable_sym = build_cache.env_for_workspace(sym_cfg, self.repo, base_env={}, touch=True)
        self.assertIn("CARGO_TARGET_DIR", env_sym)
        self.assertEqual(writable_sym, [env_sym["CARGO_TARGET_DIR"]])
        fds = build_cache.lock_workspace_caches(sym_cfg, self.repo)
        try:
            self.assertGreaterEqual(len(fds), 1, "LOCK_SH must be acquired even when cache root has a symlinked parent")
        finally:
            build_cache.release_cache_locks(fds)

        # Fail-closed: if a worker cannot acquire cache locks (e.g. FD exhaustion / OSError), no cache env is injected.
        w_stub = types.SimpleNamespace(
            agent="builder",
            room="r1",
            url="redis://127.0.0.1:6379/0",
            workspace=self.repo,
            cfg=sym_cfg,
            seat={"kind": "claude"},
            _cache_locks={},
        )
        w_stub._ensure_cache_locks = worker.Worker._ensure_cache_locks.__get__(w_stub, worker.Worker)
        with mock.patch.object(build_cache, "acquire_cache_locks", return_value=[]):
            env_fail, writable_fail = worker._base_env_with_cache(w_stub, "sid-1")
        self.assertNotIn("CARGO_TARGET_DIR", env_fail)
        self.assertEqual(writable_fail, [])


if __name__ == "__main__":
    unittest.main()
