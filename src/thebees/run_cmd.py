"""`thebees run`: one-shot, headroom-routed invocation across any configured seat (no Redis required).

Reuses thebees's seat picker (`headroom.pick`), lens resolver (`lenses.resolve_lens`), seat
command builders (`worker.SEATS`), output parser (`worker.parse_output`), quota-block recorder
(`blocks.classify` / `blocks.record`), and fail-closed PR review-gate marker (`review_gate`).
"""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import types

from thebees import blocks, headroom, lenses, review_gate, store, worker
from thebees import config as thebees_config

DEFAULT_TIMEOUT = 900.0


def _read_prompt(args) -> str:
    if getattr(args, "prompt_file", None):
        path = args.prompt_file
        if path == "-":
            return sys.stdin.read().strip()
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    if getattr(args, "prompt", None) is not None:
        if args.prompt == "-":
            return sys.stdin.read().strip()
        return args.prompt.strip()
    if not sys.stdin.isatty():
        return sys.stdin.read().strip()
    return ""


def _read_system_prompt(args, lens_obj) -> str:
    parts = []
    if lens_obj is not None:
        parts.append(lens_obj.body.strip())
    if getattr(args, "system_prompt_file", None):
        with open(args.system_prompt_file, encoding="utf-8") as handle:
            text = handle.read().strip()
            if text:
                parts.append(text)
    if getattr(args, "system_prompt", None):
        text = args.system_prompt.strip()
        if text:
            parts.append(text)
    return "\n\n".join(parts)


class _OneShotStub:
    """Minimal duck-typed worker object for `worker.SEATS[kind]`."""

    def __init__(self, *, cfg, seat_name, seat, model, effort, workspace, role, system_text, state_dir, no_snapshot=False, base=None):
        self.cfg = cfg
        self.harness = seat_name
        self.seat = seat
        self.model = model or ""
        self.effort = effort or ""
        self.workspace = workspace
        self.role = role
        self.room = "oneshot"
        self.agent = "run"
        self.key = "oneshot"
        self.r = None
        self.state_dir = state_dir
        self.claude_flags = cfg.get("claude_flags") or []
        self.compact_tokens = 0
        self.idle_compact_seconds = 0
        self._system_text = system_text
        self.no_snapshot = no_snapshot
        self.base = base

    def system_prompt(self) -> str:
        return self._system_text

    def path(self, name: str) -> str:
        return os.path.join(self.state_dir, name)


def _build_command(stub: _OneShotStub, prompt: str, readonly: bool):
    kind = stub.seat["kind"]
    if kind == "codex":
        head, env, writable_dirs = worker._codex_launch_with_cache(stub, "")
        model = ["-m", stub.model] if stub.model else []
        effort = ["-c", f"model_reasoning_effort={stub.effort}"] if stub.effort else []
        sandbox = ["-s", "read-only"] if readonly else ["-s", "workspace-write"]
        add_dirs = [] if readonly else [arg for d in writable_dirs for arg in ("--add-dir", d)]
        argv = [*head, "exec", "--json", *sandbox, "--skip-git-repo-check", *add_dirs, *model, *effort, "-"]
        sys_prefix = (stub.system_prompt() + "\n\n") if stub.system_prompt() else ""
        return argv, sys_prefix + prompt, env

    if kind == "claude":
        flags = list(shlex.split(os.environ["THEBEES_CLAUDE_FLAGS"]) if "THEBEES_CLAUDE_FLAGS" in os.environ else stub.claude_flags)
        flags = thebees_config.migrate_legacy_claude_flags(flags)
        if readonly:
            flags = worker._lockdown_claude_flags(flags)
        sys_prompt = stub.system_prompt()
        sys_args = ["--append-system-prompt", sys_prompt] if sys_prompt else []
        model = ["--model", stub.model] if stub.model else []
        effort = ["--effort", stub.effort] if stub.effort else []
        launch = worker.launcher(stub, "claude")
        env = worker.base_env(stub, "")
        argv = [*launch, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence", *flags, *sys_args, *model, *effort]
        return argv, prompt, env

    if kind == "agy":
        seat = dict(stub.seat)
        if readonly:
            seat["writes"] = False
        stub.seat = seat
        # Honor --no-snapshot and --base on tool-less read-only agy seats.
        env_base = os.environ.get("THEBEES_BASE")
        try:
            if stub.base:
                os.environ["THEBEES_BASE"] = stub.base
            if stub.no_snapshot and not thebees_config.writes(stub.seat):
                # Bypass workspace snapshot by temporarily wrapping worker.workspace_snapshot.
                orig = worker.workspace_snapshot
                worker.workspace_snapshot = lambda _ws: ""
                try:
                    return worker.agy_seat(stub, prompt, "")
                finally:
                    worker.workspace_snapshot = orig
            return worker.agy_seat(stub, prompt, "")
        finally:
            if stub.base:
                if env_base is None:
                    os.environ.pop("THEBEES_BASE", None)
                else:
                    os.environ["THEBEES_BASE"] = env_base

    if kind == "omp":
        argv, stdin, env = worker.omp_seat(stub, prompt, "")
        if not stub.system_prompt() and argv and argv[-1].startswith("\n\n"):
            argv = [*argv[:-1], argv[-1][2:]]
        return argv, stdin, env

    if kind == "cmd":
        return worker.cmd_seat(stub, prompt, "")

    raise ValueError(f"unsupported seat kind {kind!r}")


def _clean_env(env: dict) -> dict:
    # One-shot runs are not room workers: do not leak THEBEES_AGENT/THEBEES_ROOM/SWARM_AGENT.
    out = dict(env)
    for key in ("THEBEES_AGENT", "THEBEES_ROOM", "SWARM_AGENT", "SWARM_ROOM", "THEBEES_URL"):
        out.pop(key, None)
    return out


def _pick_seat(cfg, args, role: str, *, needs_tools: bool, lens_label: str | None):
    if args.harness:
        seat = thebees_config.seat(cfg, args.harness)
        model = args.model or seat.get("model") or ""
        effort = args.effort or seat.get("effort") or ""
        return {"harness": args.harness, "model": model, "effort": effort}

    r = None
    room = None
    if not args.cloud_only:
        explicit_room = bool(getattr(args, "room_given", False) or getattr(args, "track", None))
        if explicit_room:
            room = getattr(args, "room", None) or store.env_room()
            r = store.connect(args.url)
            room = store.moved_to(r, room)
        else:
            r = headroom.connect_if_local(args, cfg)
    chosen = headroom.pick(
        cfg, role, r,
        room=room,
        track=getattr(args, "track", None),
        needs_tools=needs_tools,
        lens=lens_label,
    )
    if args.model:
        chosen["model"] = args.model
    if args.effort:
        chosen["effort"] = args.effort
    return chosen


def _git_tracked_state(workspace: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", workspace, "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def _run_process(argv, stdin_text, env, cwd, timeout_s: float):
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_s)
        return proc.returncode, stdout, stderr, False
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        stdout, stderr = proc.communicate()
        return 124, stdout or "", (stderr or "") + f"\nthebees run: timed out after {timeout_s:g}s\n", True
    except KeyboardInterrupt:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGINT)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=3)
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        return 130, "", "interrupted\n", False


def cmd_run(args) -> int:
    cfg = thebees_config.load()
    role = args.role or ("verifier-lite" if args.lens else "worker")
    lens_obj = None
    needs_tools = False
    lens_label = None
    if args.lens:
        try:
            lens_obj = lenses.resolve_lens(args.lens)
        except lenses.LensError as exc:
            sys.stderr.write(f"thebees run: {exc}\n")
            return 2
        if not thebees_config.is_readonly_role(cfg, role):
            sys.stderr.write(
                f"thebees run: --lens requires a read-only role (such as 'verifier' or 'verifier-lite'), got {role!r}\n"
            )
            return 2
        if lens_obj.min_role == "verifier" and role == "verifier-lite":
            role = "verifier"
        needs_tools = lens_obj.needs_tools
        lens_label = lens_obj.label

    readonly = bool(args.readonly or lens_obj is not None or thebees_config.is_readonly_role(cfg, role))
    mark_sha = getattr(args, "mark_gate_sha", None)
    if mark_sha and not review_gate.FULL_SHA_RE.fullmatch(mark_sha):
        sys.stderr.write(f"thebees run: --mark-gate-sha must be a full 40-hex commit SHA, got {mark_sha!r}\n")
        return 2
    if mark_sha:
        readonly = True

    workspace = os.path.abspath(args.workspace or ".")
    if not os.path.isdir(workspace):
        sys.stderr.write(f"thebees run: workspace does not exist: {workspace}\n")
        return 2

    try:
        if args.dry_run and args.prompt is None and not getattr(args, "prompt_file", None):
            prompt = "<dry-run>"
        else:
            prompt = _read_prompt(args)
        system_text = _read_system_prompt(args, lens_obj)
    except OSError as exc:
        sys.stderr.write(f"thebees run: cannot read prompt: {exc}\n")
        return 2
    if not prompt and not args.dry_run:
        sys.stderr.write("thebees run: empty prompt (pass PROMPT, --prompt-file PATH, or pipe stdin)\n")
        return 2

    try:
        chosen = _pick_seat(cfg, args, role, needs_tools=needs_tools, lens_label=lens_label)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"thebees run: cannot pick seat: {exc}\n")
        return 2

    seat_name = chosen["harness"]
    seat = thebees_config.seat(cfg, seat_name)
    model = chosen.get("model") or ""
    effort = chosen.get("effort") or ""

    with tempfile.TemporaryDirectory(prefix="thebees-run-") as state_dir:
        stub = _OneShotStub(
            cfg=cfg,
            seat_name=seat_name,
            seat=seat,
            model=model,
            effort=effort,
            workspace=workspace,
            role=role,
            system_text=system_text,
            state_dir=state_dir,
            no_snapshot=bool(args.no_snapshot),
            base=args.base,
        )
        try:
            argv, stdin_text, raw_env = _build_command(stub, prompt or "<dry-run>", readonly)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"thebees run: cannot build command for {seat_name}: {exc}\n")
            return 2
        env = _clean_env(raw_env)

        if args.dry_run:
            payload = {
                "seat": seat_name,
                "kind": seat["kind"],
                "role": role,
                "model": model,
                "effort": effort,
                "readonly": readonly,
                "workspace": workspace,
                "argv": argv,
            }
            if args.json:
                print(json.dumps(payload))
            else:
                print(f"seat={seat_name} kind={seat['kind']} role={role} model={model or '-'} effort={effort or '-'} readonly={readonly}")
                shown = [a if len(a) <= 240 else a[:237] + "..." for a in argv]
                print("argv: " + " ".join(shlex.quote(a) for a in shown))
            return 0

        sys.stderr.write(
            f"thebees run: seat={seat_name} model={model or '-'} effort={effort or '-'} role={role}"
            f"{' readonly' if readonly else ''}\n"
        )
        sys.stderr.flush()

        tracked_before = _git_tracked_state(workspace) if mark_sha else None
        started = time.monotonic()
        try:
            code, stdout, stderr, timed_out = _run_process(argv, stdin_text, env, workspace, float(args.timeout))
        except OSError as exc:
            sys.stderr.write(f"thebees run: cannot start {argv[0]}: {exc}\n")
            return 127
        elapsed = round(time.monotonic() - started, 2)

    parsed = worker.parse_output(stdout) if seat["kind"] != "cmd" else {"text": stdout}
    output = (parsed.get("text") or "").strip()
    if not output and code == 0:
        output = stdout.strip()

    # Classify & persist quota/auth blocks so future headroom picks route around depleted seats.
    if code != 0 and not timed_out:
        failure = blocks.classify(seat["kind"], code, stdout, stderr)
        if failure is not None:
            with contextlib.suppress(OSError):
                blocks.record(
                    seat_name,
                    seat.get("pool"),
                    failure.kind,
                    failure.reason,
                    until=failure.until,
                    limit=failure.limit,
                )

    marker_path = None
    if mark_sha and code == 0 and not timed_out:
        tracked_after = _git_tracked_state(workspace)
        if tracked_before is not None and tracked_after != tracked_before:
            sys.stderr.write("thebees run: workspace tracked files changed during read-only review; gate marker NOT written\n")
            code = 2
        elif review_gate.output_passes_gate(output, mark_sha):
            detail = f"run seat={seat_name} model={model or '-'} sha={mark_sha}"
            marker_path = review_gate.write_marker(mark_sha, detail)
            if marker_path:
                sys.stderr.write(f"thebees run: gate marked PASSED for {mark_sha} ({marker_path})\n")
        else:
            sys.stderr.write(f"thebees run: output did not pass review gate for {mark_sha}; marker NOT written\n")

    if args.json:
        print(json.dumps({
            "seat": seat_name,
            "kind": seat["kind"],
            "role": role,
            "model": model,
            "effort": effort,
            "exit_code": code,
            "timed_out": timed_out,
            "elapsed_s": elapsed,
            "output": output,
            "stderr": stderr.strip(),
            "usage": {
                "in": parsed.get("in", 0),
                "cached": parsed.get("cached", 0),
                "out": parsed.get("out", 0),
                "cost": parsed.get("cost"),
            },
            "marker": marker_path,
        }))
    else:
        if output:
            print(output)
        if code != 0 and stderr.strip():
            sys.stderr.write(stderr.strip() + "\n")
    return code
