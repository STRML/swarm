"""Install and check Codex's opt-in policy for thebees room commands."""
import contextlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

from thebees.config import codex_home

VERBS = ("send", "poll", "state", "tail", "roster", "wait", "search", "notes")
RULE = f'prefix_rule(pattern=["thebees", {json.dumps(VERBS)}], decision="allow")'.encode("ascii")
MISSING = "missing (thebees init --codex-rule)"
MAX_RULE_BYTES = 1024 * 1024
MAX_RULE_FILES = 64
SCOPE = (
    "The rule covers every Codex session using this CODEX_HOME. It allows thebees "
    f"{', '.join(VERBS)} outside the sandbox without review. "
    "A session without THEBEES_AGENT can post as any member, move any cursor, and set any member's state and notes "
    "on the configured Redis. Sessions can read every live and archived room. "
    "File posts read up to 1 MiB under the directory where the command runs. "
    "Use a thebees executable, package, and interpreter that workspaces cannot modify. "
    "Use thebees stop or thebees done for lifecycle commands, which are outside this rule."
)


def rules_path():
    return Path(codex_home()) / "rules" / "default.rules"


def _contains_rule(data):
    return any(line.partition(b"#")[0].strip() == RULE for line in data.splitlines())


def _inside_home(path, home):
    resolved = path.resolve()
    if not resolved.is_relative_to(home):
        raise ValueError(f"{path} points outside CODEX_HOME")
    return resolved


def _replace_rule(directory, name, data, mode):
    temporary = f".thebees-rule-{uuid4().hex}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


@contextlib.contextmanager
def _rule_directory(home, path, *, create=False):
    if create:
        home.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(home, flags)
    try:
        for part in path.relative_to(home).parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=directory)
                except FileExistsError:
                    pass
                else:
                    os.fsync(directory)
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


def _read_rule(directory, name, limit=None):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as existing:
        info = os.fstat(existing.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Codex rules must be a regular file")
        if limit is not None and (info.st_size > limit or info.st_nlink != 1):
            raise ValueError("Codex rules exceed the inspection limit or have multiple links")
        data = existing.read() if limit is None else existing.read(info.st_size + 1)
        if limit is not None and len(data) != info.st_size:
            raise ValueError("Codex rules changed while reading")
        return data, stat.S_IMODE(info.st_mode)


def _append_rule(directory, name):
    try:
        data, mode = _read_rule(directory, name)
    except FileNotFoundError:
        data, mode = b"", 0o600
    if _contains_rule(data):
        return "already present in"
    separator = b"\n" if data and not data.endswith(b"\n") else b""
    _replace_rule(directory, name, data + separator + RULE + b"\n", mode)
    return "wrote"


def install():
    import fcntl

    path = rules_path()
    home = path.parent.parent.resolve()
    _inside_home(path.parent, home)
    target = _inside_home(path, home)
    with _rule_directory(home, target.parent, create=True) as directory:
        # Lock the directory, which keeps its inode across atomic replacements.
        fcntl.flock(directory, fcntl.LOCK_EX)
        action = _append_rule(directory, target.name)
    return f"{action} {path}. {SCOPE}"


def _policy_check(binary, *args):
    return subprocess.run(
        [binary, "execpolicy", "check", *args], capture_output=True, text=True, timeout=2,
    )


def _read_policies():
    rules = rules_path().parent
    home = rules.parent.resolve()
    directory = _inside_home(rules, home)
    contents = {}
    remaining = MAX_RULE_BYTES
    with _rule_directory(home, directory) as folder, os.scandir(folder) as entries:
        for entry in entries:
            if not entry.name.endswith(".rules"):
                continue
            if len(contents) >= MAX_RULE_FILES:
                raise ValueError("too many Codex rules files")
            target = _inside_home(directory / entry.name, home)
            with _rule_directory(home, target.parent) as source:
                data, _ = _read_rule(source, target.name, remaining)
            contents[entry.name] = data
            remaining -= len(data)
    return contents


def status(binary):
    try:
        contents = _read_policies()
    except (OSError, ValueError, RuntimeError):
        return MISSING
    if binary and contents:
        try:
            if _policy_check(binary, "--help").returncode == 0:
                # Pass private copies so the checker sees exactly the validated bytes.
                with tempfile.TemporaryDirectory(prefix="thebees-policy-") as directory:
                    paths = [Path(directory) / name for name in sorted(contents)]
                    for path in paths:
                        path.write_bytes(contents[path.name])
                    return _effective_status(binary, paths)
        except FileNotFoundError:
            pass
        except (OSError, subprocess.TimeoutExpired):
            return "overridden"
    return "ok" if any(map(_contains_rule, contents.values())) else MISSING


def _effective_status(binary, files):
    rules = [arg for path in files for arg in ("--rules", str(path))]
    missing = False
    for verb in VERBS:
        try:
            result = _policy_check(binary, *rules, "--", "thebees", verb)
            if result.returncode:
                return "overridden"
            decision = json.loads(result.stdout).get("decision")
        except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
            return "overridden"
        if decision not in ("allow", None):
            return "overridden"
        missing |= decision is None
    return MISSING if missing else "ok"


def legacy_thebees(binary):
    if not binary:
        return False
    for verb in VERBS:
        try:
            result = subprocess.run([binary, verb, "--help"], capture_output=True, text=True, timeout=2)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and re.search(r"(?m)^\s*--url(?:[ =]|$)", result.stdout):
            return True
    return False


def workspace_warnings(binary):
    cwd = Path.cwd()
    workspace = next((path for path in (cwd, *cwd.parents) if (path / ".git").exists()), cwd)
    warnings = []
    if binary:
        executable = Path(binary).absolute()
        if executable.is_relative_to(workspace) or executable.resolve().is_relative_to(workspace):
            warnings.append(f"thebees executable is inside the current workspace: {binary}")
    if Path(__file__).resolve().is_relative_to(workspace):
        warnings.append("thebees Python package is inside the current workspace")
    return warnings
