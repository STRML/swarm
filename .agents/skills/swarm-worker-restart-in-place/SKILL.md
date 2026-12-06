---
name: swarm-worker-restart-in-place
description: Use when a swarm worker must be replaced with a fresh process on current code while keeping its seat, model, role, group and workspace, such as a worker that started before self-reload existed or did not pick up a change to swarm or swarm.yaml.
---

# Restart a swarm worker in place

Stop one waiting worker and spawn it again under the same seat. For several workers, finish and verify one before starting the next.

## First: is a restart needed?

Swarm workers from [STRML/swarm PR 50](https://github.com/STRML/swarm/pull/50) onward re-exec themselves between turns when swarm's source or config changes. Workers started before that change reached the running install need one manual respawn. Compare the process start time (`ps -o lstart= -p <pid>`) with the time the live checkout was updated. A newer worker that still behaves like old code is worth diagnosing before you restart it.

The new process runs whatever the installed swarm contains, so confirm the change is in that install first.

## Inputs

| Input | Where to get it |
|---|---|
| room | the room name |
| seat | the member name, from `swarm --room <room> roster` |
| harness, role, model, workspace | roster, room history, or the original spawn command |
| group membership | roster or the original spawn command |

Do not guess a spawn value. If one cannot be recovered, ask the user.

## Approval

Restarting workers in a room this session does not coordinate needs the user's approval. Name the rooms and seats when asking.

## Steps

1. Run `swarm spawn --help` to confirm the flag names, including how group membership is set. The flags and the redis key below can change between versions.
2. Record the roster line for the seat: role, model, group, workspace.
3. Read the pid from `<state>/<room>/<seat>.pid`, where `<state>` is `$SWARM_STATE_DIR`, else `${XDG_STATE_HOME:-~/.local/state}/swarm` (`swarm doctor` prints it).
4. Read the state with `redis-cli hget <prefix>:member:<room>:<seat> state` against the room's redis (`$SWARM_REDIS_URL`; `<prefix>` is `$SWARM_KEY_PREFIX`, default `swarm`).
5. Continue only if the state is `waiting`. Never stop a worker in the middle of a turn. A `blocked` seat has an account or billing problem that a restart does not fix.
6. Run the helper without `--go` and read the plan.
7. Run it again with `--go`.

Run it from this skill's directory (`scripts/` is relative to it).

```bash
bash scripts/restart-worker.sh <room> <seat> -- \
  --harness <h> --role <role> --model <model> --workspace <path>
# then the same command with --go before <room>
```

Add the group flag and any other original spawn flags after `--`. The script reads `SWARM_REDIS_URL`, `SWARM_KEY_PREFIX` and `SWARM_STATE_DIR` the same way swarm does, and a `--url` on the running worker's command line wins over `SWARM_REDIS_URL`. It checks the pid's command line is `-m swarm ... --room <room> worker <seat>` before it signals anything. It counts the restart confirmed when the new pid is alive and the seat is `waiting` or `working` (a seat with queued messages starts a turn at once), within `RESTART_CONFIRM_SECS` (default 60). If it reports "not confirmed", check the roster before running anything again.

Use SIGTERM on the recorded pid for this. `swarm stop <seat>` is the command for taking a member out of the room at close-out.

## By hand

1. Check that `ps -p <pid> -o command=` shows the swarm worker for this seat.
2. Re-read the state.
3. Send `kill -TERM <pid>`.
4. Poll `kill -0 <pid>` for up to 15 seconds.
5. If the process is still alive, stop and report it. Do not spawn a second worker on the seat.
6. Run `swarm --room <room> spawn --as <seat> --harness <h> --role <role> --model <model> --workspace <path>` with the recorded group.

## Checks

- The pid file holds a new pid and that process is alive.
- The member state reads `waiting`. A worker with queued messages may start a turn at once, so check the roster before calling that a failure.
- `swarm --room <room> roster` shows the same seat, role, model, group and workspace as before.
- `swarm --room <room> tail -n 20` shows no new system error from the seat.

If the spawn fails, the seat is down. Report that first, with the error and the exact respawn command.
