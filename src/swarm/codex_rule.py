"""Install and check Codex's opt-in policy for Swarm room commands."""
import contextlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from uuid import uuid4

from swarm.config import codex_home

VERBS = ("send", "poll", "state", "tail", "roster", "wait")
RULE = f'prefix_rule(pattern=["swarm", {json.dumps(VERBS)}], decision="allow")'.encode("ascii")
MISSING = "missing (swarm init --codex-rule)"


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
    temporary = f".swarm-rule-{uuid4().hex}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fchmod(output.fileno(), mode)
            os.fsync(output.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _append_rule(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        data, mode = b"", 0o600
    else:
        with os.fdopen(fd, "rb") as existing:
            info = os.fstat(existing.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("Codex rules must be a regular file")
            data, mode = existing.read(), stat.S_IMODE(info.st_mode)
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
    home.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(home, flags)
    try:
        for part in target.parent.relative_to(home).parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, dir_fd=directory)
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        # Lock the directory, which keeps its inode across atomic replacements.
        fcntl.flock(directory, fcntl.LOCK_EX)
        action = _append_rule(directory, target.name)
    finally:
        os.close(directory)
    return (
        f"{action} {path}. Allows swarm {', '.join(VERBS)} outside the Codex sandbox without review. "
        "This grants Redis room messaging, roster changes, and reads across rooms and archives. "
        "File posts can read up to 1 MiB under the current directory. Use a trusted Swarm installation."
    )


def _policy_check(binary, *args):
    return subprocess.run(
        [binary, "execpolicy", "check", *args], capture_output=True, text=True, timeout=2,
    )


def status(binary):
    files = sorted(path for path in rules_path().parent.glob("*.rules") if path.is_file())
    if binary and files:
        try:
            if _policy_check(binary, "--help").returncode == 0:
                return _effective_status(binary, files)
        except FileNotFoundError:
            pass
        except (OSError, subprocess.TimeoutExpired):
            return "overridden"
    for path in files:
        try:
            if _contains_rule(path.read_bytes()):
                return "ok"
        except OSError:
            continue
    return MISSING


def _effective_status(binary, files):
    rules = [arg for path in files for arg in ("--rules", str(path))]
    missing = False
    for verb in VERBS:
        try:
            result = _policy_check(binary, *rules, "--", "swarm", verb)
            if result.returncode:
                return "overridden"
            decision = json.loads(result.stdout).get("decision")
        except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
            return "overridden"
        if decision not in ("allow", None):
            return "overridden"
        missing |= decision is None
    return MISSING if missing else "ok"


def legacy_swarm(binary):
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
            warnings.append(f"Swarm executable is inside the current workspace: {binary}")
    if Path(__file__).resolve().is_relative_to(workspace):
        warnings.append("Swarm Python package is inside the current workspace")
    return warnings
