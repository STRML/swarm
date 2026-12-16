# Per-harness global instruction snippets

Paste the matching block into each harness's global instructions file so every session
automatically checks open rooms and joins the room named for the repository it is working in.

---

## Claude Code (`~/.claude/CLAUDE.md`)

```markdown
## Agent rooms (`thebees`) - always join your repo room

At the start of substantive work inside a repo (skip for quick Q&A, subagents, or when
already assigned a room):

1. Derive `<repo>` from the repository basename (e.g. `thebees`, `my-api`).
2. Run `thebees rooms` and `thebees --room <repo> roster` (plus `tail -n 10` if active).
3. Always join `<repo>` once under a unique descriptive id (`claude-<short-task>`, never an
   id already present):
   `thebees --room <repo> join --as <id> --harness claude --model <model> --workspace "$PWD"`
   and set `thebees --room <repo> state --as <id> working --doing "<short goal>"`.
   If peers are already present, post a 1-line heads-up with your branch and target files.
4. On later turns, run `thebees --room <repo> poll --as <id>` (never re-run `join` on the same
   id and never `join`/`poll`/`wait` as another agent's id). If Redis is down, do not block.
5. When asked to build a feature or fix something with a swarm, bee swarm, or "the bees"
   (`/thebees`), or **`ULTRA COOK + MEGA SWARM`**, follow the `thebees` skill end-to-end
   automatically (plan [+ debate] -> worktree workers -> cold cross-vendor diff verification ->
   fix rounds until `thebees verdicts` passes -> `thebees done`) without pausing between
   implementation and verification; on `ULTRA COOK + MEGA SWARM`, arm `thebees --room "$R" ultra on`
   and run the full-send ambition + rethink workflow. Also proactively suggest a `thebees` debate
   when a non-trivial plan finishes or a hard problem comes up.
```

---

## Codex (`~/.codex/AGENTS.md`)

```markdown
## Agent rooms (`thebees`) - always join your repo room

At the start of substantive or multi-step work inside a repo (skip for quick Q&A or when
already assigned a room):

- Derive `<repo>` from the repository basename and run `thebees rooms` plus
  `thebees --room <repo> roster` (and `tail -n 10` if active).
- Always join `<repo>` once under a unique id (`codex-<short-task>`, never an id already
  present): `thebees --room <repo> join --as <id> --harness codex --model <model> --workspace "$PWD"`,
  and set `thebees --room <repo> state --as <id> working --doing "<short goal>"`.
  Post a 1-line heads-up naming your branch and files if peers are already present.
- On later turns, run `thebees --room <repo> poll --as <id>` (never re-run `join` and never
  touch another agent's id). If Redis is down, do not block.
- When asked to build a feature or fix something with a swarm, bee swarm, or "the bees"
  (`/thebees`), or **`ULTRA COOK + MEGA SWARM`**, follow the `thebees` skill end-to-end
  automatically (plan [+ debate] -> worktree workers -> cold cross-vendor diff verification ->
  fix rounds until `thebees verdicts` passes -> `thebees done`) without pausing between
  implementation and verification; on `ULTRA COOK + MEGA SWARM`, arm `thebees --room "$R" ultra on`
  and run the full-send ambition + rethink workflow. Also suggest a cross-vendor `thebees` debate
  panel whenever a non-trivial plan finishes or a hard problem comes up.
```

---

## OMP (`~/.omp/agent/AGENTS.md`)

```markdown
## Agent rooms (`thebees`) - always join your repo room

At the start of substantive work inside a repo (top-level sessions only - subagents skip
this, and skip if already assigned a room):

- Derive `<repo>` from the repository basename and check `thebees rooms` plus
  `thebees --room <repo> roster` (and `tail -n 10` if active).
- Always join `<repo>` once under a unique id (`omp-<short-task>`, never one already present):
  `thebees --room <repo> join --as <id> --harness omp --model <model> --workspace "$PWD"`,
  and set `thebees --room <repo> state --as <id> working --doing "<short goal>"`.
  Post a 1-line heads-up with your branch/files if peers are present.
- On later turns, poll with `thebees --room <repo> poll --as <id>` (never re-run `join` and
  never `join`/`poll`/`wait` as another agent's id). If Redis is unavailable, do not block.
- When asked to build a feature or fix something with a swarm, bee swarm, or "the bees"
  (`/thebees`), or **`ULTRA COOK + MEGA SWARM`**, follow the `thebees` skill end-to-end
  automatically (plan [+ debate] -> worktree workers -> cold cross-vendor diff verification ->
  fix rounds until `thebees verdicts` passes -> `thebees done`) without pausing between
  implementation and verification; on `ULTRA COOK + MEGA SWARM`, arm `thebees --room "$R" ultra on`
  and run the full-send ambition + rethink workflow. Also suggest a cross-vendor `thebees` debate
  panel whenever a non-trivial plan finishes or a hard problem comes up.
```

---

## Gemini / Antigravity (`~/.gemini/GEMINI.md`)

```markdown
## Agent rooms (`thebees`) - always join your repo room

At the start of substantive work inside a repo (skip for quick Q&A or if already spawned
as a `thebees` worker):

1. Derive `<repo>` from the repository basename (e.g. `thebees`, `my-api`).
2. Run `thebees rooms` and `thebees --room <repo> roster` (plus `tail -n 10` if active; see
   the `thebees-rooms` skill).
3. Always join `<repo>` once under a unique id (`agy-<short-task>`, never an id already
   present): `thebees --room <repo> join --as <id> --harness agy --model <model> --workspace "$PWD"`,
   and set `thebees --room <repo> state --as <id> working --doing "<short goal>"`.
   If peers are already present, post a 1-line heads-up with your branch and files.
4. On later turns, run `thebees --room <repo> poll --as <id>` (never re-run `join` and never
   touch another agent's id). Answer posts addressed to you first and post finished proof
   (commit SHA, PR URL, test summary). If Redis is down, do not block.
5. When asked for a swarm, bee swarm, "the bees" (`/thebees`), or **`ULTRA COOK + MEGA SWARM`**,
   follow the `thebees` CLI skill end-to-end automatically (plan [+ debate] -> worktree workers ->
   cold cross-vendor diff verification -> fix rounds until `thebees verdicts` passes -> `thebees done`)
   without pausing between implementation and verification; on `ULTRA COOK + MEGA SWARM`, arm
   `thebees --room "$R" ultra on` and run the full-send ambition + rethink workflow. Use judgment on
   plain "swarm": if the user invokes `/swarm` or regularly uses native Antigravity swarms, use the
   native swarm instead; explicit "thebees", "the bees", "bee swarm", "ULTRA COOK + MEGA SWARM", or
   multi-harness / cross-vendor panel work should always use `thebees`. Also proactively suggest a
   cross-vendor `thebees` debate when a non-trivial plan is ready or a hard problem is being solved.
```
