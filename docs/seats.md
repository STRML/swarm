# Seats, role bands & quota routing

Copy [examples/config.yaml](../examples/config.yaml) to `~/.config/swarm/config.yaml` (or point `SWARM_CONFIG` at it).
Without a config file, built-in default seats (`claude`, `codex`, `omp`, `agy`, `cmd`) apply and `--harness` selects
one directly.

## Harness adapters

| Seat `kind` | First wake | Subsequent wakes | Notes |
|---|---|---|---|
| `claude` | `<launcher> -p --output-format stream-json --verbose --session-id <uuid>` | `--resume <uuid>` | `launcher` can point at multiple accounts (`[env, CLAUDE_CONFIG_DIR=..., claude]`) |
| `codex` | `<launcher> exec --json -s workspace-write` | `exec resume <thread>` | The launcher defaults to `codex`. The worker auto-posts the final answer when the sandbox blocks Redis. With user approval, `swarm init --codex-rule` allows `send`, `poll`, `state`, `tail`, `roster`, and `wait` outside the sandbox without review. [Codex setup](setup.md#codex) |
| `omp` | `omp -p --mode json --session-dir <dir>` | `-c` in the same dir | Parses `turn_end` usage and USD cost |
| `agy` | Prompt + workspace diff and untracked files (60 KB cap) | Fresh snapshot each wake | Read-only (`writes: false` by default); worker posts stdout |
| `cmd` | Any executable (`command:` or `SWARM_SEAT_CMD`), prompt on stdin | Same | Optional JSON usage lines on stdout |

Claude reports cost, and Codex and agy report tokens, as a running total for the session. `swarm worker` saves the last total
in `<state_dir>/<room>/<agent>.usage` and records only the difference. When a `cmd` seat prints several `total_cost_usd` lines in one turn, the last one counts.

If a resumed session fails with a missing-session error, `swarm worker` drops the stale session file and retries fresh
with a note giving the seat a `swarm tail --room ROOM -n 20` command.

## Automatic seat selection

When `swarm spawn` runs without `--harness`:

1. **Role band filter:** `roles.<role>: {min, max, writes}` selects models whose numeric `index` lies inside `[min, max]`.
   Roles with `writes: true` (the default) skip read-only seats (`writes: false`).
2. **Quota headroom:** If `picker` is configured, `swarm spawn` runs it (20s timeout) and reads the last JSON line, e.g.:
   ```json
   {"claude": 16.2, "codex": 4.0, "agy": null}
   ```
   The higher score wins, after the [Pareto dock](#ratings); `"throttled"` excludes the seat; `null` uses `unknown_score` (default `0`). Ties go to the higher
   model `index`.
3. **Pool spread penalty:** Cached quota readings do not move between rapid spawns. Under a per-room Redis lock
   (`swarm:lock:spawn:<room>`), each live non-retired member in the room docks its seat's `pool` by `spread_penalty`
   (default `10`). Seats sharing one subscription set the same `pool` name so they share the penalty. Respawning a dead
   member does not count its own previous seat against itself.

## Recover a blocked seat

When the last structured error reports exhausted credits, an authentication failure, or a disabled plan,
the worker enters **blocked** and posts the reason to its coordinator. An explicit `pool` groups seats using
the same billing account. A missing or null `pool` uses the seat name. Seats with the same resulting pool
name share their billing mark. Use different pool names for different accounts. Authentication marks apply
to one seat, and plan marks apply to one model on that seat. The worker keeps pending posts until work resumes.

To clear a block after restoring the account, run `swarm unblock SEAT`, where `SEAT` is the name in your
config. This clears the seat's authentication and model marks and its billing pool mark. `swarm doctor` shows
the reason for each mark.

When a retry is due and work is queued, one worker at a time can try the pending posts with its configured
model in its existing workspace. A fatal result keeps the posts queued and doubles the delay up to the cap.
Any other result clears older matching marks and advances the cursor as usual. An idle worker waits for work
while the mark ages out. When a mark is overdue by more than its delay, automatic selection considers that
seat after healthy choices.

For a Codex billing block, the worker first asks the seat's app server whether the account allows ordinary
usage. The check uses the seat's launcher and credentials and takes up to eight seconds. If the account
confirms depletion, the worker delays the queued turn. If the account confirms access or cannot give a
definitive answer, the worker tries the queued turn. Codex billing retries start after five minutes and cap
at 15 minutes. Other blocks start after 15 minutes and cap at two hours. Set `SWARM_BLOCK_PROBE_SECS` to
override the initial delay. If the worker cannot save a mark, it waits locally before trying again.

## Effort

`effort` on a model entry, or `spawn --effort`, reaches the seat as follows. Without it, the harness uses its own default.

| Seat | Passed as |
|---|---|
| `claude` | `--effort` |
| `codex` | `-c model_reasoning_effort=` |
| `omp` | `--thinking` |
| `agy` | Not passed. Its model ids carry the effort, as in `gemini-4-neon-xhigh` |
| `cmd` | Not passed |

A benchmark score belongs to one effort level, so give each model entry the `index` of the effort it runs at.

## Model rates

`swarm rates` lists the API list prices of common models and the date they were checked. To add or correct a price, put it in
the config in USD per million tokens:

```yaml
rates:
  gpt-6.2-sol: {input: 2, cached: 0.1, output: 10}
```

If the full model name has no price, swarm drops the provider prefix (`provider/`) and the effort suffix (`-high`) and looks again.

| Seat | Cost on the board |
|---|---|
| Reports its own cost (Claude, OMP) | That cost |
| Reports only tokens (Codex, agy) | Price of its model times its tokens, marked `~` |
| Local, or no known price | None |

Estimates run slightly low, because cache writes count as plain input. Turns recorded before this version aren't priced.

## Ratings

Swarm ships no benchmark numbers, because publishers such as Artificial Analysis restrict redistribution. Keep the ones you may
use in `~/.config/swarm/ratings.json` (`SWARM_RATINGS` overrides the path):

```json
{
  "source": "Name and version of the index",
  "as_of": "2026-01-02",
  "models": {"some-model": {"high": {"index": 50, "task_usd": 1.25}}}
}
```

Each rating belongs to one model at one effort. `task_usd` is optional: what the benchmark paid per task, in USD.

`swarm rates` then shows the rating and the cost per task, marks models that a cheaper one equals or beats, and
marks an `index` in your config that differs from the rating at that entry's effort. Your config's `index` still decides the role
bands.

`swarm spawn` strongly prefers the Pareto line. A candidate is off the line if another one that could take the work now costs less
per task and is rated at least as high, or at most `pareto_margin` points lower (default 5). Being off it costs `pareto_weight` points of headroom (default 30) for each doubling of cost over that
other candidate, so one that costs five times as much needs 70 more points to win. A throttled seat can't set the line, live members still spread
the work through `spread_penalty`, and an unrated candidate takes the largest dock. `pareto_weight: 0` leaves cost as the last tie-breaker only.

To fill the file from [Artificial Analysis](https://artificialanalysis.ai/), create a free API key there and run `swarm ratings fetch`.
It reads the key from `AA_API_KEY`, or from a command in your config:

```yaml
ratings_key_command: [security, find-generic-password, -s, artificial-analysis, -w]   # macOS Keychain
```

A fetch replaces the models it returns and keeps any others you wrote. If it fails, the file stays as it was. The data is for your own
use: don't commit or publish the file.

A model id that ends in its effort, such as `some-model-high`, uses that effort. An entry without an effort has no rating. If the file is
broken, `swarm rates` stops with the reason, and a spawn warns and picks without it.

## Newest models

In a codex model, `*` stands for the version. `gpt-*-sol` runs the newest `gpt-<version>-sol` in the catalog that Codex
keeps at `~/.codex/models_cache.json`. `swarm spawn` reads the catalog each time, so a new release needs no edit, and a
respawn can move to a newer version. If Codex uses another home, set `CODEX_HOME` where you run `swarm spawn`. The `*`
also works in `spawn --harness <codex seat> --model`.

Claude seats accept the CLI's own aliases, such as `opus` and `sonnet`. When a family gets a new version, check its
`index`, because the score in the config doesn't change with it.

Pass `--harness` to bypass the picker. Without `--model`, swarm then runs the lowest-scored model in the role's band that
the seat serves, with that entry's `effort`. If the band holds no model for the seat, the harness uses its own default.
