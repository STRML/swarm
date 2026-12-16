"""In-process runner for synchronous `thebees` CLI invocations in tests.

Eliminates the ~150-400 ms Python + redis.asyncio startup tax paid by every
`subprocess.run([sys.executable, "-m", "thebees", ...])` call while preserving
exact `subprocess.CompletedProcess` semantics (argv, env, cwd, stdin/stdout/stderr,
exit codes, and module cache isolation).

Falls back to a real subprocess automatically when called off the main thread
(so `os.environ` / `sys.std*` / `os.getcwd()` are never mutated concurrently) or
for commands that inherit OS file descriptors directly (`headroom tee`).
"""
import io
import os
import subprocess
import sys
import threading
from unittest import mock

from thebees import blocks, cli, session_model

_LOADED_SRC = os.path.realpath(os.path.dirname(os.path.dirname(cli.__file__)))


class _BufferedTextStream(io.TextIOWrapper):
    """Non-TTY text stream backed by BytesIO so both `.read()/write()` and `.buffer` work."""

    def isatty(self):
        return False


def _subcommand(argv):
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return None, []
        if tok in ("--url", "--room"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, argv[i + 1:]
    return None, []


def _needs_subprocess(argv, env):
    # If a test points PYTHONPATH at a different package copy (e.g. stripped wheel),
    # it must run a fresh Python process to import from that path.
    if env is not None and "PYTHONPATH" in env:
        first = env["PYTHONPATH"].split(os.pathsep)[0]
        if first and os.path.realpath(first) != _LOADED_SRC:
            return True
    cmd, rest = _subcommand(argv)
    # `headroom tee` spawns a child inheriting OS fd 1/2 directly and forwards signals.
    if cmd == "headroom":
        pos = [t for t in rest if not t.startswith("-")]
        return bool(pos and pos[0] == "tee")
    return False


def _reap_later(procs):
    """Reap detached worker Popen children when they exit (matching PID 1 after `thebees spawn` exits)."""
    for proc in procs:
        if proc.poll() is None:
            threading.Thread(target=proc.wait, daemon=True).start()


def run_cli_inproc(argv, *, env=None, stdin=None, cwd=None, timeout=60):
    """Run `thebees <argv>` in-process and return a `subprocess.CompletedProcess`."""
    argv = [str(a) for a in argv]
    if threading.current_thread() is not threading.main_thread() or _needs_subprocess(argv, env):
        return subprocess.run(
            [sys.executable, "-m", "thebees", *argv],
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
            cwd=cwd,
            timeout=timeout,
        )

    in_bytes = b"" if stdin is None else (stdin if isinstance(stdin, bytes) else stdin.encode("utf-8"))
    in_stream = _BufferedTextStream(io.BytesIO(in_bytes), encoding="utf-8", errors="replace")
    out_buf = io.BytesIO()
    err_buf = io.BytesIO()
    out_stream = _BufferedTextStream(out_buf, encoding="utf-8", errors="replace", newline="\n")
    err_stream = _BufferedTextStream(err_buf, encoding="utf-8", errors="replace", newline="\n")

    prev_argv = sys.argv
    prev_in, prev_out, prev_err = sys.stdin, sys.stdout, sys.stderr
    prev_cwd = os.getcwd() if cwd is not None else None
    env_patch = mock.patch.dict(os.environ, env, clear=True) if env is not None else None

    cmd, _ = _subcommand(argv)
    spawned_procs = []
    popen_patch = None
    if cmd in ("spawn", "restart"):
        real_popen = subprocess.Popen

        def _tracking_popen(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            spawned_procs.append(proc)
            return proc

        popen_patch = mock.patch.object(subprocess, "Popen", side_effect=_tracking_popen)

    blocks.warn_bad_mark.cache_clear()
    session_model.clear_cache()
    rc = 0
    if env_patch is not None:
        env_patch.start()
    if popen_patch is not None:
        popen_patch.start()
    try:
        if cwd is not None:
            os.chdir(cwd)
        sys.argv = ["thebees", *argv]
        sys.stdin, sys.stdout, sys.stderr = in_stream, out_stream, err_stream
        try:
            res = cli.main(argv)
            rc = 0 if res is None else int(res)
        except SystemExit as exc:
            if exc.code is None:
                rc = 0
            elif isinstance(exc.code, int):
                rc = exc.code
            else:
                err_stream.write(f"{exc.code}\n")
                rc = 1
    finally:
        out_stream.flush()
        err_stream.flush()
        sys.argv = prev_argv
        sys.stdin, sys.stdout, sys.stderr = prev_in, prev_out, prev_err
        if prev_cwd is not None:
            os.chdir(prev_cwd)
        if popen_patch is not None:
            popen_patch.stop()
        if env_patch is not None:
            env_patch.stop()
        out_stream.detach()
        err_stream.detach()
        if spawned_procs:
            _reap_later(spawned_procs)

    return subprocess.CompletedProcess(
        args=[sys.executable, "-m", "thebees", *argv],
        returncode=rc,
        stdout=out_buf.getvalue().decode("utf-8", errors="replace"),
        stderr=err_buf.getvalue().decode("utf-8", errors="replace"),
    )
