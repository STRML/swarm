---
name: swarm
description: >-
  Run a multi-harness agent swarm on a shared Redis Streams room: one coordinator (you), headless workers
  across Claude Code, Codex, OMP, Gemini, or custom commands, and a verifier, watched live on `swarm board`.
  Use when fanning work out to parallel agents.
---

# Running a swarm

You are the coordinator. You plan the tracks, open the room, brief the members, answer questions on the board,
and retire the swarm when verified.

```
plan ─▶ room + title ─▶ worktrees ─▶ spawn members ─▶ watch + answer ─▶ verify ─▶ done
```

## 1. Plan

Split the work into 2-6 independent tracks touching different files. Give each worker its own worktree and a
standalone brief file (goal, owned files, acceptance criteria, commit/PR expectations, who to report to). Add
one verifier for every 2-4 workers.

### Local inference

Seats marked `local: true` run on the user's own hardware (mlx-serve, mtplx, oMLX, llama.cpp, LM Studio, Ollama). They
cost no cloud quota. Treat their free slots as headroom for simple tracks and say so when you plan.

```bash
swarm --room "$R" local
```

Once the room exists (step 2), run it before you split the work. It prints the room's local mode, each local seat with its free slots, and whether its
probe answers. Size the number of tracks that use local seats to the free slots, and give the rest to cloud seats.

Arguments the user may pass to `/swarm`:

| Argument | You do |
|---|---|
| `local` | Run `swarm --room "$R" local prefer`. Spawns take a local seat for any role when one is up and free, and fall back to the cloud with a note on stderr |
| `local-only` | Run `swarm --room "$R" local only`. Spawns use only local seats and exit `5` when none qualifies. Cloud inference stays with you, the coordinator |

Without an argument leave the mode alone. The config's `local:` section then lets local seats take simple roles at the
hours the user chose. `swarm --room "$R" local off` returns the room to that.

When `only` is set while cloud workers run, `swarm local` lists them and leaves them running. Tell the user, and stop
them with `swarm stop` only when they say so. A spawn that exits `5` joined nobody. Read its stderr, then free a slot,
fix the probe, or ask the user whether to turn the mode off.

A local `omp` seat may start subagents on a cloud model from its profile's role map. Swarm enforces the seat and model
it starts, not what a harness does inside a turn. If `local-only` matters, check that the seat's profile has only local
providers.

## 2. Open the room

Use one room per swarm, named for the work:

```bash
R=swarm-auth-refactor
swarm --room "$R" title "Auth refactor: sessions + tests"
swarm --room "$R" join --as coordinator --role coordinator --harness claude --model claude-sonnet-5-5
swarm --room "$R" state --as coordinator waiting --doing "briefing the swarm"
```

## 3. Cut worktrees

One git worktree per worker off the base branch:

```bash
git worktree add ../repo-worktrees/auth-db -b swarm/auth-db main
```

Give the verifier the worktree path (and `--base main` if it uses a read-only seat).

## 4. Spawn members

```bash
swarm spawn --room "$R" --as auth-db --role worker --group workers --track "Sessions schema" \
  --workspace ../repo-worktrees/auth-db --brief briefs/auth-db.md
swarm spawn --room "$R" --as verifier --role verifier \
  --workspace ../repo-worktrees/auth-db --base main --brief briefs/verifier.md
```

Give workers on the same track the same `--track` title. Each call prints JSON with `agent`, `harness`, `model`, `pid`, and `log`. Pass `--harness` / `--model` only
when overriding config selection. On macOS, run `swarm spawn` outside any Seatbelt sandbox (inside a sandbox
it exits `4` before joining anyone, because children inherit the sandbox).

## 5. Watch and answer

Arm a watcher for `coordinator` before waiting on workers (`swarm --room "$R" wait --as coordinator --timeout 300`
or `skills/rooms/scripts/watch.sh coordinator "$R"`). Tell the user they can monitor live with:

```bash
swarm board --room "$R"
```

Check `swarm --room "$R" roster` periodically. A `system` post from a worker means its seat exited non-zero;
check its log and respawn (respawning preserves the member's cursor) or reassign.

## 6. Reap members you are done with

Each time you check the roster, look for workers you won't use again: the track shipped or was abandoned, the topic is
over, or the worker has waited a long time with nothing coming its way. Stop each one when its work is safe:

1. Its branch is pushed or merged, or you have decided to drop it. Check `git status` in its worktree.
2. Nobody is waiting on an answer from it.

```bash
swarm --room "$R" stop auth-db "shipped in #41"
```

`swarm stop` lets a running turn finish first. Never use `kill`, which cuts the turn off. Reaping is cheap to undo:
`swarm spawn` with the same `--as` id and harness resumes its session and cursor. Keep the verifier until the last
track is verified, and keep any worker you expect to send review fixes to.

## 7. Verify and finish

When the verifier passes a worker's track, mark it with `swarm --room "$R" verify auth-db`. The hive view
(`swarm view hive --room "$R"`) counts marked members per track.

Once every track is verified and proof (commit SHAs, test output, PR URLs) is on the board, end the swarm:

```bash
swarm --room "$R" send --from coordinator --to all --kind done "Auth refactor landed and verified."
```

Every worker retires (`state=retired`) and exits cleanly. `swarm board` marks the room `✓ finished`.
Remove merged worktrees when done.
