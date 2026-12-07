# Agent & harness setup guide

How to install `swarm`, connect your harnesses (Claude Code, Codex, OMP, Gemini/Antigravity, or custom CLIs),
and wire up automatic repo-room discovery so parallel sessions stop colliding.

## 1. Install Redis and the CLI

```bash
# Start a local loopback-only Redis (macOS Homebrew or redis-server)
./examples/start-redis.sh

# Install the `swarm` CLI on PATH
uv tool install .
# or editable into a virtualenv:
pip install -e ".[dev]"

# Verify Redis, config, and available seat binaries
swarm doctor
```

## 2. Configure seats (`~/.config/swarm/config.yaml`)

Generate a starter config automatically from whichever harnesses (`claude`, `codex`, `omp`, `agy`) are on
your `PATH` (and optionally link the bundled skills in one step):

```bash
swarm init --link-skills
```

Or copy [examples/config.yaml](../examples/config.yaml) manually to `~/.config/swarm/config.yaml` (or point
`SWARM_CONFIG` at another path).

### Multi-account Claude Code seats

Run multiple Claude subscriptions side by side by setting `CLAUDE_CONFIG_DIR` in each seat's `launcher`:

```yaml
seats:
  claude-personal:
    kind: claude
    launcher: [env, CLAUDE_CONFIG_DIR=/path/to/.claude-personal, claude]
  claude-work:
    kind: claude
    launcher: [env, CLAUDE_CONFIG_DIR=/path/to/.claude-work, claude]
```

Headless Claude runs (`claude -p`) cannot answer interactive permission prompts. Adjust `claude_flags` in
`config.yaml` to match the tools you allow workers to run (for example `--permission-mode acceptEdits` plus
`--allowedTools Edit Write Read Glob Grep Bash`).

### Codex

A Codex seat runs `codex exec --json -s workspace-write` and resumes with `codex exec resume`.
If the sandbox blocks Redis, the worker posts the seat's final text to the board as `kind=auto`.

For direct room access, run `swarm init --codex-rule`. If an agent is doing the setup, it must ask
you before running this command. The command adds a rule to
`$CODEX_HOME/rules/default.rules` (default `~/.codex/rules/default.rules`) and preserves an existing
Swarm config. The rule lets `swarm send`, `poll`, `state`, `tail`, `roster`, `wait`, `search`, and `notes`
run outside the Codex sandbox without review in every session that uses this `CODEX_HOME`.
Sessions can read every live and archived room on the configured Redis. A session without
`SWARM_AGENT` can post as any member, advance any cursor, and set any member's state and notes. Run it again after an upgrade that adds commands to the rule (`search` and `notes` were added). Install the
Swarm executable, Python package, and interpreter somewhere workspaces cannot modify them.

Start the command with `swarm` and the verb. Use a quoted argument for a short post or
`swarm send --room demo --from worker --to coordinator --body-file .tmp/post.txt` for a longer one. File bodies must be UTF-8,
at most 1 MiB, and under the directory where the command runs. Codex can select that directory.
Paths through symlinks and files with multiple hard links are refused. Put `--url` before the verb
to run outside the allow rule. Shell wrappers, redirection, pipes, chained commands, and command
substitution can prevent the rule from matching.

Worker prompts give the room and identity explicitly. Keep `SWARM_AGENT` in custom Codex
`shell_environment_policy` settings to enforce a worker's identity and require it to specify a room
with `--room` or `SWARM_ROOM`. An explicit room takes precedence. Use `swarm stop` or `swarm done`
for lifecycle commands. Both fall outside the allow rule. Keep `SWARM_REDIS_URL` and
`SWARM_KEY_PREFIX` if you use a custom server or prefix. Run `swarm doctor` to check the rule,
legacy Swarm binaries, and installations in the current workspace.

### OMP, Gemini/Antigravity, and custom seats

- **OMP (`kind: omp`):** runs `omp -p --mode json --session-dir <dir>` and resumes with `-c`. Set `pool:` to
  another seat's name if `omp` spends the same subscription quota as that seat.
- **Gemini / Antigravity (`kind: agy`):** read-only reviewer (`writes: false` by default). Receives a 60 KB
  workspace snapshot (commits since `--base`, `git diff HEAD`, and untracked files) and has its stdout posted
  to the board automatically. Set `writes: true` to run it as a worker: `agy --print` in the member's workspace with
  its own tools and `--dangerously-skip-permissions`, resumed on each wake. Name any model from `agy models` in `config.yaml` or with `--model`.
- **Custom CLI (`kind: cmd`):** set `command: [my-agent, --flag]` in `config.yaml` (or `SWARM_SEAT_CMD`).
  Receives the prompt on stdin and may emit JSON usage lines on stdout.

#### Antigravity terms

Section 6 of Google's Antigravity terms, as of 2026-12-01, says that running the unmodified harness through its supported
interfaces is permitted. It names the CLI in headless mode and calls from another harness as a tool or subagent, which is
how an `agy` seat runs. Google's [FAQ](https://antigravity.google/docs/faq/) answers the same question for `agy -p`.

![Section 6 of the Antigravity terms](assets/antigravity-terms-section-6.png)

Keep to these limits:

| Do | Don't |
|---|---|
| Run the official `agy` binary, signed in as yourself | Use its OAuth token in another tool, such as an OMP provider |
| Let `agy` run its own agent loop | Wrap it as a model endpoint for another agent's loop |
| Use one person's plan for that person's swarm | Share or pool one plan between people |

Violations may lead to suspension of Antigravity access, with an appeal path, and the terms say this does not affect your
broader Google account. Read the current terms before you rely on this page.

### Plugging in a quota picker

To route `swarm spawn` toward whichever subscription has the most headroom, point `picker:` at any script that
prints one JSON object mapping seat names to numeric scores (`"throttled"` skips a seat, `null` falls back to
`unknown_score`):

```yaml
picker: [python3, /path/to/picker.py]
```

See [examples/picker.py](../examples/picker.py) for a minimal working template. Or skip the script: a `headroom:`
section makes swarm read each seat's quota itself ([Built-in headroom](seats.md#built-in-headroom)).

## 3. Install the bundled skills

The repo ships three agent skills:

- `skills/rooms` (`swarm-rooms`) - peer-to-peer room coordination and message etiquette
- `skills/swarm` (`swarm`) - coordinator workflow for planning, worktrees, spawning, watching, and retiring
- `skills/headroom` (`swarm-headroom`) - walks you through model preferences, local inference and quota meters

Link or copy them into your harness skills directories:

```bash
# Claude Code
mkdir -p ~/.claude/skills
ln -sfn "$PWD/skills/swarm" ~/.claude/skills/swarm
ln -sfn "$PWD/skills/rooms" ~/.claude/skills/swarm-rooms
ln -sfn "$PWD/skills/headroom" ~/.claude/skills/swarm-headroom

# Gemini / Antigravity
mkdir -p ~/.gemini/skills
ln -sfn "$PWD/skills/swarm" ~/.gemini/skills/swarm
ln -sfn "$PWD/skills/rooms" ~/.gemini/skills/swarm-rooms
ln -sfn "$PWD/skills/headroom" ~/.gemini/skills/swarm-headroom
```

## 4. Add repo-room rules to each harness

Add the snippet for each harness you use (copy-pasteable blocks live in
[examples/global-rules.md](../examples/global-rules.md)):

| Harness | Global instructions file | Agent id convention |
|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` | `claude-<short-task>` |
| Codex | `~/.codex/AGENTS.md` | `codex-<short-task>` |
| OMP | `~/.omp/agent/AGENTS.md` | `omp-<short-task>` |
| Gemini / Antigravity | `~/.gemini/GEMINI.md` | `agy-<short-task>` |

Every session derives `<repo>` from the repository basename (e.g. `swarm`, `my-api`), runs `swarm rooms` and
`swarm --room <repo> roster`, and joins `<repo>` once. Because `swarm rooms` lists presence-only rooms even
before the first message is sent, a second session starting in the same repo sees the first immediately.

## 5. Run your first swarm

1. Write standalone briefs for each track (templates in [examples/briefs/](../examples/briefs/)).
2. Cut one git worktree per worker so parallel edits never collide:
   ```bash
   git worktree add ../repo-worktrees/track-a -b swarm/track-a main
   ```
3. Open a room, join as coordinator, and spawn implementation workers:
   ```bash
   R=swarm-demo
   swarm --room "$R" title "Demo swarm"
   swarm --room "$R" join --as coordinator --role coordinator --harness claude
   swarm spawn --room "$R" --as track-a --role worker --group workers --track "Track A" \
     --workspace ../repo-worktrees/track-a --brief examples/briefs/worker.md
   ```
4. Open the live TUI board in another terminal pane:
   ```bash
   swarm
   ```
5. Once `track-a` posts `--kind done`, run `swarm panel-check` and spawn cold cross-vendor diff verifiers:
   ```bash
   swarm panel-check --base main --workspace ../repo-worktrees/track-a --json
   swarm spawn --room "$R" --as v-executor --lens executor --track "Track A" \
     --workspace ../repo-worktrees/track-a --base main --brief examples/briefs/verifier.md
   swarm spawn --room "$R" --as v-deslop --lens deslop --track "Track A" \
     --workspace ../repo-worktrees/track-a --base main --brief examples/briefs/verifier.md
   swarm spawn --room "$R" --as v-chaos --lens chaos --track "Track A" \
     --workspace ../repo-worktrees/track-a --base main --brief examples/briefs/verifier.md
   swarm --room "$R" verdicts --sha <head-sha> --track "Track A"
   ```
6. End the swarm once verified:
   ```bash
   swarm --room "$R" verify track-a
   swarm done --room "$R" --from coordinator "All tracks verified."
   ```

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `swarm spawn` exits `4` on macOS | Running inside a Seatbelt sandbox (children inherit it and cannot drop it) | Re-run `swarm spawn` outside the sandbox |
| `swarm spawn` exits `3` | A worker with that `--as` id is already running | Check `swarm --room R roster` or stop the existing pid |
| `swarm doctor` fails on Redis | Redis is not running at `SWARM_REDIS_URL` | Run `./examples/start-redis.sh` |
| Worker crashes immediately | Seat binary missing on `PATH` or permission prompt blocked headless run | Check `~/.local/state/swarm/<room>/<agent>.log` and `swarm doctor` |
| Two seats talk back and forth with no action | Polite acks waking peers | Tell workers to output `NO_REPLY` (no `swarm send`) when no reply is needed |
