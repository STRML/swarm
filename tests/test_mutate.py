import ast
import contextlib
import errno
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from thebees import mutate

SRC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")

REPORT_KEYS = {
    "version", "status", "base", "head", "dirty", "baseline_ok",
    "canary_killed", "canary_results", "summary", "mutants",
}
MUTANT_KEYS = {"id", "path", "line", "operator", "status"}
SUMMARY_KEYS = {"total", "killed", "survived", "timeout", "unverified"}

MOD_BASE = "def clamp(n):\n    return n\n"
MOD_FEATURE = textwrap.dedent(
    """\
    def allowed(age):
        if age >= 18:
            return True
        return False


    def bonus(points):
        if points > 100:
            return points + 10
        return points
    """
)
TEST_MOD = textwrap.dedent(
    """\
    import unittest

    from pkg.mod import allowed, bonus


    class ModTest(unittest.TestCase):
        def test_allowed(self):
            self.assertTrue(allowed(18))
            self.assertFalse(allowed(17))

        def test_bonus_low(self):
            self.assertEqual(bonus(5), 5)
    """
)
UNITTEST_CMD = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"]

CALC_FEATURE = 'def pick(n):\n    if n > 3:\n        return "big"\n    return "small"\n'
CHECK_PICK = "from calc import pick\nassert pick(1) == 'small'\n"


def _git(repo, *args):
    return subprocess.run(
        # a detached auto-maintenance after a commit would drop maintenance.lock into a workspace snapshot
        ["git", "-c", "maintenance.auto=false", "-C", repo, *args], capture_output=True, text=True, check=True
    ).stdout


def _write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _read(root, rel):
    with open(os.path.join(root, rel), encoding="utf-8", newline="") as handle:
        return handle.read()


_MUTATE_REPO_CACHE = {}
_MUTATE_BASE_TPL = None
_SYSTEM_TMP = tempfile.gettempdir()


def _make_repo(tmp, base_files, feature_files, commit=True, init_args=()):
    """A repo whose `main` holds base_files and whose `feat` branch adds feature_files."""
    global _MUTATE_BASE_TPL
    import atexit
    repo = os.path.join(tmp, "repo")
    if not init_args:
        key = (tuple(sorted(base_files.items())), tuple(sorted(feature_files.items())), bool(commit))
        cached = _MUTATE_REPO_CACHE.get(key)
        if cached is None:
            tpl_root = tempfile.mkdtemp(prefix="thebees-mut-tpl-", dir=_SYSTEM_TMP)
            atexit.register(shutil.rmtree, tpl_root, True)
            tpl_repo = os.path.join(tpl_root, "repo")
            if _MUTATE_BASE_TPL is None:
                base_root = tempfile.mkdtemp(prefix="thebees-mut-base-", dir=_SYSTEM_TMP)
                atexit.register(shutil.rmtree, base_root, True)
                base_repo = os.path.join(base_root, "repo")
                os.makedirs(base_repo)
                _git(base_repo, "init", "-b", "main")
                _git(base_repo, "config", "user.email", "test@example.com")
                _git(base_repo, "config", "user.name", "Test")
                _git(base_repo, "config", "commit.gpgsign", "false")
                _MUTATE_BASE_TPL = base_repo
            shutil.copytree(_MUTATE_BASE_TPL, tpl_repo)
            for rel, text in base_files.items():
                _write(tpl_repo, rel, text)
            _git(tpl_repo, "add", "-A")
            _git(tpl_repo, "commit", "-m", "base")
            _git(tpl_repo, "checkout", "-b", "feat")
            for rel, text in feature_files.items():
                _write(tpl_repo, rel, text)
            if commit:
                _git(tpl_repo, "add", "-A")
                _git(tpl_repo, "commit", "-m", "feature")
            _MUTATE_REPO_CACHE[key] = tpl_repo
            cached = tpl_repo
        shutil.copytree(cached, repo)
        return repo
    os.makedirs(repo)
    _git(repo, "init", "-b", "main", *init_args)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    for rel, text in base_files.items():
        _write(repo, rel, text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "feat")
    for rel, text in feature_files.items():
        _write(repo, rel, text)
    if commit:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "feature")
    return repo


def _src_layout_repo(tmp, commit=True):
    return _make_repo(
        tmp,
        {"src/pkg/__init__.py": "", "src/pkg/mod.py": MOD_BASE, "README.md": "# pkg\n"},
        {"src/pkg/mod.py": MOD_FEATURE, "tests/test_mod.py": TEST_MOD},
        commit=commit,
    )


def _calc_repo(tmp, check=CHECK_PICK, extra_base=None, extra_feature=None):
    base = {"calc.py": "def pick(n):\n    return n\n", **(extra_base or {})}
    feature = {"calc.py": CALC_FEATURE, "tests/check.py": check, **(extra_feature or {})}
    return _make_repo(tmp, base, feature)


def _snapshot(root):
    """Every path under root (including .git) with its mode and bytes or link target."""
    seen = {}
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(current, name)
            rel = os.path.relpath(path, root)
            info = os.lstat(path)
            if os.path.islink(path):
                seen[rel] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                seen[rel] = ("dir", info.st_mode)
            else:
                with open(path, "rb") as handle:
                    seen[rel] = ("file", info.st_mode, handle.read())
    return seen


def _statuses(report):
    return {(m["path"], m["line"], m["operator"]): m["status"] for m in report["mutants"]}


def _gone(pid, seconds=10.0):
    """True once pid is dead: no such process, or (Linux) a zombie its parent has not reaped yet."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        with contextlib.suppress(OSError), open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            if handle.read().rpartition(")")[2].split()[0] == "Z":
                return True
        time.sleep(0.05)
    return False


class ScratchCase(unittest.TestCase):
    """Each test gets a temp dir and a private scratch parent that must end empty."""

    def setUp(self):
        self.tmp = os.path.realpath(self.enterContext(tempfile.TemporaryDirectory()))
        self.scratch_parent = os.path.join(self.tmp, "scratch-parent")
        os.makedirs(self.scratch_parent)
        self.enterContext(mock.patch.object(tempfile, "tempdir", self.scratch_parent))

    def run_mutations(self, repo, test_cmd, **kwargs):
        kwargs.setdefault("base", "main")
        kwargs.setdefault("quiet", True)
        code, report = mutate.run_mutations(workspace=repo, test_cmd=test_cmd, **kwargs)
        self.assertEqual(os.listdir(self.scratch_parent), [], "scratch root was not removed")
        return code, report


if not hasattr(unittest.TestCase, "enterContext"):  # Python 3.10
    def _enter_context(self, manager):
        result = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return result

    ScratchCase.enterContext = _enter_context


class OperatorVocabularyTest(unittest.TestCase):
    def test_allowed_operators_are_the_closed_set(self):
        self.assertEqual(
            mutate.ALLOWED_OPERATORS,
            frozenset({
                ">=_to_>", ">_to_>=", "<=_to_<", "<_to_<=", "==_to_!=", "!=_to_==",
                "===_to_!==", "!==_to_===", "and_to_or", "or_to_and", "&&_to_||", "||_to_&&",
                "True_to_False", "False_to_True", "true_to_false", "false_to_true",
                "if_to_False", "if_to_True",
            }),
        )
        self.assertEqual(mutate.OPERATOR_RE.pattern, r"^[A-Za-z0-9_<>=!&|+*/%~^-]{1,32}$")
        for operator in mutate.ALLOWED_OPERATORS:
            self.assertRegex(operator, mutate.OPERATOR_RE)

    def test_target_paths_exclude_tests_docs_and_unknown_languages(self):
        for rel in ("src/pkg/mod.py", "app/main.ts", "lib/x.go", "inc/plugin.php", "a/b.rs"):
            self.assertTrue(mutate.is_target_path(rel), rel)
        for rel in (
            "tests/helpers.py", "src/tests/util.py", "test_mod.py", "src/test_mod.py",
            "pkg/mod_test.go", "ui/button.spec.ts", "ui/button.test.tsx",
            "README.md", "notes.txt", "docs/guide.rst", "manual.adoc", "LICENSE",
            "data.json", "Makefile", "style.css",
        ):
            self.assertFalse(mutate.is_target_path(rel), rel)
        for rel in ("README.md", "notes.txt", "data.json", "Makefile", "style.css"):
            self.assertEqual(mutate.extract_candidates(rel, "ok = a >= b and true\n"), [], rel)


def _operators(candidates):
    return [(c.line, c.operator) for c in candidates]


def _string_constants(tree):
    return sorted(
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


class PythonExtractionTest(unittest.TestCase):
    def assert_token_safe(self, source, candidates):
        """Oracle independent of tokenize: the AST changes, its string constants do not."""
        original = ast.parse(source)
        for candidate in candidates:
            self.assertIn(candidate.operator, mutate.ALLOWED_OPERATORS)
            mutated = ast.parse(mutate.mutated_source(source, candidate))
            self.assertEqual(_string_constants(original), _string_constants(mutated), candidate)
            self.assertNotEqual(ast.dump(original), ast.dump(mutated), candidate)

    def test_comments_strings_and_fstrings_are_never_mutated(self):
        source = textwrap.dedent(
            '''\
            """doc: a >= b and True"""
            x = "a == b and True"  # c >= d or False
            y = f"{x >= 1} and True"
            z = (a >= b
                 and c != d)  # trailing == comment
            w = """multi
            line <= True or False
            """
            '''
        )
        candidates = mutate.extract_candidates("m.py", source)
        self.assertEqual(_operators(candidates), [(4, ">=_to_>"), (5, "and_to_or"), (5, "!=_to_==")])
        self.assert_token_safe(source, candidates)

    def test_guards_comparisons_and_booleans_on_added_lines_only(self):
        source = textwrap.dedent(
            """\
            def allowed(age, vip):
                if age >= 18 or vip:
                    return True
                elif age < 0:
                    return False
                value = age if vip else 0
                return value <= 3
            """
        )
        everything = mutate.extract_candidates("m.py", source)
        self.assertEqual(
            sorted(_operators(everything)),
            sorted([
                (2, "if_to_False"), (2, "if_to_True"), (2, ">=_to_>"), (2, "or_to_and"),
                (3, "True_to_False"),
                (4, "if_to_False"), (4, "if_to_True"), (4, "<_to_<="),
                (5, "False_to_True"),
                (7, "<=_to_<"),
            ]),
        )
        self.assert_token_safe(source, everything)
        only_line_two = mutate.extract_candidates("m.py", source, {2})
        self.assertEqual({c.line for c in only_line_two}, {2})
        self.assertEqual(len(only_line_two), 4)

    def test_guard_replaces_the_whole_condition_and_respects_lambda_colons(self):
        source = (
            "if (lambda: 1)() and ready:\n    pass\nif lambda: 1:\n    pass\nif True:\n    pass\n"
            'if f":" == sep:\n    pass\n'
        )
        guards = {
            (c.line, c.operator): mutate.mutated_source(source, c).split("\n")[c.line - 1]
            for c in mutate.extract_candidates("m.py", source)
            if c.operator.startswith("if_to_")
        }
        self.assertEqual(
            guards,
            {
                (1, "if_to_False"): "if False:",
                (1, "if_to_True"): "if True:",
                (3, "if_to_False"): "if False:",
                (3, "if_to_True"): "if True:",
                (5, "if_to_False"): "if False:",
                (7, "if_to_False"): "if False:",
                (7, "if_to_True"): "if True:",
            },
        )

    def test_guard_spanning_lines_is_left_alone(self):
        source = "if (a >= 1 and\n        b):\n    pass\n"
        self.assertEqual(
            _operators(mutate.extract_candidates("m.py", source)), [(1, ">=_to_>"), (1, "and_to_or")]
        )

    def test_canary_lands_before_the_first_statement(self):
        source = '"""doc"""\nfrom __future__ import annotations\n\n\n@decorator\ndef f():\n    return 1 >= 0\n'
        (first,) = mutate.extract_candidates("m.py", source)
        canary = mutate._canary_source(source, first)
        self.assertEqual(
            canary.split("\n")[3:6], ["", 'raise RuntimeError("thebees-mutate-canary")', "@decorator"]
        )
        with self.assertRaisesRegex(RuntimeError, "thebees-mutate-canary"):
            exec(compile(canary, "m.py", "exec"), {})

    def test_selection_drops_mutants_that_no_longer_parse(self):
        texts = {"m.py": "x = a >= b\n", "a.js": "x = a >= b;\n"}
        good = mutate.extract_candidates("m.py", texts["m.py"])
        broken = mutate.Candidate("m.py", 1, 4, 5, "(", "==_to_!=", mutate.RANK_COMPARISON)
        unparsed = mutate.Candidate("a.js", 1, 4, 5, "(", "==_to_!=", mutate.RANK_COMPARISON)
        self.assertEqual(mutate._select([broken, *good, unparsed], texts, 5), [unparsed, *good])
        self.assertEqual(mutate._select([broken, *good, unparsed], texts, 1), [unparsed])

    def test_unparseable_python_yields_no_candidates(self):
        self.assertEqual(mutate.extract_candidates("m.py", "def broken(:\n    return a >= b\n"), [])

    def test_bare_carriage_returns_are_not_guessed_at(self):
        self.assertEqual(mutate.extract_candidates("m.py", "x = a >= b\ry = c >= d"), [])

    def test_random_modules_keep_strings_and_comments_intact(self):
        rng = random.Random(20261207)
        code = ["a >= b", "a > b", "a <= b", "a < b", "a == b", "a != b", "a and b", "a or b", "True", "False"]
        noise = ['"x >= y and True"', "'p != q or False'", '"""t == u"""', 'f"{a < b} or True"']
        comments = ["", "  # a >= b and True", "  # if x == y: return False"]
        for _ in range(150):
            lines = []
            placed = 0
            for index in range(rng.randint(1, 8)):
                kind = rng.randrange(4)
                if kind == 0:
                    lines.append(f"if {rng.choice(code)}:{rng.choice(comments)}")
                    lines.append(f"    v{index} = {rng.choice(noise)}")
                elif kind == 1:
                    lines.append(f"v{index} = ({rng.choice(code)}, {rng.choice(noise)}){rng.choice(comments)}")
                elif kind == 2:
                    lines.append(f"v{index} = {rng.choice(noise)}{rng.choice(comments)}")
                    continue
                else:
                    lines.append(f"# {rng.choice(code)} {rng.choice(noise)}")
                    continue
                placed += 1
            source = "\n".join(lines) + "\n"
            candidates = mutate.extract_candidates("m.py", source)
            self.assertGreaterEqual(len(candidates), placed, source)
            self.assert_token_safe(source, candidates)


def _mutated_lines(path, source):
    return [
        (c.line, c.operator, mutate.mutated_source(source, c).split("\n")[c.line - 1])
        for c in mutate.extract_candidates(path, source)
    ]


class MaskedExtractionTest(unittest.TestCase):
    def test_javascript_masks_strings_comments_and_matches_longest_token_first(self):
        source = "\n".join([
            "// a === b && true",
            'const s = "x !== y || false"; /* c >= d',
            "   still == comment */ const u = 'q != r';",
            "const t = `tpl ${a <= b} == `;",
            "if (a === b && c !== d) { return (x) => y >= 1; }",
            "ptr->flag <=> other; a <<= 2; b >>= 3; ok ||= true; z &&= w;",
            "const tpl = `line one",
            "  a >= b && ${c}`;",
            "",
        ])
        self.assertEqual(
            _mutated_lines("app.js", source),
            [
                (5, "===_to_!==", "if (a !== b && c !== d) { return (x) => y >= 1; }"),
                (5, "&&_to_||", "if (a === b || c !== d) { return (x) => y >= 1; }"),
                (5, "!==_to_===", "if (a === b && c === d) { return (x) => y >= 1; }"),
                (5, ">=_to_>", "if (a === b && c !== d) { return (x) => y > 1; }"),
                (6, "true_to_false", "ptr->flag <=> other; a <<= 2; b >>= 3; ok ||= false; z &&= w;"),
            ],
        )

    def test_php_masks_hash_comments_heredocs_and_inline_html(self):
        source = "\n".join([
            "<?php",
            "# $a == $b && true",
            '$sql = "SELECT * WHERE a >= 1 && b != 2";',
            "$note = 'it\\'s == here'; // x === y",
            "$doc = <<<EOT",
            "  heredoc a == b && true",
            "EOT;",
            "if ($a === $b || $c <=> $d) { $map = ['k' => $v->prop]; $true = 1; }",
            '$long = "SELECT a',
            '  WHERE b >= 1 && c == 2";',
            "?>",
            "<script>if (a && b === c) { ok = true; }</script>",
            "<?php if ($x != $y): ?>",
            "",
        ])
        self.assertEqual(
            [(line, operator) for line, operator, _ in _mutated_lines("inc/plugin.php", source)],
            [(8, "===_to_!=="), (8, "||_to_&&"), (13, "!=_to_==")],
        )

    def test_rust_lifetimes_chars_and_raw_strings(self):
        source = "\n".join([
            "fn pick<'a>(x: &'a str, y: &'a str) -> &'a str {",
            '    if x.len() >= y.len() && x != "a == b" { x } else { y }',
            "}",
            "let c = '='; let d = c == '>'; let e = '\\'';",
            'let raw = r#"a "x != y" b"#; let bytes = br"p == q"; let ok = raw.len() <= 3;',
            'let long = "first line',
            '    a != b && c";',
            "fn first(x: &'a str) -> bool { x.len() >= 1 }",
            "",
        ])
        self.assertEqual(
            [(line, operator) for line, operator, _ in _mutated_lines("src/lib.rs", source)],
            [
                (2, ">=_to_>"), (2, "&&_to_||"), (2, "!=_to_=="), (4, "==_to_!="), (5, "<=_to_<"),
                (8, ">=_to_>"),
            ],
        )

    def test_go_raw_strings_and_java_text_blocks(self):
        go = 's := `a == b \\`; if a != b && ok { return false }\n'
        self.assertEqual(
            [operator for _, operator, _ in _mutated_lines("main.go", go)],
            ["!=_to_==", "&&_to_||", "false_to_true"],
        )
        java = 'String q = """\n    WHERE a >= 1 && "b" == 2\n    """;\nboolean ok = a >= 1;\n'
        self.assertEqual(
            [(line, operator) for line, operator, _ in _mutated_lines("A.java", java)],
            [(4, ">=_to_>")],
        )
        script = 'const r = raw; const s = r"a" == r"b";\n'
        self.assertEqual([operator for _, operator, _ in _mutated_lines("a.js", script)], ["==_to_!="])

    def test_language_specific_literals_stay_language_specific(self):
        cases = {
            "a.js": 'const re = /"/;\nif (a >= b) {}\n',
            "a.tsx": "const t = <p>don't</p>;\nif (a >= b) {}\n",
            "a.c": 'const char *s = """";\nint ok = a >= b;\n',
            "a.php": '<?php\n$r#"\nif ($a >= $b) {}\n$y = "#";\n',
        }
        for path, source in cases.items():
            found = _operators(mutate.extract_candidates(path, source))
            self.assertEqual(found, [(source.split("\n").index(next(
                line for line in source.split("\n") if ">=" in line)) + 1, ">=_to_>")], path)

    def test_added_line_filter(self):
        source = "let a = x >= 1;\nlet b = y <= 2;\n"
        self.assertEqual(
            _operators(mutate.extract_candidates("a.ts", source, {2})), [(2, "<=_to_<")]
        )

    def test_random_lines_match_a_constructive_oracle(self):
        rng = random.Random(4242)
        code = [
            ("a >= b", 2, ">=", ">"), ("a <= b", 2, "<=", "<"), ("a == b", 2, "==", "!="),
            ("a != b", 2, "!=", "=="), ("a === b", 2, "===", "!=="), ("a !== b", 2, "!==", "==="),
            ("p && q", 2, "&&", "||"), ("p || q", 2, "||", "&&"),
            ("ok = true", 5, "true", "false"), ("ok = false", 5, "false", "true"),
            ("f = (x) => y", None, None, None), ("o->p", None, None, None), ("n <<= 1", None, None, None),
        ]
        noise = ['"a >= b && true"', "'x === y || false'", "/* p != q */", '"esc \\" == "']
        tails = ["", " // a !== b && true", " /* q <= r */"]
        for path, extra_tail in (("app.js", []), ("inc/plugin.php", [" # a == b || false"])):
            for _ in range(150):
                text = ""
                expected = []
                for _ in range(rng.randint(1, 6)):
                    if rng.random() < 0.4:
                        text += rng.choice(noise) + "; "
                        continue
                    fragment, offset, token, swap = rng.choice(code)
                    if token:
                        expected.append((len(text) + offset, len(text) + offset + len(token), swap))
                    text += fragment + "; "
                text += rng.choice(tails + extra_tail)
                source = f"<?php\n{text}\n" if path.endswith(".php") else f"\n{text}\n"
                got = [
                    (c.col, c.end, c.replacement)
                    for c in mutate.extract_candidates(path, source)
                ]
                self.assertEqual(got, expected, text)


class SrcLayoutTest(ScratchCase):
    def test_scratch_src_overrides_editable_path_and_reports_unguarded_branch(self):
        repo = _src_layout_repo(self.tmp)
        before = _snapshot(repo)
        with mock.patch.dict(os.environ, {"PYTHONPATH": os.path.join(repo, "src")}):
            code, report = self.run_mutations(repo, UNITTEST_CMD)
        self.assertEqual(_snapshot(repo), before, "workspace bytes changed")

        self.assertEqual(code, 1)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertEqual(report["version"], 1)
        self.assertEqual(report["status"], "survived")
        self.assertEqual(report["head"], _git(repo, "rev-parse", "HEAD").strip())
        self.assertEqual(report["base"], _git(repo, "rev-parse", "main").strip())
        self.assertIs(report["dirty"], False)
        self.assertIs(report["baseline_ok"], True)
        self.assertIs(report["canary_killed"], True)
        self.assertEqual(report["canary_results"], [{"path": "src/pkg/mod.py", "killed": True}])
        self.assertEqual(
            _statuses(report),
            {
                ("src/pkg/mod.py", 2, ">=_to_>"): "KILLED",
                ("src/pkg/mod.py", 2, "if_to_False"): "KILLED",
                ("src/pkg/mod.py", 2, "if_to_True"): "KILLED",
                ("src/pkg/mod.py", 3, "True_to_False"): "KILLED",
                ("src/pkg/mod.py", 4, "False_to_True"): "KILLED",
                ("src/pkg/mod.py", 8, ">_to_>="): "SURVIVED",
                ("src/pkg/mod.py", 8, "if_to_False"): "SURVIVED",
                ("src/pkg/mod.py", 8, "if_to_True"): "KILLED",
            },
        )
        self.assertEqual(
            report["summary"],
            {"total": 8, "killed": 6, "survived": 2, "timeout": 0, "unverified": 0},
        )
        self.assertEqual([m["id"] for m in report["mutants"]], [f"M{n}" for n in range(1, 9)])
        for mutant in report["mutants"]:
            self.assertEqual(set(mutant), MUTANT_KEYS)

    def test_cap_keeps_comparisons_ahead_of_boolean_flips_deterministically(self):
        repo = _src_layout_repo(self.tmp)
        first = self.run_mutations(repo, UNITTEST_CMD, max_mutants=2)
        second = self.run_mutations(repo, UNITTEST_CMD, max_mutants=2)
        self.assertEqual(first, second)
        self.assertEqual(
            [(m["line"], m["operator"]) for m in first[1]["mutants"]],
            [(2, ">=_to_>"), (8, ">_to_>=")],
        )

    def test_dirty_tree_reports_dirty_and_mutates_untracked_files(self):
        repo = _src_layout_repo(self.tmp, commit=False)
        _write(repo, "src/pkg/extra.py", "def over(n):\n    return n > 1\n")
        _write(repo, "tests/test_extra.py", textwrap.dedent(
            """\
            import unittest

            from pkg.extra import over


            class ExtraTest(unittest.TestCase):
                def test_over(self):
                    self.assertTrue(over(2))
                    self.assertFalse(over(1))
            """
        ))
        code, report = self.run_mutations(repo, UNITTEST_CMD, paths=["src/pkg/extra.py"])
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "all_killed")
        self.assertIs(report["dirty"], True)
        self.assertEqual(_statuses(report), {("src/pkg/extra.py", 2, ">_to_>="): "KILLED"})

    def test_paths_with_spaces_quotes_and_unicode_round_trip(self):
        odd = 'sp ace/na\u00efve "q".py'
        check = (
            "ns = {}\n"
            f"exec(open({odd!r}, encoding='utf-8').read(), ns)\n"
            "assert ns['over'](2) and not ns['over'](1)\n"
        )
        repo = _make_repo(
            self.tmp,
            {"README.md": "x\n"},
            {odd: "def over(n):\n    return n > 1\n", "tests/check.py": check},
        )
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertEqual(code, 0)
        self.assertEqual(report["canary_results"], [{"path": odd, "killed": True}])
        self.assertEqual(_statuses(report), {(odd, 2, ">_to_>="): "KILLED"})

    def test_renamed_file_only_mutates_its_changed_lines(self):
        body = "def over(n):\n    return n > 1\n\n\ndef under(n):\n    return n < 5\n" + "# pad\n" * 12
        repo = _make_repo(self.tmp, {"old.py": body}, {"tests/check.py": "import new\n"}, commit=False)
        _git(repo, "mv", "old.py", "new.py")
        _write(repo, "new.py", body.replace("n > 1", "n >= 1"))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "rename and edit")
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertEqual(_statuses(report), {("new.py", 2, ">=_to_>"): "SURVIVED"})
        self.assertEqual(code, 1)

    def test_path_filter_accepts_a_directory_prefix(self):
        repo = _make_repo(
            self.tmp,
            {"a/one.py": "x = 1\n", "b/two.py": "y = 1\n"},
            {"a/one.py": "x = 1 >= 0\n", "b/two.py": "y = 1 <= 2\n"},
        )
        code, report = self.run_mutations(repo, [sys.executable, "-c", "import a.one, b.two"], paths=["./b/"])
        self.assertEqual({m["path"] for m in report["mutants"]}, {"b/two.py"})
        self.assertEqual(report["canary_results"], [{"path": "b/two.py", "killed": True}])
        self.assertEqual(code, 1)


class CanaryProvenanceTest(ScratchCase):
    def test_file_loaded_from_external_package_is_unverified(self):
        test_both = textwrap.dedent(
            """\
            import unittest

            from pkga.a import over
            from pkgb.b import under


            class BothTest(unittest.TestCase):
                def test_over(self):
                    self.assertTrue(over(2))
                    self.assertFalse(over(1))

                def test_under(self):
                    self.assertTrue(under(0))
                    self.assertFalse(under(1))
            """
        )
        repo = _make_repo(
            self.tmp,
            {"src/pkga/__init__.py": "", "lib/pkgb/__init__.py": "", "README.md": "x\n"},
            {
                "src/pkga/a.py": "def over(n):\n    return n > 1\n",
                "lib/pkgb/b.py": "def under(n):\n    return n < 1\n",
                "tests/test_both.py": test_both,
            },
        )
        with mock.patch.dict(os.environ, {"PYTHONPATH": os.path.join(repo, "lib")}):
            code, report = self.run_mutations(repo, UNITTEST_CMD)
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "unverified")
        self.assertIs(report["baseline_ok"], True)
        self.assertIs(report["canary_killed"], False)
        self.assertEqual(
            report["canary_results"],
            [{"path": "lib/pkgb/b.py", "killed": False}, {"path": "src/pkga/a.py", "killed": True}],
        )
        self.assertEqual(
            _statuses(report),
            {
                ("lib/pkgb/b.py", 2, "<_to_<="): "UNVERIFIED",
                ("src/pkga/a.py", 2, ">_to_>="): "KILLED",
            },
        )
        self.assertEqual(
            report["summary"],
            {"total": 2, "killed": 1, "survived": 0, "timeout": 0, "unverified": 1},
        )

    def test_non_python_canary_breaks_the_file(self):
        check = textwrap.dedent(
            """\
            import sys
            text = open("web/app.js", encoding="utf-8").read()
            if "thebees-mutate-canary" in text or "limit > 3" in text:
                sys.exit(1)
            """
        )
        repo = _make_repo(
            self.tmp,
            {"web/app.js": "const limit = 3;\n"},
            {"web/app.js": "const limit = 3;\nconst ok = limit >= 3;\n", "tests/check.py": check},
        )
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertEqual(code, 0)
        self.assertEqual(report["canary_results"], [{"path": "web/app.js", "killed": True}])
        self.assertEqual(_statuses(report), {("web/app.js", 2, ">=_to_>"): "KILLED"})


class PristineRunTest(ScratchCase):
    def test_exclusive_fixture_does_not_fake_kills(self):
        check = (
            "import os\n"
            "os.close(os.open('fixture.lock', os.O_CREAT | os.O_EXCL | os.O_WRONLY))\n" + CHECK_PICK
        )
        repo = _calc_repo(self.tmp, check=check)
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertEqual(code, 1)
        self.assertIs(report["baseline_ok"], True)
        self.assertEqual(
            _statuses(report),
            {
                ("calc.py", 2, ">_to_>="): "SURVIVED",
                ("calc.py", 2, "if_to_False"): "SURVIVED",
                ("calc.py", 2, "if_to_True"): "KILLED",
            },
        )
        self.assertFalse(os.path.exists(os.path.join(repo, "fixture.lock")))

    def test_relative_test_command_resolves_against_the_workspace(self):
        repo = _calc_repo(self.tmp, extra_base={".gitignore": ".tools/\n"})
        runner = os.path.join(repo, ".tools", "run-checks")
        _write(repo, ".tools/run-checks", f"#!/bin/sh\nexec '{sys.executable}' tests/check.py\n")
        os.chmod(runner, 0o755)
        code, report = self.run_mutations(repo, [".tools/run-checks"])
        self.assertIs(report["baseline_ok"], True)
        self.assertEqual(code, 1)
        self.assertEqual(_statuses(report)[("calc.py", 2, "if_to_True")], "KILLED")

    def test_bare_command_name_is_a_path_lookup(self):
        repo = _calc_repo(self.tmp)
        _write(repo, "sh", "#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(repo, "sh"), 0o755)
        _git(repo, "add", "sh")
        _git(repo, "commit", "-m", "decoy sh in the workspace root")
        command = ["sh", "-c", f"exec '{sys.executable}' tests/check.py"]
        code, report = self.run_mutations(repo, command, max_mutants=1)
        self.assertEqual((code, report["baseline_ok"]), (1, True))

    def test_child_env_is_an_allowlist_with_advisory_agent(self):
        seen = os.path.join(self.tmp, "seen.json")
        dump = (
            "import json, os, sys\n"
            "json.dump({'env': dict(os.environ), 'cwd': os.getcwd(),"
            " 'tmp_is_dir': os.path.isdir(os.environ['TMPDIR'])}, open(sys.argv[1], 'w'))\n"
        )
        repo = _calc_repo(self.tmp, extra_feature={"src/keep.py": "x = 1\n"})
        hostile = {
            "THEBEES_ROOM": "room", "THEBEES_REDIS_URL": "redis://x", "THEBEES_AGENT_TOKEN": "t",
            "AWS_SECRET_ACCESS_KEY": "hunter2", "GITHUB_TOKEN": "ghp_x", "PYTHONPATH": "/ext/site",
            "LANG": "C.UTF-8",
        }
        with mock.patch.dict(os.environ, hostile):
            os.environ.pop("THEBEES_AGENT", None)
            os.environ.pop("SWARM_AGENT", None)
            code, report = self.run_mutations(repo, [sys.executable, "-c", dump, seen])
        self.assertEqual(code, 2, "a command that ignores the code cannot kill the canary")
        self.assertEqual(report["status"], "unverified")
        with open(seen, encoding="utf-8") as handle:
            child = json.load(handle)
        env, cwd = child["env"], child["cwd"]
        thebees_vars = {k: v for k, v in env.items() if k.startswith("THEBEES_")}
        self.assertEqual(list(thebees_vars), ["THEBEES_AGENT"])
        self.assertRegex(thebees_vars["THEBEES_AGENT"], r"^mutate-[0-9a-f]{8}$")
        self.assertEqual(env.get("SWARM_AGENT"), thebees_vars["THEBEES_AGENT"])
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertEqual(env["LANG"], "C.UTF-8")
        self.assertEqual(env["HOME"], os.environ["HOME"])
        self.assertEqual(env["PYTHONPATH"].split(os.pathsep), [f"{cwd}/src", cwd, "/ext/site"])
        self.assertRegex(os.path.relpath(cwd, self.scratch_parent), r"^thebees-mutate-[^/]+/run-\d+$")
        self.assertTrue(env["TMPDIR"].startswith(os.path.dirname(cwd) + os.sep))
        self.assertTrue(child["tmp_is_dir"])
        self.assertFalse(os.path.exists(cwd))


class StagingTest(ScratchCase):
    def test_mid_staging_edit_sets_dirty(self):
        repo = _src_layout_repo(self.tmp)
        with mock.patch.object(mutate, "_git", wraps=mutate._git) as git:
            code, report = self.run_mutations(repo, UNITTEST_CMD, max_mutants=1)
        self.assertIs(report["dirty"], False)
        self.assertNotIn("hash-object", [call.args[1] for call in git.call_args_list])

        real_stage = mutate._stage_tree
        original = _read(repo, "src/pkg/mod.py")

        def racing_stage(workspace, stage):
            _write(repo, "src/pkg/mod.py", original + "\n\ndef injected():\n    return 1\n")
            try:
                return real_stage(workspace, stage)
            finally:
                _write(repo, "src/pkg/mod.py", original)

        with mock.patch.object(mutate, "_stage_tree", racing_stage):
            code, report = self.run_mutations(repo, UNITTEST_CMD, max_mutants=1)
        self.assertEqual(_git(repo, "status", "--porcelain"), "")
        self.assertIs(report["dirty"], True)
        self.assertEqual(report["head"], _git(repo, "rev-parse", "HEAD").strip())

    def test_edit_landing_after_staging_sets_dirty(self):
        repo = _src_layout_repo(self.tmp)
        real_stage = mutate._stage_tree

        def late_edit(workspace, stage):
            staged = real_stage(workspace, stage)
            _write(repo, "README.md", "# changed after staging\n")
            return staged

        with mock.patch.object(mutate, "_stage_tree", late_edit):
            code, report = self.run_mutations(repo, UNITTEST_CMD, max_mutants=1)
        self.assertIs(report["dirty"], True)

    def test_commit_landing_mid_staging_sets_dirty(self):
        repo = _src_layout_repo(self.tmp)
        real_stage = mutate._stage_tree
        head = _git(repo, "rev-parse", "HEAD").strip()

        def racing_commit(workspace, stage):
            _git(repo, "commit", "--allow-empty", "-m", "lands mid-staging")
            return real_stage(workspace, stage)

        with mock.patch.object(mutate, "_stage_tree", racing_commit):
            code, report = self.run_mutations(repo, UNITTEST_CMD, max_mutants=1)
        self.assertEqual(report["head"], head)
        self.assertNotEqual(_git(repo, "rev-parse", "HEAD").strip(), head)
        self.assertIs(report["dirty"], True)

    def test_mode_only_change_is_dirty(self):
        repo = _src_layout_repo(self.tmp)
        os.chmod(os.path.join(repo, "README.md"), 0o755)
        self.assertNotEqual(_git(repo, "status", "--porcelain"), "")
        code, report = self.run_mutations(repo, UNITTEST_CMD, max_mutants=1)
        self.assertIs(report["dirty"], True)

    def test_file_vanishing_mid_staging_sets_dirty(self):
        repo = _src_layout_repo(self.tmp)
        real_stage = mutate._stage_tree
        readme = _read(repo, "README.md")

        def racing_stage(workspace, stage):
            os.unlink(os.path.join(repo, "README.md"))
            try:
                return real_stage(workspace, stage)
            finally:
                _write(repo, "README.md", readme)

        with mock.patch.object(mutate, "_stage_tree", racing_stage):
            code, report = self.run_mutations(repo, UNITTEST_CMD, max_mutants=1)
        self.assertIs(report["dirty"], True)

    def test_clean_filtered_checkout_is_not_dirty(self):
        repo = _calc_repo(
            self.tmp,
            extra_base={".gitattributes": "*.bat text eol=crlf\n", "run.bat": "echo one\necho two\n"},
        )
        os.unlink(os.path.join(repo, "run.bat"))
        _git(repo, "checkout", "--", "run.bat")
        with open(os.path.join(repo, "run.bat"), "rb") as handle:
            self.assertIn(b"\r\n", handle.read())
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertIs(report["dirty"], False)

    def test_symlinks_are_never_staged_or_mutated(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        _write(outside, "secret.py", "TOKEN = 1 >= 0\n")
        check = textwrap.dedent(
            """\
            import os, sys
            for name in ("secret-link", "linkdir", "evil.py"):
                if os.path.lexists(name):
                    sys.exit(f"staged a symlink: {name}")
            """
        ) + CHECK_PICK
        repo = _calc_repo(self.tmp, check=check)
        os.symlink(os.path.join(outside, "secret.py"), os.path.join(repo, "secret-link"))
        os.symlink(os.path.join(outside, "secret.py"), os.path.join(repo, "evil.py"))
        os.symlink(outside, os.path.join(repo, "linkdir"))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "links")
        before = _snapshot(outside)
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertIs(report["baseline_ok"], True)
        self.assertIs(report["dirty"], False)
        self.assertEqual({m["path"] for m in report["mutants"]}, {"calc.py"})
        self.assertEqual(_snapshot(outside), before)

    def test_directory_swapped_for_a_symlink_is_skipped(self):
        outside = os.path.join(self.tmp, "outside")
        _write(outside, "f.py", "LEAK = True\n")
        repo = _make_repo(self.tmp, {"d/f.py": "x = 1\n", "keep.py": "y = 2\n"}, {"other.py": "z = 3\n"})
        os.unlink(os.path.join(repo, "d", "f.py"))
        os.rmdir(os.path.join(repo, "d"))
        os.symlink(outside, os.path.join(repo, "d"))
        stage = os.path.join(self.tmp, "stage")
        staged = mutate._stage_tree(repo, stage)
        self.assertEqual(staged, {"keep.py", "other.py"})
        self.assertEqual(sorted(os.listdir(stage)), ["keep.py", "other.py"])

    def test_gitlinks_and_fifos_are_skipped(self):
        repo = _make_repo(self.tmp, {"keep.py": "y = 2\n"}, {"other.py": "z = 3\n"})
        inner = os.path.join(repo, "sub")
        os.makedirs(inner)
        _git(inner, "init", "-b", "main")
        _write(inner, "inner.py", "LEAK = True\n")
        _git(inner, "add", "inner.py")
        _git(inner, "-c", "user.email=t@example.com", "-c", "user.name=T", "-c", "commit.gpgsign=false",
             "commit", "-m", "inner")
        _git(repo, "add", "sub")
        self.assertIn("160000", _git(repo, "ls-files", "--stage", "sub"))
        stage = os.path.join(self.tmp, "stage")
        self.assertEqual(mutate._stage_tree(repo, stage), {"keep.py", "other.py"})
        self.assertEqual(sorted(os.listdir(stage)), ["keep.py", "other.py"])

        os.mkfifo(os.path.join(repo, "pipe"))
        root_fd = os.open(repo, os.O_RDONLY)
        try:
            self.assertIsNone(mutate._stage_file(root_fd, "pipe", os.path.join(stage, "pipe"), 1024))
        finally:
            os.close(root_fd)
        self.assertFalse(os.path.exists(os.path.join(stage, "pipe")))

    def test_sha256_repository_binds_cleanly(self):
        repo = _make_repo(
            self.tmp,
            {"calc.py": "def pick(n):\n    return n\n"},
            {"calc.py": CALC_FEATURE, "tests/check.py": CHECK_PICK},
            init_args=("--object-format=sha256",),
        )
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertEqual(code, 1)
        self.assertEqual(len(report["head"]), 64)
        self.assertEqual(report["head"], _git(repo, "rev-parse", "HEAD").strip())
        self.assertIs(report["dirty"], False)

    @unittest.skipIf(os.geteuid() == 0, "root reads files regardless of mode")
    def test_unreadable_listed_file_fails_closed(self):
        repo = _calc_repo(self.tmp)
        _write(repo, "locked.txt", "secret\n")
        os.chmod(os.path.join(repo, "locked.txt"), 0)
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertEqual(code, 2)
        self.assertIn("cannot read a listed workspace file", report["error"])

    def test_file_and_byte_caps_fail_closed(self):
        repo = _calc_repo(self.tmp)
        check = [sys.executable, "tests/check.py"]
        total = sum(os.path.getsize(os.path.join(repo, rel)) for rel in ("calc.py", "tests/check.py"))
        with mock.patch.object(mutate, "MAX_FILES", 1):
            code, report = self.run_mutations(repo, check)
        self.assertEqual(code, 2)
        self.assertIn("files", report["error"])
        with mock.patch.object(mutate, "MAX_BYTES", total - 1):
            code, report = self.run_mutations(repo, check)
        self.assertEqual(code, 2)
        self.assertIn("bytes", report["error"])
        with mock.patch.object(mutate, "MAX_FILES", 2), mock.patch.object(mutate, "MAX_BYTES", total):
            code, report = self.run_mutations(repo, check, max_mutants=1)
        self.assertEqual((code, report["baseline_ok"]), (1, True))

    def test_unsafe_listed_paths_are_refused(self):
        root_fd = os.open(self.tmp, os.O_RDONLY)
        try:
            for rel in ("../x", "/etc/passwd", "a//b", "./a", "a/..", ""):
                with self.assertRaises(mutate.MutateError, msg=rel):
                    os.close(mutate._open_under(root_fd, rel, os.O_RDONLY))
        finally:
            os.close(root_fd)


class NoCandidatesTest(ScratchCase):
    def test_docs_and_tests_only_diff_skips_staging_and_baseline(self):
        repo = _make_repo(
            self.tmp,
            {"README.md": "# x\n", "src/pkg/mod.py": MOD_BASE},
            {"README.md": "# x\n\nIf a >= b and True.\n", "tests/test_mod.py": "assert 1 >= 0\n"},
        )
        with mock.patch.object(mutate, "_stage_tree", side_effect=AssertionError("staged a docs-only diff")):
            code, report = self.run_mutations(repo, ["false"])
        self.assertEqual(code, 0)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertEqual(report["status"], "no_candidates")
        self.assertIs(report["baseline_ok"], True)
        self.assertIs(report["canary_killed"], True)
        self.assertEqual(report["mutants"], [])
        self.assertEqual(report["canary_results"], [])
        self.assertEqual(
            report["summary"],
            {"total": 0, "killed": 0, "survived": 0, "timeout": 0, "unverified": 0},
        )
        self.assertIs(report["dirty"], False)

    def test_code_diff_without_mutable_tokens_skips_baseline(self):
        repo = _make_repo(self.tmp, {"conf.py": "x = 1\n"}, {"conf.py": "x = 2\n# a >= b\n"})
        code, report = self.run_mutations(repo, ["false"])
        self.assertEqual((code, report["status"]), (0, "no_candidates"))
        self.assertEqual((report["baseline_ok"], report["canary_killed"]), (True, True))

    def test_oversized_binary_and_non_utf8_targets_are_not_mutated(self):
        repo = _make_repo(
            self.tmp,
            {"README.md": "x\n"},
            {
                "big.js": "let ok = a >= b;\n" * (mutate.MAX_TARGET_BYTES // 17 + 1),
                "edge.js": "// pad\n" * 10,
            },
            commit=False,
        )
        with open(os.path.join(repo, "latin.js"), "wb") as handle:
            handle.write(b"let caf\xe9 = a >= b;\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "feature")
        _write(repo, "untracked-nul.js", "let ok = a >= b;\0\n")
        code, report = self.run_mutations(repo, ["false"])
        self.assertEqual((code, report["status"]), (0, "no_candidates"))
        self.assertIs(report["dirty"], True)

    def test_target_size_limit_is_inclusive(self):
        text = "let ok = a >= b;\n"
        _write(self.tmp, "stage/f.js", text)
        stage = os.path.join(self.tmp, "stage")
        with mock.patch.object(mutate, "MAX_TARGET_BYTES", len(text)):
            self.assertEqual(mutate._staged_text(stage, "f.js"), text)
        with mock.patch.object(mutate, "MAX_TARGET_BYTES", len(text) - 1):
            self.assertIsNone(mutate._staged_text(stage, "f.js"))

    def test_symlink_replaced_by_a_file_is_not_mutated(self):
        repo = _make_repo(self.tmp, {"real.py": "x = 1\n"}, {}, commit=False)
        os.symlink("real.py", os.path.join(repo, "link.py"))
        _git(repo, "add", "link.py")
        _git(repo, "commit", "-m", "link")
        base = _git(repo, "rev-parse", "HEAD").strip()
        os.unlink(os.path.join(repo, "link.py"))
        _write(repo, "link.py", "def over(n):\n    return n > 1\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", "typechange")
        code, report = self.run_mutations(repo, ["false"], base=base)
        self.assertEqual((code, report["status"]), (0, "no_candidates"))


class FailureTest(ScratchCase):
    def test_failing_baseline_exits_two_without_running_mutants(self):
        repo = _calc_repo(self.tmp)
        code, report = self.run_mutations(repo, [sys.executable, "-c", "raise SystemExit(3)"])
        self.assertEqual(code, 2)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertIs(report["baseline_ok"], False)
        self.assertEqual(report["status"], "unverified")
        self.assertEqual({m["status"] for m in report["mutants"]}, {"UNVERIFIED"})
        self.assertEqual(report["summary"]["unverified"], report["summary"]["total"])

    def test_baseline_failure_tail_is_printed_sanitized_unless_quiet(self):
        repo = _calc_repo(self.tmp)
        noisy = [sys.executable, "-c", "import sys; print('why \\x1b[31mred'); sys.exit(1)"]
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.run_mutations(repo, noisy, quiet=False)
        self.assertIn("why ?[31mred", stderr.getvalue())
        self.assertNotIn("\x1b", stderr.getvalue())
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.run_mutations(repo, noisy, quiet=True)
        self.assertEqual(stderr.getvalue(), "")

    def test_invalid_arguments_and_repos_exit_two(self):
        repo = _calc_repo(self.tmp)
        cases = [
            dict(workspace=repo, base="--output=/tmp/x", test_cmd=["true"]),
            dict(workspace=repo, base="no-such-ref", test_cmd=["true"]),
            dict(workspace=repo, base="main", test_cmd=[]),
            dict(workspace=repo, base="main", test_cmd=["true"], max_mutants=0),
            dict(workspace=repo, base="main", test_cmd=["true"], timeout=0),
            dict(workspace=os.path.join(repo, "tests"), base="main", test_cmd=["true"]),
            dict(workspace=self.scratch_parent, base="main", test_cmd=["true"]),
            dict(workspace=repo, base="main", test_cmd=["/no/such/binary-for-thebees-mutate"]),
        ]
        for kwargs in cases:
            code, report = mutate.run_mutations(quiet=True, **kwargs)
            self.assertEqual(code, 2, kwargs)
            self.assertTrue(report["error"], kwargs)
            self.assertEqual(os.listdir(self.scratch_parent), [])
        for base in ("--output=/tmp/x", "--fork-point", "-h"):
            code, report = mutate.run_mutations(workspace=repo, base=base, test_cmd=["true"], quiet=True)
            self.assertEqual((code, report["error"]), (2, "--base must be a ref, not an option"))

    def test_progress_notes_are_on_by_default(self):
        repo = _calc_repo(self.tmp)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            mutate.run_mutations(
                workspace=repo, base="main", max_mutants=1, test_cmd=[sys.executable, "tests/check.py"]
            )
        self.assertIn("thebees mutate: canary calc.py killed\n", stderr.getvalue())
        self.assertIn("thebees mutate: calc.py:2 >_to_>= SURVIVED\n", stderr.getvalue())

    def test_scratch_io_failure_exits_two_not_one(self):
        repo = _calc_repo(self.tmp)
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        with mock.patch.object(mutate.shutil, "copytree", side_effect=full):
            code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"])
        self.assertEqual(code, 2)
        self.assertIn("scratch I/O failed", report["error"])

    def test_base_defaults_to_main(self):
        repo = _calc_repo(self.tmp)
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"], base=None)
        self.assertEqual(report["base"], _git(repo, "rev-parse", "main").strip())


HANG_CHECK = textwrap.dedent(
    """\
    import subprocess, sys, time

    from calc import ready

    if not ready(1):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
        with open(sys.argv[1], "a") as handle:
            handle.write(f"{child.pid}\\n")
        time.sleep(300)
    """
)


class ProcessGroupTest(ScratchCase):
    def test_timeout_kills_grandchild_holding_stdout_and_returns_promptly(self):
        pids = os.path.join(self.tmp, "pids")
        repo = _make_repo(
            self.tmp,
            {"calc.py": "def ready(n):\n    return n\n"},
            {"calc.py": "def ready(n):\n    return n >= 1\n", "tests/check.py": HANG_CHECK},
        )
        before = _snapshot(repo)
        started = time.monotonic()
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py", pids], timeout=0.5)
        elapsed = time.monotonic() - started
        self.assertEqual(_snapshot(repo), before)
        self.assertLess(elapsed, 60.0)
        self.assertEqual(code, 1)
        self.assertEqual(report["status"], "survived")
        self.assertEqual(_statuses(report), {("calc.py", 2, ">=_to_>"): "TIMEOUT"})
        self.assertEqual(report["summary"]["timeout"], 1)
        with open(pids, encoding="utf-8") as handle:
            grandchildren = [int(line) for line in handle.read().split()]
        self.assertEqual(len(grandchildren), 1)
        self.assertTrue(_gone(grandchildren[0]), "grandchild survived the timeout")

    def test_exited_child_with_lingering_grandchild_is_not_a_timeout(self):
        linger = (
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        )
        repo = _calc_repo(self.tmp, check=linger + CHECK_PICK)
        started = time.monotonic()
        code, report = self.run_mutations(repo, [sys.executable, "tests/check.py"], timeout=120.0)
        self.assertLess(time.monotonic() - started, 60.0)
        self.assertIs(report["baseline_ok"], True)
        self.assertEqual(_statuses(report)[("calc.py", 2, ">_to_>=")], "SURVIVED")

    def test_baseline_timeout_exits_two(self):
        repo = _calc_repo(self.tmp)
        code, report = self.run_mutations(
            repo, [sys.executable, "-c", "import time; time.sleep(300)"], timeout=1.0
        )
        self.assertEqual(code, 2)
        self.assertIs(report["baseline_ok"], False)

    def test_sigterm_kills_the_child_group_and_removes_scratch(self):
        repo = _calc_repo(self.tmp)
        pid_file = os.path.join(self.tmp, "child.pid")
        child = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(300)"
        driver = (
            "import sys\n"
            "from thebees import mutate\n"
            "code, _ = mutate.run_mutations(workspace=sys.argv[1], base='main', quiet=True,\n"
            "    timeout=300, test_cmd=[sys.executable, '-c', sys.argv[2], sys.argv[3]])\n"
            "sys.exit(code)\n"
        )
        search = os.pathsep.join(filter(None, [SRC_DIR, os.environ.get("PYTHONPATH")]))
        env = {**os.environ, "PYTHONPATH": search, "TMPDIR": self.scratch_parent}
        proc = subprocess.Popen([sys.executable, "-c", driver, repo, child, pid_file], env=env)
        try:
            deadline = time.monotonic() + 30
            while not (os.path.exists(pid_file) and os.path.getsize(pid_file)):
                self.assertIsNone(proc.poll(), "driver exited before the test command started")
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            with open(pid_file, encoding="utf-8") as handle:
                child_pid = int(handle.read())
            self.assertEqual(len(os.listdir(self.scratch_parent)), 1)
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=30), 128 + signal.SIGTERM)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertTrue(_gone(child_pid), "test command survived SIGTERM of the runner")
        self.assertEqual(os.listdir(self.scratch_parent), [])

    def test_signal_landing_mid_spawn_still_kills_the_new_child(self):
        repo = _calc_repo(self.tmp)
        real_popen = subprocess.Popen
        spawned = []

        def signalling_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            if kwargs.get("start_new_session"):
                spawned.append(proc.pid)
                os.kill(os.getpid(), signal.SIGTERM)
            return proc

        sleeper = [sys.executable, "-c", "import time; time.sleep(300)"]
        with mock.patch.object(subprocess, "Popen", side_effect=signalling_popen):
            with self.assertRaises(SystemExit) as raised:
                mutate.run_mutations(workspace=repo, base="main", test_cmd=sleeper, quiet=True)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(len(spawned), 1)
        self.assertTrue(_gone(spawned[0]), "child spawned under a pending signal survived")
        self.assertEqual(os.listdir(self.scratch_parent), [])

    def test_signal_during_staging_exits_before_any_test_runs(self):
        repo = _calc_repo(self.tmp)
        real_stage, real_popen = mutate._stage_tree, subprocess.Popen
        spawned = []

        def signalled_stage(workspace, stage):
            staged = real_stage(workspace, stage)
            os.kill(os.getpid(), signal.SIGTERM)
            return staged

        def recording_popen(*args, **kwargs):
            if kwargs.get("start_new_session"):
                spawned.append(args)
            return real_popen(*args, **kwargs)

        with mock.patch.object(mutate, "_stage_tree", signalled_stage), \
                mock.patch.object(subprocess, "Popen", side_effect=recording_popen):
            with self.assertRaises(SystemExit) as raised:
                mutate.run_mutations(
                    workspace=repo, base="main", quiet=True, test_cmd=[sys.executable, "tests/check.py"]
                )
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(spawned, [])
        self.assertEqual(os.listdir(self.scratch_parent), [])

    def test_runs_off_the_main_thread_without_touching_signal_handlers(self):
        repo = _calc_repo(self.tmp)
        before = signal.getsignal(signal.SIGTERM)
        results = []
        worker = threading.Thread(target=lambda: results.append(mutate.run_mutations(
            workspace=repo, base="main", quiet=True, max_mutants=1,
            test_cmd=[sys.executable, "tests/check.py"],
        )))
        worker.start()
        worker.join(120)
        self.assertEqual([code for code, _ in results], [1])
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_signal_handlers_are_restored(self):
        repo = _calc_repo(self.tmp)
        marker = lambda signum, frame: None  # noqa: E731
        previous = signal.signal(signal.SIGTERM, marker)
        try:
            self.run_mutations(repo, [sys.executable, "tests/check.py"])
            self.assertIs(signal.getsignal(signal.SIGTERM), marker)
        finally:
            signal.signal(signal.SIGTERM, previous)


def _args(repo, tail, **overrides):
    values = dict(
        workspace=repo, base="main", path=None, max=12, timeout=60.0, quiet=True, json=False, tail=tail
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class CommandTest(ScratchCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)

    def run_cmd(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = mutate.cmd_mutate(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_worker_caller_is_refused(self):
        repo = _src_layout_repo(self.tmp)
        os.environ["THEBEES_AGENT"] = "b-worker"
        code, out, err = self.run_cmd(_args(repo, UNITTEST_CMD))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("THEBEES_AGENT", err)
        self.assertEqual(os.listdir(self.scratch_parent), [])

    def test_empty_tail_and_dash_base_are_usage_errors(self):
        repo = _src_layout_repo(self.tmp)
        for args in (
            _args(repo, []),
            _args(repo, None),
            _args(repo, UNITTEST_CMD, base="-x"),
            _args(repo, UNITTEST_CMD, timeout=float("nan")),
            _args(repo, UNITTEST_CMD, timeout=float("inf")),
        ):
            code, out, err = self.run_cmd(args)
            self.assertEqual((code, out), (2, ""))
            self.assertTrue(err.startswith("thebees mutate: "), err)

    def test_unclosed_php_heredoc_and_rust_raw_string_mask_in_linear_time(self):
        php_src = "<?php\n$s = <<<EOF\n" + ("a\n" * 20000)
        rs_src = 'let s = r#"' + ("a" * 32000)
        for path, src in (("a.php", php_src), ("a.rs", rs_src)):
            started = time.monotonic()
            cands = mutate.extract_candidates(path, src)
            self.assertLess(time.monotonic() - started, 2.5, path)
            self.assertEqual(cands, [], path)

    def test_gitattributes_minus_diff_does_not_hide_candidates_and_run_dirs_are_reaped_between_mutants(self):
        check_script = textwrap.dedent("""\
            import os, sys
            scratch_root = os.path.dirname(os.getcwd())
            entries = sorted(os.listdir(scratch_root))
            run_dirs = [e for e in entries if e.startswith("run-")]
            if len(run_dirs) != 1:
                sys.exit(f"stale run dirs left behind: {entries}")
            sys.path.insert(0, "src")
            from pkg.mod import allowed, bonus
            assert allowed(18) is True and allowed(17) is False
            assert bonus(5) == 5
        """)
        repo = _src_layout_repo(self.tmp)
        with open(os.path.join(repo, ".gitattributes"), "w", encoding="utf-8") as f:
            f.write("*.py -diff\n")
        with open(os.path.join(repo, "tests", "check_clean.py"), "w", encoding="utf-8") as f:
            f.write(check_script)
        _git(repo, "add", ".gitattributes", "tests/check_clean.py")
        _git(repo, "commit", "-q", "-m", "mark py -diff")

        code, out, err = self.run_cmd(
            _args(repo, [sys.executable, "tests/check_clean.py"], max=3, json=True)
        )
        report = json.loads(out)
        self.assertEqual(code, 1, err)
        self.assertTrue(report["baseline_ok"])
        self.assertEqual(report["summary"]["total"], 3)
        self.assertEqual(report["summary"]["killed"], 2)
        self.assertEqual(report["summary"]["survived"], 1)

    def test_committed_clean_filter_does_not_hide_committed_mutants(self):
        repo = _src_layout_repo(self.tmp)
        with open(os.path.join(repo, ".gitattributes"), "w", encoding="utf-8") as f:
            f.write("src/pkg/*.py filter=badclean\n")
        _git(repo, "add", ".gitattributes")
        _git(repo, "commit", "-q", "-m", "add filter attr")
        _git(repo, "config", "filter.badclean.clean", "printf 'pointer\\n'")

        code, out, err = self.run_cmd(_args(repo, UNITTEST_CMD, max=3, json=True))
        report = json.loads(out)
        self.assertEqual(code, 1, err)
        self.assertTrue(report["baseline_ok"])
        self.assertEqual(report["summary"]["total"], 3)
        self.assertEqual(report["summary"]["killed"], 2)
        self.assertEqual(report["summary"]["survived"], 1)

    def test_dirty_worktree_line_shift_above_committed_comparison_targets_working_tree_line(self):
        for with_filter in (False, True):
            with self.subTest(with_filter=with_filter):
                sub = os.path.join(self.tmp, f"shift-{int(with_filter)}")
                os.makedirs(sub)
                repo = _make_repo(
                    sub,
                    {"calc.py": "def ok(x):\n    return x\n"},
                    {"calc.py": "def ok(x):\n    return x > 2\n", "tests/check.py": "from calc import ok\nassert ok(3)\n"},
                )
                if with_filter:
                    _write(repo, ".gitattributes", "*.py filter=badclean\n")
                    _git(repo, "add", ".gitattributes")
                    _git(repo, "commit", "-q", "-m", "add filter")
                    _git(repo, "config", "filter.badclean.clean", "printf 'pointer\\n'")
                _write(repo, "calc.py", "# c1\n# c2\n# c3\n# c4\n# c5\ndef ok(x):\n    return x > 2\n")
                code, out, err = self.run_cmd(
                    _args(repo, [sys.executable, "tests/check.py"], max=4, json=True)
                )
                report = json.loads(out)
                self.assertEqual(code, 1, err)
                self.assertTrue(report["dirty"])
                self.assertEqual(
                    [(m["path"], m["line"], m["operator"], m["status"]) for m in report["mutants"]],
                    [("calc.py", 7, ">_to_>=", "SURVIVED")],
                )

    def test_dirty_line_mapping_is_linear_on_large_repetitive_files(self):
        base_body = "x = 1\n" * 8000
        staged_body = "# inserted\n" + base_body
        staged_path = os.path.join(self.tmp, "rep.py")
        with open(staged_path, "w", encoding="utf-8") as handle:
            handle.write(staged_body)
        started = time.monotonic()
        lines = mutate._diff_staged_lines(self.tmp, base_body.encode("utf-8"), staged_path)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(lines, {1})

    def test_json_output_is_the_frozen_schema_without_source_or_output(self):
        repo = _src_layout_repo(self.tmp)
        code, out, err = self.run_cmd(_args(repo, UNITTEST_CMD, json=True))
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertEqual(set(report["summary"]), SUMMARY_KEYS)
        for mutant in report["mutants"]:
            self.assertEqual(set(mutant), MUTANT_KEYS)
            self.assertIn(mutant["operator"], mutate.ALLOWED_OPERATORS)
            self.assertIn(mutant["status"], {"KILLED", "SURVIVED", "TIMEOUT", "UNVERIFIED"})
            self.assertIsInstance(mutant["line"], int)
        for leaked in ("age", "points", "Ran ", "Traceback", "thebees-mutate-canary"):
            self.assertNotIn(leaked, out)

    def test_table_output_and_exit_code(self):
        repo = _src_layout_repo(self.tmp)
        code, out, err = self.run_cmd(_args(repo, UNITTEST_CMD, path=["src/pkg/mod.py"], max=3))
        self.assertEqual(code, 1)
        rows = [line.split() for line in out.splitlines()]
        self.assertIn(["M1", "KILLED", ">=_to_>", "src/pkg/mod.py:2"], rows)
        self.assertIn(["M2", "KILLED", "True_to_False", "src/pkg/mod.py:3"], rows)
        self.assertIn(["M3", "SURVIVED", ">_to_>=", "src/pkg/mod.py:8"], rows)
        self.assertRegex(out, r"(?m)^summary: 3 mutants, 2 killed, 1 survived, 0 timeout, 0 unverified$")
        self.assertRegex(out, r"(?m)^status: survived \(base [0-9a-f]{12} head [0-9a-f]{12}, clean\)$")
        self.assertRegex(out, r"(?m)^canary: src/pkg/mod.py killed$")
        self.assertNotIn("baseline", out)
        self.assertNotIn("\x1b", out)

    def test_table_reports_a_failed_baseline(self):
        repo = _src_layout_repo(self.tmp)
        code, out, err = self.run_cmd(_args(repo, [sys.executable, "-c", "raise SystemExit(3)"], max=2))
        self.assertEqual(code, 2)
        rows = [line.split() for line in out.splitlines()]
        self.assertIn(["M1", "UNVERIFIED", ">=_to_>", "src/pkg/mod.py:2"], rows)
        self.assertRegex(out, r"(?m)^baseline: failed$")
        self.assertRegex(out, r"(?m)^summary: 2 mutants, 0 killed, 0 survived, 0 timeout, 2 unverified$")
        self.assertRegex(out, r"(?m)^status: unverified ")

    def test_sandbox_notice_is_printed_only_when_unsandboxed_and_not_quiet(self):
        repo = _src_layout_repo(self.tmp)
        with mock.patch.object(mutate.spawn, "sandboxed", return_value=False):
            code, out, err = self.run_cmd(_args(repo, UNITTEST_CMD, quiet=False, max=1))
            self.assertIn("not a kernel sandbox", err)
            code, out, err = self.run_cmd(_args(repo, UNITTEST_CMD, quiet=True, max=1))
            self.assertEqual(err, "")
        with mock.patch.object(mutate.spawn, "sandboxed", return_value=True):
            code, out, err = self.run_cmd(_args(repo, UNITTEST_CMD, quiet=False, max=1))
            self.assertNotIn("not a kernel sandbox", err)


if __name__ == "__main__":
    unittest.main()
