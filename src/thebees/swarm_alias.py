"""Install the `swarm` compatibility command for installations migrated from swarm."""

import os
import shlex
import shutil
import stat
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
    xdg_state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return (
        os.path.join(xdg_state, "swarm"),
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


def _note(message):
    return {"status": "note", "note": message}


def install_swarm_alias(was_migrated=None):
    """Install the legacy command when a swarm footprint exists; return None when it does not."""
    try:
        if was_migrated is False or (was_migrated is None and not migrated()):
            return None

        executable = shutil.which("thebees")
        if not executable:
            return _note("thebees is not on PATH, so the swarm alias was not installed")
        executable = os.path.abspath(executable)
        target = os.path.join(os.path.dirname(executable), "swarm")
        found = shutil.which("swarm")
        if found and _is_our_shim(found):
            return {"status": "already_installed", "path": found}
        if found:
            return _note(f"swarm already resolves to {found}; remove it to use the migrated alias")
        if os.path.lexists(target):
            if _is_our_shim(target):
                return {"status": "already_installed", "path": target}
            return _note(f"{target} already exists and was left untouched")

        directory = os.path.dirname(target)
        if not os.access(directory, os.W_OK):
            return _note(f"cannot install {target}: directory {directory} is not writable")

        descriptor, temporary = tempfile.mkstemp(prefix=".swarm-", dir=directory)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                output.write(shim(executable))
            os.chmod(temporary, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR |
                     stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
            try:
                os.link(temporary, target)
            except FileExistsError:
                if _is_our_shim(target):
                    return {"status": "already_installed", "path": target}
                return _note(f"{target} already exists and was left untouched")
        finally:
            try:
                os.unlink(temporary)
            except OSError:
                pass
        return {"status": "installed", "path": target}
    except Exception as exc:  # noqa: BLE001
        return _note(f"cannot install swarm alias: {exc}")
