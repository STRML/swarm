"""Install the `swarm` compatibility command for installations migrated from swarm."""

import json
import os
import shlex
import shutil
import stat
import sys
import tempfile


MARKER = "# swarm was renamed to thebees. This shim keeps old commands working."
def shim(executable):
    return f"""#!/bin/sh
{MARKER}
echo "warning: 'swarm' is now 'thebees'; running: thebees $*" >&2
exec {shlex.quote(executable)} "$@"
"""


def legacy_paths():
    """Paths only a pre-rename swarm install creates; the thebees fallbacks read these same paths."""
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return (
        os.path.expanduser("~/.config/swarm"),
        os.path.join(xdg_config, "swarm"),
        os.path.expanduser("~/.config/messagebus/swarm.yaml"),
    )


def migrated():
    """Return whether this machine ran swarm before the rename."""
    return any(os.path.lexists(path) for path in legacy_paths())


def _is_our_shim(path):
    try:
        with open(path, encoding="utf-8") as source:
            return any(line.rstrip("\n") == MARKER for line in source)
    except OSError:
        return False


def _shim_target(path):
    try:
        with open(path, encoding="utf-8") as source:
            for line in source:
                if line.startswith("exec "):
                    words = shlex.split(line)
                    if len(words) == 3 and words[0] == "exec" and words[2] == "$@":
                        return words[1]
    except (OSError, ValueError):
        pass
    return None


def _thebees_executable(path_fallback=True):
    """The thebees command that is running; PATH only when the caller allows it (python -m thebees init)."""
    invocation = sys.argv[0] if sys.argv else ""
    if os.path.basename(invocation) == "thebees":
        executable = invocation if os.path.sep in invocation else shutil.which(invocation)
    elif path_fallback:
        executable = shutil.which("thebees")
    else:
        executable = None
    return os.path.abspath(executable) if executable else None


def _write_shim(target, executable, replace):
    directory = os.path.dirname(target)
    descriptor, temporary = tempfile.mkstemp(prefix=".swarm-", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(shim(executable))
        os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR |
                 stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
        if replace:
            os.replace(temporary, target)
        else:
            os.link(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass


def _shim_matches(path, executable):
    target = _shim_target(path)
    return bool(
        os.access(path, os.X_OK)
        and target and os.path.isfile(target) and os.access(target, os.X_OK)
        and os.path.realpath(target) == os.path.realpath(executable)
    )


def _repair_shim(path, executable):
    if _shim_matches(path, executable):
        return {"status": "already_installed", "path": path}
    directory = os.path.dirname(path)
    if not os.access(directory, os.W_OK):
        return _note(f"cannot update {path}: directory {directory} is not writable")
    _write_shim(path, executable, replace=True)
    return {"status": "installed", "path": path}


def _existing_shim(path, executable):
    if not _is_our_shim(path):
        return _note(f"{path} already exists and was left untouched")
    return _repair_shim(path, executable)


def _note(message):
    return {"status": "note", "note": message}


def install_swarm_alias(was_migrated=None, executable=None):
    """Install the legacy command when a swarm footprint exists; return None when it does not."""
    try:
        if was_migrated is False or (was_migrated is None and not migrated()):
            return None

        executable = executable or _thebees_executable()
        if not executable:
            return _note("thebees is not on PATH, so the swarm alias was not installed")
        target = os.path.join(os.path.dirname(executable), "swarm")
        found = shutil.which("swarm")
        if found:
            if _is_our_shim(found):
                return _repair_shim(found, executable)
            return _note(f"swarm already resolves to {found}; remove it to use the migrated alias")
        if os.path.lexists(target):
            return _existing_shim(target, executable)

        directory = os.path.dirname(target)
        if not os.access(directory, os.W_OK):
            return _note(f"cannot install {target}: directory {directory} is not writable")

        try:
            _write_shim(target, executable, replace=False)
        except FileExistsError:
            return _existing_shim(target, executable)
        return {"status": "installed", "path": target}
    except Exception as exc:  # noqa: BLE001
        return _note(f"cannot install swarm alias: {exc}")


def ensure_swarm_alias():
    """Install the alias on the first command run on a migrated machine; say so once.

    Notes stay quiet here so a standing one (a foreign swarm on PATH) is not printed on every
    command; init and selfupdate report them. A process started as python -m (a spawned worker)
    does not know which thebees runs it, so it installs nothing.
    """
    if migrated() is False:
        return
    executable = _thebees_executable(path_fallback=False)
    if executable is None:
        return
    result = install_swarm_alias(True, executable)
    if result and result["status"] == "installed":
        print(f"thebees: installed the swarm alias at {result['path']}", file=sys.stderr)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    executable = args[args.index("--executable") + 1] if "--executable" in args else None
    result = install_swarm_alias(executable=executable)
    if result is not None:
        print(json.dumps(result))


if __name__ == "__main__":
    main()
