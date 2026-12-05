"""Deterministic preflight checks (`swarm panel-check`) for diffs and plans."""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import PurePosixPath

PROSE_EXTENSIONS = frozenset({".md", ".txt", ".rst", ".adoc"})
AGENT_MARKDOWN_BASENAMES = frozenset(
    {"CLAUDE.md", "AGENTS.md", "CONTEXT.md", "GEMINI.md", "CONTRIBUTING.md"}
)
EXECUTABLE_AGENT_PREFIXES = (
    "docs/adr/",
    ".claude/",
    ".gemini/",
    ".agents/",
    ".codex/",
    "skills/",
    "src/swarm/prompts/",
    ".swarm/",
    ".github/workflows/",
)
EXECUTABLE_AGENT_EXACT = frozenset({"examples/global-rules.md", ".mcp.json"})

SECURITY_GREP_RE = re.compile(
    r"auth|credential|password|passwd|secret|token|api[_-]?key|crypt|hmac|"
    r"signature|permission|sudo|chmod|eval|exec\(|subprocess|shell=True|"
    r"sanitiz|escape|injection|curl.*\|.*sh|sandbox|symlink|O_NOFOLLOW|"
    r"refuse_if_sandboxed|os\.system|os\.popen|os\.exec|pickle|yaml\.load|"
    r"ctypes|r\.eval|verify\s*=\s*False|dangerously-skip-permissions|"
    r"allowedTools|claude_flags",
    re.IGNORECASE,
)

FILESYSTEM_RE = re.compile(
    r"os\.open|os\.replace|os\.unlink|os\.mkdir|os\.makedirs|os\.rename|"
    r"os\.symlink|os\.readlink|os\.lstat|os\.scandir|shutil\.|tempfile\.|"
    r"O_NOFOLLOW|O_DIRECTORY|\.write_text\(|\.write_bytes\(|"
    r"\.read_text\(|\.read_bytes\(|Path\(|fcntl\.flock"
)

HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
MODE_755_RE = re.compile(r"^(?:new mode|new file mode) 100755$")
BACKTICK_RE = re.compile(r"`([^`\n]{2,200})`")
CITATION_RE = re.compile(
    r"(?:/|\.(?:py|md|toml|yaml|yml|json|sh|ts|tsx|js|jsx|rs|go|sql)\b|[a-z0-9]+_[a-z0-9_]+|\(\)$)"
)

MAX_UNTRACKED_BYTES = 1024 * 1024


def _is_executable_agent_file(rel_path: str) -> bool:
    norm = rel_path.lstrip("./")
    if norm in EXECUTABLE_AGENT_EXACT:
        return True
    if PurePosixPath(norm).name in AGENT_MARKDOWN_BASENAMES:
        return True
    return any(norm.startswith(prefix) for prefix in EXECUTABLE_AGENT_PREFIXES)


def _is_prose_file(rel_path: str) -> bool:
    if _is_executable_agent_file(rel_path):
        return False
    p = PurePosixPath(rel_path)
    if p.name == "LICENSE":
        return True
    return p.suffix.lower() in PROSE_EXTENSIONS


_SKIP_CONTEXT_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".tmp",
})


def _unquote_git_path(raw: str) -> str:
    """Decode Git C-quoted patch paths (e.g. '"docs/adr/caf\\303\\251.md"') into UTF-8 str."""
    if not (len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"'):
        return raw
    inner = raw[1:-1]
    out = bytearray()
    i = 0
    n = len(inner)
    esc_map = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt in esc_map:
                out.append(esc_map[nxt])
                i += 2
                continue
            if i + 3 < n and all(c in "01234567" for c in inner[i + 1:i + 4]):
                out.append(int(inner[i + 1:i + 4], 8))
                i += 4
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def _strip_ab_prefix(path: str, prefix: str) -> str:
    return path[len(prefix):] if path.startswith(prefix) else path


def _parse_diff_git_line(line: str) -> tuple[str, str] | None:
    if not line.startswith("diff --git "):
        return None
    rest = line[len("diff --git "):]
    if rest.startswith('"'):
        i = 1
        while i < len(rest):
            if rest[i] == "\\" and i + 1 < len(rest):
                i += 2
                continue
            if rest[i] == '"':
                break
            i += 1
        if i >= len(rest):
            return None
        first = _unquote_git_path(rest[:i + 1])
        tail = rest[i + 1:].lstrip(" ")
        second = _unquote_git_path(tail)
        return _strip_ab_prefix(first, "a/"), _strip_ab_prefix(second, "b/")
    if ' "b/' in rest:
        a_part, b_part = rest.split(' "b/', 1)
        return _strip_ab_prefix(a_part, "a/"), _strip_ab_prefix(_unquote_git_path('"b/' + b_part), "b/")
    m_git = DIFF_GIT_RE.match(line)
    if m_git:
        return m_git.group(1), m_git.group(2)
    return None


def _parse_header_path(line: str, marker: str, ab_prefix: str) -> str | None:
    if not line.startswith(marker):
        return None
    raw = line[len(marker):].split("\t", 1)[0]
    if raw == "/dev/null":
        return None
    return _strip_ab_prefix(_unquote_git_path(raw), ab_prefix)


def _discover_repo_context(
    workspace: str,
    dirty_paths: set[str],
    *,
    fail_closed_untrusted: bool = False,
) -> list[dict]:
    """Discover executable/agent repo context files by path only (never reading contents)."""
    found: set[str] = set()
    if os.path.isdir(workspace):
        for root, dirs, files in os.walk(workspace, followlinks=False):
            rel_root = os.path.relpath(root, workspace).replace(os.sep, "/")
            if rel_root == ".":
                rel_root = ""
            dirs[:] = sorted(
                d for d in dirs
                if d not in _SKIP_CONTEXT_DIRS
                and not (rel_root == ".claude" and d == "worktrees")
            )
            for fname in files:
                rel = f"{rel_root}/{fname}" if rel_root else fname
                if _is_executable_agent_file(rel):
                    found.add(rel)

    for path in dirty_paths:
        if _is_executable_agent_file(path):
            found.add(path)

    return [
        {"path": path, "untrusted_in_diff": True if fail_closed_untrusted else (path in dirty_paths)}
        for path in sorted(found)
    ]


def _run_git(workspace: str, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", workspace, *args],
        capture_output=True,
        timeout=15,
    )


def _resolve_merge_base(workspace: str, base: str | None) -> tuple[str | None, str | None]:
    candidates = [base] if base else ["main", "master"]
    last_err = ""
    for ref in candidates:
        res = _run_git(workspace, ["merge-base", "HEAD", ref])
        if res.returncode == 0:
            sha = res.stdout.decode("utf-8", errors="replace").strip()
            if sha:
                return sha, None
        last_err = res.stderr.decode("utf-8", errors="replace").strip() or f"merge-base failed for {ref}"
    return None, last_err


def _inspect_untracked(
    workspace: str, rel_paths: list[str]
) -> tuple[int, bool, list[str], bool]:
    """Safely inspect untracked files via O_NOFOLLOW; fail closed on symlinks/binary/errors."""
    lines_added = 0
    sec_hit = False
    sec_reasons: list[str] = []
    touches_fs = False

    ws_real = os.path.realpath(workspace)
    for rel in rel_paths:
        if _is_executable_agent_file(rel):
            sec_hit = True
            sec_reasons.append(f"executable agent/workflow file: {rel}")
        if SECURITY_GREP_RE.search(rel):
            sec_hit = True
            sec_reasons.append(f"security pattern in path: {rel}")

        parts = [p for p in rel.split("/") if p and p != "."]
        if not parts or ".." in parts:
            sec_hit = True
            sec_reasons.append(f"invalid untracked path: {rel}")
            continue

        dir_fd = None
        try:
            dir_fd = os.open(ws_real, os.O_RDONLY | os.O_DIRECTORY)
            for part in parts[:-1]:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=dir_fd,
                )
                os.close(dir_fd)
                dir_fd = next_fd

            fd = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode):
                    sec_hit = True
                    sec_reasons.append(f"untracked non-regular file: {rel}")
                    continue
                if info.st_size > MAX_UNTRACKED_BYTES:
                    sec_hit = True
                    sec_reasons.append(f"untracked oversized file: {rel}")
                    continue
                data = handle.read(MAX_UNTRACKED_BYTES + 1)
                if len(data) > MAX_UNTRACKED_BYTES or b"\x00" in data:
                    sec_hit = True
                    sec_reasons.append(f"untracked binary or oversized file: {rel}")
                    continue
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    sec_hit = True
                    sec_reasons.append(f"untracked non-UTF-8 file: {rel}")
                    continue
        except OSError as exc:
            sec_hit = True
            sec_reasons.append(f"untracked read error ({rel}): {exc}")
            continue
        finally:
            if dir_fd is not None:
                os.close(dir_fd)

        file_lines = text.splitlines()
        lines_added += len(file_lines)
        for line in file_lines:
            if SECURITY_GREP_RE.search(line):
                sec_hit = True
                sec_reasons.append(f"security pattern in untracked {rel}")
                break
        if FILESYSTEM_RE.search(text):
            touches_fs = True

    return lines_added, sec_hit, sec_reasons, touches_fs


def _scan_unified_diff(
    diff_text: str,
) -> tuple[list[str], int, int, bool, list[str], bool]:
    """Parse hunk-scoped stats and fail-closed security signals from unified diff."""
    paths: set[str] = set()
    lines_added = 0
    lines_removed = 0
    sec_hit = False
    sec_reasons: list[str] = []
    touches_fs = False

    old_rem = 0
    new_rem = 0
    current_file = "<diff>"

    for line in diff_text.splitlines():
        if old_rem > 0 or new_rem > 0:
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                lines_added += 1
                new_rem = max(0, new_rem - 1)
                content = line[1:]
                if SECURITY_GREP_RE.search(content):
                    sec_hit = True
                    sec_reasons.append(f"security pattern in +{current_file}")
                if FILESYSTEM_RE.search(content):
                    touches_fs = True
                continue
            if line.startswith("-"):
                lines_removed += 1
                old_rem = max(0, old_rem - 1)
                content = line[1:]
                if SECURITY_GREP_RE.search(content):
                    sec_hit = True
                    sec_reasons.append(f"security pattern in -{current_file}")
                if FILESYSTEM_RE.search(content):
                    touches_fs = True
                continue
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
            continue

        parsed_git = _parse_diff_git_line(line)
        if parsed_git:
            old_path, new_path = parsed_git
            current_file = new_path
            paths.add(old_path)
            paths.add(new_path)
            continue

        if MODE_755_RE.match(line):
            sec_hit = True
            sec_reasons.append(f"executable mode change in {current_file}")
            continue

        plus_path = _parse_header_path(line, "+++ ", "b/")
        if plus_path is not None:
            current_file = plus_path
            paths.add(plus_path)
            continue

        minus_path = _parse_header_path(line, "--- ", "a/")
        if minus_path is not None:
            paths.add(minus_path)
            continue

        m_hunk = HUNK_HEADER_RE.match(line)
        if m_hunk:
            old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
            new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1

    return sorted(paths), lines_added, lines_removed, sec_hit, sec_reasons, touches_fs


def _select_diff_lenses(
    *,
    docs_only: bool,
    security_grep: bool,
    files_changed: int,
    lines_added: int,
    touches_filesystem: bool,
) -> tuple[list[str], list[str]]:
    required: list[str] = []
    suggested: list[str] = []

    if docs_only and not security_grep:
        required.append("grounder")
        return required, suggested

    if docs_only:
        required.append("grounder")
    else:
        required.append("executor")
        if files_changed >= 3 or touches_filesystem:
            suggested.append("state")
        if files_changed >= 5:
            suggested.append("cartographer")
        if lines_added >= 150:
            suggested.append("simplifier")

    if security_grep:
        required.append("pentester")

    return required, suggested


def check_diff(
    *,
    base: str | None = None,
    workspace: str = ".",
    diff_file: str | None = None,
) -> dict:
    """Analyze a git diff (or diff file) + untracked files deterministically."""
    ws = os.path.abspath(workspace)
    sec_reasons: list[str] = []
    sec_hit = False
    merge_base: str | None = None
    untracked_paths: list[str] = []
    touches_fs = False
    lines_added = 0
    lines_removed = 0
    changed_paths: list[str] = []
    cleanliness_unknown = False

    if diff_file is not None:
        try:
            with open(diff_file, "r", encoding="utf-8", errors="replace") as handle:
                diff_text = handle.read()
        except OSError as exc:
            sec_hit = True
            cleanliness_unknown = True
            sec_reasons.append(f"cannot read diff file: {exc}")
            diff_text = ""
        (
            changed_paths,
            lines_added,
            lines_removed,
            diff_sec,
            diff_reasons,
            touches_fs,
        ) = _scan_unified_diff(diff_text)
        sec_hit = sec_hit or diff_sec
        sec_reasons.extend(diff_reasons)
    else:
        merge_base, mb_err = _resolve_merge_base(ws, base)
        if mb_err or not merge_base:
            sec_hit = True
            cleanliness_unknown = True
            sec_reasons.append(mb_err or "failed to resolve merge-base")
        else:
            name_res = _run_git(
                ws, ["diff", "--no-ext-diff", "--name-only", "-z", merge_base]
            )
            if name_res.returncode != 0:
                sec_hit = True
                cleanliness_unknown = True
                sec_reasons.append(
                    name_res.stderr.decode("utf-8", errors="replace").strip()
                    or "git diff --name-only failed"
                )
                diff_paths: list[str] = []
            else:
                diff_paths = [
                    p
                    for p in name_res.stdout.decode("utf-8", errors="replace").split("\x00")
                    if p
                ]

            diff_res = _run_git(
                ws, ["diff", "--no-ext-diff", "--no-textconv", merge_base]
            )
            if diff_res.returncode != 0:
                sec_hit = True
                cleanliness_unknown = True
                sec_reasons.append(
                    diff_res.stderr.decode("utf-8", errors="replace").strip()
                    or "git diff failed"
                )
                diff_text = ""
            else:
                diff_text = diff_res.stdout.decode("utf-8", errors="replace")

            (
                parsed_paths,
                lines_added,
                lines_removed,
                diff_sec,
                diff_reasons,
                touches_fs,
            ) = _scan_unified_diff(diff_text)
            sec_hit = sec_hit or diff_sec
            sec_reasons.extend(diff_reasons)

            untracked_res = _run_git(
                ws, ["ls-files", "-z", "--others", "--exclude-standard"]
            )
            if untracked_res.returncode != 0:
                sec_hit = True
                cleanliness_unknown = True
                sec_reasons.append(
                    untracked_res.stderr.decode("utf-8", errors="replace").strip()
                    or "git ls-files failed"
                )
            else:
                untracked_paths = [
                    p
                    for p in untracked_res.stdout.decode(
                        "utf-8", errors="replace"
                    ).split("\x00")
                    if p
                ]

            u_added, u_sec, u_reasons, u_fs = _inspect_untracked(ws, untracked_paths)
            lines_added += u_added
            sec_hit = sec_hit or u_sec
            sec_reasons.extend(u_reasons)
            touches_fs = touches_fs or u_fs

            changed_paths = sorted(set(diff_paths) | set(untracked_paths))

    for path in changed_paths:
        if _is_executable_agent_file(path):
            sec_hit = True
            sec_reasons.append(f"executable agent/workflow file: {path}")
        if SECURITY_GREP_RE.search(path):
            sec_hit = True
            sec_reasons.append(f"security pattern in path: {path}")

    docs_only = bool(changed_paths) and all(_is_prose_file(p) for p in changed_paths)
    files_changed = len(changed_paths)
    required_lenses, suggested_lenses = _select_diff_lenses(
        docs_only=docs_only,
        security_grep=sec_hit,
        files_changed=files_changed,
        lines_added=lines_added,
        touches_filesystem=touches_fs,
    )

    repo_context = _discover_repo_context(
        ws, set(changed_paths), fail_closed_untrusted=cleanliness_unknown
    )

    return {
        "mode": "diff",
        "merge_base": merge_base,
        "files_changed": files_changed,
        "lines_added": lines_added,
        "lines_removed": lines_removed,
        "changed_paths": changed_paths,
        "untracked_paths": untracked_paths,
        "docs_only": docs_only,
        "touches_filesystem": touches_fs,
        "security_grep": sec_hit,
        "security_reasons": list(dict.fromkeys(sec_reasons)),
        "required_lenses": required_lenses,
        "suggested_lenses": suggested_lenses,
        "repo_context": repo_context,
    }


def check_plan(plan_path: str, *, workspace: str = ".") -> dict:
    """Analyze a plan markdown file deterministically."""
    ws = os.path.abspath(workspace)
    with open(plan_path, "rb") as handle:
        raw = handle.read()

    target = f"plan-{hashlib.sha256(raw).hexdigest()[:12]}"
    text = raw.decode("utf-8", errors="replace")

    sec_reasons: list[str] = []
    sec_hit = False
    for idx, line in enumerate(text.splitlines(), start=1):
        if SECURITY_GREP_RE.search(line):
            sec_hit = True
            sec_reasons.append(f"security pattern at plan line {idx}")

    citations = [
        match.group(1)
        for match in BACKTICK_RE.finditer(text)
        if CITATION_RE.search(match.group(1))
    ]
    has_citations = bool(citations)

    required_lenses: list[str] = []
    if has_citations:
        required_lenses.append("grounder")
    required_lenses.extend(["architect", "skeptic"])
    if sec_hit:
        required_lenses.append("pentester")

    dirty_paths: set[str] = set()
    workspace_clean_known = False
    try:
        res = _run_git(ws, ["status", "--porcelain=v1", "-uall", "-z"])
    except (OSError, subprocess.TimeoutExpired):
        res = None
    if res is not None and res.returncode == 0:
        workspace_clean_known = True
        entries = res.stdout.decode("utf-8", errors="replace").split("\x00")
        i = 0
        while i < len(entries):
            entry = entries[i]
            if len(entry) >= 4:
                status = entry[:2]
                path = entry[3:]
                dirty_paths.add(path)
                if "R" in status or "C" in status:
                    i += 1
                    if i < len(entries) and entries[i]:
                        dirty_paths.add(entries[i])
            i += 1

    repo_context = _discover_repo_context(
        ws, dirty_paths, fail_closed_untrusted=not workspace_clean_known
    )

    return {
        "mode": "plan",
        "target": target,
        "plan_path": plan_path,
        "has_citations": has_citations,
        "citations": sorted(set(citations)),
        "security_grep": sec_hit,
        "security_reasons": list(dict.fromkeys(sec_reasons)),
        "required_lenses": required_lenses,
        "suggested_lenses": [],
        "workspace_clean_known": workspace_clean_known,
        "repo_context": repo_context,
    }


def cmd_panel_check(args) -> int:
    """CLI handler for `swarm panel-check` (no Redis required)."""
    plan = getattr(args, "plan", None)
    diff_file = getattr(args, "diff_file", None)
    base = getattr(args, "base", None)
    workspace = getattr(args, "workspace", ".") or "."

    if plan and (diff_file or base):
        print(
            "swarm panel-check: --plan cannot be combined with --base or --diff-file",
            file=sys.stderr,
        )
        return 2

    if plan:
        try:
            result = check_plan(plan, workspace=workspace)
        except OSError as exc:
            print(f"swarm panel-check: cannot read plan {plan!r}: {exc}", file=sys.stderr)
            return 2
    else:
        result = check_diff(base=base, workspace=workspace, diff_file=diff_file)

    if getattr(args, "json", False):
        print(json.dumps(result))
        return 0

    if result["mode"] == "plan":
        print(f"target: {result['target']}")
        print(f"citations: {len(result['citations'])}")
    else:
        print(f"merge_base: {result['merge_base'] or '-'}")
        print(
            f"files_changed: {result['files_changed']} "
            f"(+{result['lines_added']}/-{result['lines_removed']}) "
            f"docs_only={result['docs_only']}"
        )
    print(f"security_grep: {result['security_grep']}")
    print(f"required_lenses: {', '.join(result['required_lenses'])}")
    if result["suggested_lenses"]:
        print(f"suggested_lenses: {', '.join(result['suggested_lenses'])}")
    if result["security_reasons"]:
        print(f"security_reasons: {'; '.join(result['security_reasons'])}")
    if result["repo_context"]:
        ctx_items = [
            f"{c['path']}{'*' if c['untrusted_in_diff'] else ''}"
            for c in result["repo_context"]
        ]
        print(f"repo_context: {', '.join(ctx_items)}")
    return 0
