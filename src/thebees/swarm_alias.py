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


def _thebees_executable():
    """The thebees command that is running, else (python -m thebees) the first one on PATH."""
    invocation = sys.argv[0] if sys.argv else ""
    if os.path.basename(invocation) == "thebees":
        executable = invocation if os.path.sep in invocation else shutil.which(invocation)
    else:
        executable = shutil.which("thebees")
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
    try:
        with open(path, encoding="utf-8") as source:
            current = source.read() == shim(executable)
    except OSError:
        return False
    return current and os.access(path, os.X_OK) and os.access(executable, os.X_OK)


def _shadow_note(target):
    found = shutil.which("swarm")
    if found and os.path.abspath(found) != target:
        return f"swarm resolves to {found} first on PATH, so the alias at {target} is not used"
    return None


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


def _install_at(target, executable):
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


def install_swarm_alias(was_migrated=None, executable=None):
    """Install the legacy command when a swarm footprint exists; return None when it does not."""
    try:
        if was_migrated is False or (was_migrated is None and not migrated()):
            return None

        executable = executable or _thebees_executable()
        if not executable:
            return _note("thebees is not on PATH, so the swarm alias was not installed")
        target = os.path.join(os.path.dirname(executable), "swarm")
        result = _install_at(target, executable)
        if result["status"] != "note" and (shadow := _shadow_note(target)):
            result["note"] = shadow
        return result
    except Exception as exc:  # noqa: BLE001
        return _note(f"cannot install swarm alias: {exc}")


def report_line(alias):
    """The one text line init and selfupdate print for an install outcome; nothing when unchanged."""
    if not alias:
        return ""
    lines = []
    if alias["status"] == "installed":
        lines.append(f"swarm alias: installed at {alias['path']}")
    if alias.get("note"):
        lines.append(f"note:    {alias['note']}")
    return "\n".join(lines)


def main(argv=None):
    """Run by selfupdate in a fresh interpreter, so the installer is the package just installed."""
    args = list(sys.argv[1:] if argv is None else argv)
    print(json.dumps(install_swarm_alias(executable=args[0] if args else None)))


if __name__ == "__main__":
    main()
