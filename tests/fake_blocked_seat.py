"""Emit harness events and record exactly what reached the launcher."""
import json
import os
from pathlib import Path
import signal
import sys
import time


CREDITS = "Your workspace is out of credits. Add credits to continue."
RESET = "Usage limit reached. Try again at 09:00 UTC."
STALE = "exec runtime was replaced\nUnknown process id 43025"


def emit(**event):
    print(json.dumps(event), flush=True)


def main():
    folder, kind, *argv = sys.argv[1:]
    folder = Path(folder)
    agent = os.environ.get("SWARM_AGENT", "")
    mode_file = folder / f"{agent}.mode"
    mode = (mode_file if mode_file.exists() else folder / "mode").read_text().strip()
    prompt = argv[-1] if kind == "omp" else sys.stdin.read()
    with (folder / "seat.log").open("a") as log:
        log.write(json.dumps({
            "agent": agent, "mode": mode, "prompt": prompt, "argv": argv,
            "cwd": os.getcwd(), "files": sorted(os.listdir()), "at": time.monotonic(),
            "session": os.environ.get("SWARM_SESSION", ""),
        }) + "\n")

    if mode == "success":
        emit(type="item.completed", item={"type": "agent_message", "text": "fake turn completed"})
        return 0
    if mode == "timeout":
        time.sleep(10)
        return 2
    if mode == "kill":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "runtime":
        print(STALE, file=sys.stderr)
        return 1
    if mode == "omp-auth":
        emit(type="turn_end", message={
            "role": "assistant", "stopReason": "error",
            "errorMessage": "401 Unauthorized: invalid API key",
        })
        return 1
    if mode.startswith("claude-"):
        reason = {
            "claude-auth": "Not logged in · Please run /login",
            "claude-plan": "Your subscription plan does not include Claude Code.",
        }[mode]
        emit(type="result", subtype="success", is_error=True, result=reason)
        return 1

    emit(type="thread.started", thread_id="fake-thread")
    emit(type="turn.started")
    if mode == "quoted":
        for item in (
            {"type": "agent_message", "text": CREDITS},
            {"type": "command_execution", "aggregated_output": CREDITS},
        ):
            emit(type="item.completed", item=item)
        return 7
    if mode == "edited":
        Path("partial-work.txt").write_text("already edited\n")
    reason = RESET if mode == "reset" else CREDITS
    if mode in ("noisy", "reset"):
        print(STALE, file=sys.stderr)
    emit(type="error", message=reason)
    emit(type="turn.failed", error={"message": reason})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
