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


def account_check(folder, kind, agent, argv):
    control = folder / f"{agent}.account"
    mode = control.read_text().strip() if control.exists() else "error"
    with (folder / "account.log").open("a") as log:
        log.write(json.dumps({
            "agent": agent, "kind": kind, "mode": mode, "argv": argv,
            "profile": os.environ.get("THEBEES_FAKE_PROFILE", ""),
            "thebees_env": sorted(key for key in os.environ if key.startswith("THEBEES_")),
        }) + "\n")
    initialized = False
    for line in sys.stdin:
        request = json.loads(line)
        method = request.get("method")
        if method == "initialize":
            emit(id=request["id"], result={})
        elif method == "initialized":
            initialized = True
        elif method == "account/rateLimits/read" and initialized:
            if mode == "error":
                emit(id=request["id"], error={"code": -32000, "message": "usage check failed"})
                continue
            if mode == "deep":
                print('{"ignored":' + "[" * 2000 + "0" + "]" * 2000 + "}", flush=True)
            emit(method="account/rateLimits/updated", params={})
            limits = {"rateLimitReachedType": "workspace_owner_credits_depleted" if mode == "depleted" else None}
            if mode == "ready":
                limits["credits"] = {"hasCredits": False}
            result = {"rateLimits": limits, "ordinaryUsageAllowed": mode == "ready"}
            if mode == "malformed":
                result["ordinaryUsageAllowed"] = None
            emit(id=request["id"], result=result)
    return 0


def main():
    folder, kind, *argv = sys.argv[1:]
    folder = Path(folder)
    agent = os.environ.get("THEBEES_AGENT") or os.environ.get("FAKE_ACCOUNT_AGENT", "")
    if kind == "codex" and argv[-1:] == ["app-server"]:
        return account_check(folder, kind, agent, argv)
    mode_file = folder / f"{agent}.mode"
    mode = (mode_file if mode_file.exists() else folder / "mode").read_text().strip()
    prompt = argv[-1] if kind == "omp" else sys.stdin.read()
    with (folder / "seat.log").open("a") as log:
        log.write(json.dumps({
            "agent": agent, "mode": mode, "prompt": prompt, "argv": argv,
            "cwd": os.getcwd(), "files": sorted(os.listdir()), "at": time.monotonic(),
            "session": os.environ.get("THEBEES_SESSION", ""),
            "thebees_env": sorted(key for key in os.environ if key.startswith("THEBEES_")),
        }) + "\n")

    if mode == "gated-success":
        deadline = time.monotonic() + 60
        while not (folder / f"release-{agent}").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        mode = "success"
    if mode == "claude-plan" and "cheap" in argv:
        mode = "success"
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
            "claude-billing": CREDITS,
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
