"""`swarm selfupdate`: pull the latest commits from git and rebuild/reinstall `agent-swarm`."""
import importlib.metadata
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

PACKAGE_NAME = "agent-swarm"
GIT_TIMEOUT = 120
INSTALL_TIMEOUT = 300
ALLOWED_VCS_SCHEMES = ("https", "http", "ssh", "git")


@dataclass(frozen=True)
class InstallInfo:
    mode: str  # "local" | "vcs"
    repo: str  # absolute local checkout path when mode == "local", else ""
    vcs_url: str  # remote git URL when mode == "vcs", else ""
    requested_revision: str  # optional branch/tag/rev from direct_url vcs_info
    editable: bool
    installer: str  # "uv" | "pip" | ""
    uv_tool: bool
    python_exe: str


def _file_url_to_path(url):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "file":
        return ""
    if parsed.netloc and parsed.netloc not in ("localhost",):
        return ""
    path = urllib.request.url2pathname(parsed.path)
    return os.path.abspath(path) if path else ""


def _checkout_from_source_tree():
    """Fallback when running directly from a git checkout without `direct_url.json` (e.g. PYTHONPATH)."""
    root = Path(__file__).resolve().parents[2]
    if (root / ".git").exists() and (root / "pyproject.toml").is_file():
        return str(root)
    return ""


def _distribution():
    try:
        return importlib.metadata.distribution(PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        return None


def _is_uv_tool_env(prefix=None):
    base = sys.prefix if prefix is None else prefix
    return bool(base) and os.path.isfile(os.path.join(base, "uv-receipt.toml"))


def _has_pip_module():
    return importlib.util.find_spec("pip") is not None


def detect_install(repo_override=None):
    """Detect how `agent-swarm` is installed so we know where to pull and how to rebuild it."""
    dist = _distribution()
    installer = ""
    editable = False
    repo = ""
    vcs_url = ""
    requested_revision = ""

    if dist is not None:
        raw_installer = dist.read_text("INSTALLER") or ""
        installer = raw_installer.strip().splitlines()[0].strip().lower() if raw_installer.strip() else ""
        raw_direct = dist.read_text("direct_url.json")
        if raw_direct:
            try:
                direct = json.loads(raw_direct)
            except ValueError:
                direct = {}
            if isinstance(direct, dict):
                url = direct.get("url") or ""
                dir_info = direct.get("dir_info") if isinstance(direct.get("dir_info"), dict) else {}
                vcs_info = direct.get("vcs_info") if isinstance(direct.get("vcs_info"), dict) else {}
                if isinstance(url, str) and url.startswith("file://"):
                    repo = _file_url_to_path(url)
                    editable = bool(dir_info.get("editable"))
                elif isinstance(url, str) and vcs_info.get("vcs") == "git":
                    vcs_url = url
                    rev = vcs_info.get("requested_revision")
                    if isinstance(rev, str):
                        requested_revision = rev.strip()

    if repo_override:
        repo = os.path.abspath(os.path.expanduser(repo_override))
        vcs_url = ""
        requested_revision = ""
        if dist is None:
            editable = True
    elif not repo and not vcs_url:
        repo = _checkout_from_source_tree()
        if repo:
            editable = True

    mode = "local" if repo else ("vcs" if vcs_url else "")
    return InstallInfo(
        mode=mode,
        repo=repo,
        vcs_url=vcs_url,
        requested_revision=requested_revision,
        editable=editable,
        installer=installer,
        uv_tool=_is_uv_tool_env(),
        python_exe=sys.executable,
    )


def _vcs_target(info):
    parsed = urllib.parse.urlparse(info.vcs_url)
    if parsed.scheme not in ALLOWED_VCS_SCHEMES or info.vcs_url.startswith("-"):
        raise ValueError(f"unsupported git URL: {info.vcs_url!r}")
    target = f"git+{info.vcs_url}"
    if info.requested_revision:
        if info.requested_revision.startswith("-") or any(c.isspace() for c in info.requested_revision):
            raise ValueError(f"unsafe git revision: {info.requested_revision!r}")
        target = f"{target}@{info.requested_revision}"
    return target


def rebuild_command(info, *, which=shutil.which, has_pip=None):
    """Build the argv to rebuild/reinstall `agent-swarm` for `info`."""
    if info.mode == "local":
        target = os.path.abspath(info.repo)
    elif info.mode == "vcs":
        target = _vcs_target(info)
    else:
        raise ValueError("cannot determine install source")

    uv_bin = which("uv")
    editable_flag = ["-e"] if (info.editable and info.mode == "local") else []

    if info.uv_tool:
        if not uv_bin:
            raise ValueError("installed as a uv tool, but `uv` is not on PATH")
        return [uv_bin, "tool", "install", "--force", "--reinstall-package", PACKAGE_NAME, *editable_flag, target]

    if info.installer == "uv" and uv_bin:
        return [
            uv_bin, "pip", "install",
            "--python", info.python_exe,
            "--reinstall-package", PACKAGE_NAME,
            *editable_flag, target,
        ]

    pip_available = _has_pip_module() if has_pip is None else has_pip
    if pip_available:
        upgrade = ["--upgrade"] if info.mode == "vcs" else []
        return [info.python_exe, "-m", "pip", "install", *upgrade, *editable_flag, target]

    if uv_bin:
        return [
            uv_bin, "pip", "install",
            "--python", info.python_exe,
            "--reinstall-package", PACKAGE_NAME,
            *editable_flag, target,
        ]

    raise ValueError("neither `uv` nor `pip` is available to rebuild agent-swarm")


def _run_cmd(argv, *, cwd=None, timeout=GIT_TIMEOUT):
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def _git(repo, *args):
    return _run_cmd(["git", "-C", repo, *args], timeout=GIT_TIMEOUT)


def _verify_swarm_repo(repo):
    if not os.path.isdir(repo):
        return f"repository path does not exist: {repo}"
    if not shutil.which("git"):
        return "`git` is not on PATH"
    probe = _git(repo, "rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return f"{repo} is not a git work tree"
    pyproject = os.path.join(repo, "pyproject.toml")
    if not os.path.isfile(pyproject):
        return f"{repo} has no pyproject.toml"
    try:
        text = Path(pyproject).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"cannot read {pyproject}: {exc}"
    if f'name = "{PACKAGE_NAME}"' not in text and f"name = '{PACKAGE_NAME}'" not in text:
        return f"{repo}/pyproject.toml is not {PACKAGE_NAME}"
    return None


def _fail(message, *, as_json=False, code=1, extra=None):
    if as_json:
        payload = {"ok": False, "error": message, **(extra or {})}
        print(json.dumps(payload))
    else:
        sys.stderr.write(f"swarm selfupdate: {message}\n")
    return code


def _emit_report(report, as_json):
    if as_json:
        print(json.dumps(report))
        return
    if report["mode"] == "vcs":
        print(f"source:  {report['source']}")
        if report.get("check"):
            print("status:  remote git install (run without --check to reinstall latest)")
            return
        print(f"rebuilt: {report['rebuild_command']}")
        return

    print(f"repo:    {report['repo']} ({report['branch']})")
    if report.get("check"):
        behind, ahead = report["behind"], report["ahead"]
        if behind == 0:
            note = f" ({ahead} ahead)" if ahead else ""
            print(f"status:  up to date at {report['before'][:7]}{note}")
        else:
            print(f"status:  {behind} commit(s) behind {report['upstream']} (at {report['before'][:7]})")
            for line in report["commits"]:
                print(f"  {line}")
        return

    before, after = report["before"], report["after"]
    if before == after:
        print(f"git:     already up to date at {after[:7]}")
    else:
        print(f"git:     {before[:7]} -> {after[:7]} ({len(report['commits'])} commit(s))")
        for line in report["commits"]:
            print(f"  {line}")
    print(f"rebuilt: {report['rebuild_command']}")
    if before != after:
        print("note:    running workers reload automatically on their next check")


def run(args):
    as_json = bool(getattr(args, "json", False))
    check_only = bool(getattr(args, "check", False))
    repo_override = getattr(args, "repo", None)

    if os.environ.get("SWARM_AGENT"):
        return _fail("workers cannot self-update the host installation", as_json=as_json, code=2)

    info = detect_install(repo_override=repo_override)
    if not info.mode:
        return _fail(
            "could not locate a git checkout or git install URL for agent-swarm; pass --repo PATH",
            as_json=as_json, code=1,
        )

    try:
        cmd = rebuild_command(info)
    except ValueError as exc:
        return _fail(str(exc), as_json=as_json, code=1)

    if info.mode == "vcs":
        report = {
            "ok": True,
            "mode": "vcs",
            "source": _vcs_target(info),
            "check": check_only,
            "rebuild_command": shlex.join(cmd),
        }
        if check_only:
            _emit_report(report, as_json)
            return 0
        try:
            res = _run_cmd(cmd, timeout=INSTALL_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _fail(f"rebuild failed: {exc}", as_json=as_json, code=1)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            return _fail(f"rebuild failed (exit {res.returncode}): {detail}", as_json=as_json, code=1)
        _emit_report(report, as_json)
        return 0

    if err := _verify_swarm_repo(info.repo):
        return _fail(err, as_json=as_json, code=1)

    branch_res = _git(info.repo, "symbolic-ref", "--short", "-q", "HEAD")
    branch = branch_res.stdout.strip()
    if branch_res.returncode != 0 or not branch:
        return _fail(f"{info.repo} is in detached HEAD state; check out a branch first", as_json=as_json, code=1)

    upstream_res = _git(info.repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    upstream = upstream_res.stdout.strip()
    if upstream_res.returncode != 0 or not upstream:
        return _fail(f"branch '{branch}' in {info.repo} has no upstream configured", as_json=as_json, code=1)

    before_res = _git(info.repo, "rev-parse", "HEAD")
    if before_res.returncode != 0:
        return _fail(f"cannot read HEAD in {info.repo}: {before_res.stderr.strip()}", as_json=as_json, code=1)
    before = before_res.stdout.strip()

    if check_only:
        try:
            fetch_res = _git(info.repo, "fetch", "--quiet")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _fail(f"git fetch failed: {exc}", as_json=as_json, code=1)
        if fetch_res.returncode != 0:
            return _fail(f"git fetch failed: {(fetch_res.stderr or fetch_res.stdout).strip()}", as_json=as_json, code=1)
        behind_res = _git(info.repo, "rev-list", "--count", "HEAD..@{u}")
        ahead_res = _git(info.repo, "rev-list", "--count", "@{u}..HEAD")
        log_res = _git(info.repo, "log", "--oneline", "-n", "20", "HEAD..@{u}")
        behind = int(behind_res.stdout.strip() or 0) if behind_res.returncode == 0 else 0
        ahead = int(ahead_res.stdout.strip() or 0) if ahead_res.returncode == 0 else 0
        commits = [line for line in log_res.stdout.splitlines() if line.strip()] if log_res.returncode == 0 else []
        report = {
            "ok": True,
            "mode": "local",
            "repo": info.repo,
            "branch": branch,
            "upstream": upstream,
            "before": before,
            "behind": behind,
            "ahead": ahead,
            "commits": commits,
            "check": True,
            "editable": info.editable,
            "rebuild_command": shlex.join(cmd),
        }
        _emit_report(report, as_json)
        return 0

    status_res = _git(info.repo, "status", "--porcelain", "--untracked-files=no")
    if status_res.returncode != 0:
        return _fail(f"git status failed: {status_res.stderr.strip()}", as_json=as_json, code=1)
    if status_res.stdout.strip():
        return _fail(
            f"{info.repo} has uncommitted changes; commit or stash them before selfupdate",
            as_json=as_json, code=1,
        )

    try:
        pull_res = _git(info.repo, "pull", "--ff-only")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail(f"git pull failed: {exc}", as_json=as_json, code=1)
    if pull_res.returncode != 0:
        detail = (pull_res.stderr or pull_res.stdout or "").strip()
        return _fail(f"git pull --ff-only failed: {detail}", as_json=as_json, code=1)

    after_res = _git(info.repo, "rev-parse", "HEAD")
    after = after_res.stdout.strip() if after_res.returncode == 0 else before
    commits = []
    if after != before:
        log_res = _git(info.repo, "log", "--oneline", "-n", "20", f"{before}..{after}")
        commits = [line for line in log_res.stdout.splitlines() if line.strip()] if log_res.returncode == 0 else []

    try:
        build_res = _run_cmd(cmd, cwd=info.repo, timeout=INSTALL_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail(f"rebuild failed: {exc}", as_json=as_json, code=1)
    if build_res.returncode != 0:
        detail = (build_res.stderr or build_res.stdout or "").strip()
        return _fail(f"rebuild failed (exit {build_res.returncode}): {detail}", as_json=as_json, code=1)

    report = {
        "ok": True,
        "mode": "local",
        "repo": info.repo,
        "branch": branch,
        "upstream": upstream,
        "before": before,
        "after": after,
        "updated": before != after,
        "commits": commits,
        "editable": info.editable,
        "rebuild_command": shlex.join(cmd),
    }
    _emit_report(report, as_json)
    return 0
