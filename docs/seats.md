# Seats, role bands & quota routing

Copy [examples/config.yaml](../examples/config.yaml) to `~/.config/swarm/config.yaml` (or point `SWARM_CONFIG` at it).
Without a config file, built-in default seats (`claude`, `codex`, `omp`, `agy`, `cmd`) apply and `--harness` selects
one directly.

## Harness adapters

| Seat `kind` | First wake | Subsequent wakes | Notes |
|---|---|---|---|
| `claude` | `<launcher> -p --output-format stream-json --verbose --session-id <uuid>` | `--resume <uuid>` | `launcher` can point at multiple accounts (`[env, CLAUDE_CONFIG_DIR=..., claude]`) |
| `codex` | `codex exec --json -s workspace-write` | `codex exec resume <thread>` | Sandbox cannot reach Redis; worker auto-posts final answer. Takes a `launcher` |
| `omp` | `omp -p --mode json --session-dir <dir>` | `-c` in the same dir | Parses `turn_end` usage and USD cost. Takes a `launcher`, such as `[omp, --profile, local]` |
| `agy` | Prompt + workspace diff and untracked files (60 KB cap) | Fresh snapshot each wake | Read-only (`writes: false` by default); worker posts stdout |
| `cmd` | Any executable (`command:` or `SWARM_SEAT_CMD`), prompt on stdin | Same | Optional JSON usage lines on stdout |

Claude reports cost, and Codex and agy report tokens, as a running total for the session. `swarm worker` saves the last total
in `<state_dir>/<room>/<agent>.usage` and records only the difference. When a `cmd` seat prints several `total_cost_usd` lines in one turn, the last one counts.

If a resumed session fails with a missing-session error, `swarm worker` drops the stale session file and retries fresh
with a note telling the seat to read `swarm --room <R> tail -n 20`.

## Automatic seat selection

When `swarm spawn` runs without `--harness`:

1. **Role band filter:** `roles.<role>: {min, max, writes}` selects models whose numeric `index` lies inside `[min, max]`.
   Roles with `writes: true` (the default) skip read-only seats (`writes: false`).
2. **Quota headroom:** If `picker` is configured, `swarm spawn` runs it (20s timeout) and reads the last JSON line, e.g.:
   ```json
   {"claude": 16.2, "codex": 4.0, "agy": null}
   ```
   Higher score wins; `"throttled"` excludes the seat; `null` uses `unknown_score` (default `0`). Ties go to the higher
   model `index`.
3. **Pool spread penalty:** Cached quota readings do not move between rapid spawns. Under a per-room Redis lock
   (`swarm:lock:spawn:<room>`), each live non-retired member in the room docks its seat's `pool` by `spread_penalty`
   (default `10`). Seats sharing one subscription set the same `pool` name so they share the penalty. Respawning a dead
   member does not count its own previous seat against itself.

## Newest models

In a codex model, `*` stands for the version. `gpt-*-sol` runs the newest `gpt-<version>-sol` in the catalog that Codex
keeps at `~/.codex/models_cache.json`. `swarm spawn` reads the catalog each time, so a new release needs no edit, and a
respawn can move to a newer version. If Codex uses another home, set `CODEX_HOME` where you run `swarm spawn`. The `*`
also works in `spawn --harness <codex seat> --model`.

Claude seats accept the CLI's own aliases, such as `opus` and `sonnet`. When a family gets a new version, check its
`index`, because the score in the config doesn't change with it.

Pass `--harness` to bypass the picker. Without `--model`, swarm then runs the lowest-scored model in the role's band that
the seat serves, with that entry's `effort`. If the band holds no model for the seat, the harness uses its own default.

## Local seats

A seat with `local: true` runs on hardware you own, through an inference server such as mlx-serve, mtplx, oMLX,
llama.cpp, LM Studio or Ollama. Local seats are headroom that costs no quota. Use them for simple tracks.

```yaml
seats:
  omp-local:
    kind: omp
    launcher: [omp, --profile, local]
    local: true
    pool: gpu-box
    capacity: 16
    probe: "http://gpu-box.local:8080/health"
models:
  - {model: gpu-box/deepseek-v4, index: 48, seats: [omp-local]}
local:
  roles: [simple]
  hours: ["18:00-09:00"]
  days: [sat, sun]
  below: 20
```

Any seat kind except `agy` can be local. `omp`, `codex` and `claude` seats take a `launcher`, the command prefix that
reaches the local endpoint. A claude seat uses `[env, ANTHROPIC_BASE_URL=http://gpu-box.local:8080, claude]`.

A launcher that still reaches the cloud binary would defeat local-only, so the config load refuses a local `claude`,
`codex` or `omp` seat whose launcher does. Swarm reads the launcher's words, splits a word that holds spaces
(`env -S "..."`, `sh -c "..."`) and looks for the binary's name anywhere in it, behind `env`, `nohup`, `nice`, `sh -c`
and similar, so `[env, claude]`, `[/usr/bin/env, claude]` and `[nohup, codex]` count as bare.

| Kind | The launcher must |
|---|---|
| `claude` | Set `ANTHROPIC_BASE_URL`, as in `[env, ANTHROPIC_BASE_URL=http://gpu-box.local:8080, claude]` |
| `codex` | Set `OPENAI_BASE_URL`, or add an argument after the binary, such as `[codex, -c, model_provider=local]` |
| `omp` | Add an argument after the binary, such as `[omp, --profile, local]`. A bare `omp` passes only when every model it serves is named `<provider>/<model>`, as in `gpu-box/deepseek-v4`, so omp resolves a provider |

An empty `ANTHROPIC_BASE_URL=` or a later `env -u ANTHROPIC_BASE_URL` leaves the endpoint unset, so it does not count. A wrapper script with another name is your word: swarm cannot see inside it. The error names the seat.

| Seat key | Meaning |
|---|---|
| `pool` | Seats that share one machine name the same pool. Defaults to the seat name |
| `capacity` | Live workers the pool allows across all rooms. Default `1`. Seats in one pool must agree |
| `probe` | An http or https URL. A 2xx answer within 2 seconds means up. Without one the seat counts as up |

A local seat scores `100 * free / capacity`. A seat that is full or whose probe fails is excluded. Swarm computes this
itself, so a `picker` does not need to know local seats, and `spread_penalty` does not apply to them. Presence counts:
a worker holds its slot from `swarm spawn` until it retires or its presence expires.

A local model may sit below the role band. For local seats the band minimum is waived and the maximum still applies.
`writes: false` is still honored.

### Room modes

Each room has a mode, stored with its meta. `swarm --room R local [prefer|only|off]` sets it. Without an argument the
command prints the mode, each local seat with its used and free slots, and the probe result. Add `--json` for scripts.

| Mode | Spawn without `--harness` | Explicit `--harness` |
|---|---|---|
| unset | Local seats compete only for `local.roles`, inside `local.hours` or `local.days`, or outside them when no cloud seat scores above `local.below` | Used as given, but a local seat must be up and free |
| `prefer` | Any role takes the best local seat that is up and free. With none, swarm picks a cloud seat as usual and says so on stderr | Used as given, but a local seat must be up and free |
| `only` | Only local seats. The picker never runs | Must be a local seat that is up and free, with a `--model` the config lists for it |

A named local seat that is full or down also exits `5` in any mode. In an `only` room, `swarm spawn` exits `5` before it joins anyone or posts a brief when no local seat qualifies. A
missing or unlisted `--model` is refused too, because a harness default could be a cloud model. The message names the
pool and its counts, or the allowed models. A spawn with `--role coordinator` follows the same rules, since every spawn
starts a worker. Your own open coordinator session is not a spawn and is not affected.

`swarm worker` checks the mode again when it starts, so a worker spawned before the room went `only` retires with exit
`5` and a system post. Setting `only` does not stop cloud workers that already run. The command lists them and prints the
`swarm stop` line for each. Stop them yourself.

With `local.below` and neither hours nor days, every time counts as outside the window, so local seats join only
when the cloud runs low. A cloud seat with no quota reading scores `unknown_score`. With the default of `0` it counts as not above `local.below`,
so without a `picker`, `below` admits local seats at any hour.

`local.hours` are local wall clock times. A range may cross midnight, so `18:00-09:00` covers the night. The start is
inclusive and the end is not. `local.days` count all day, in addition to the hours. A malformed value stops the config
load with the key named. A mode in Redis that this version does not know counts as `only`.

Archiving a room keeps its mode, `swarm unarchive` restores it and `swarm clear` drops it.

A worker keeps the session it resumes in `<state dir>/<room>/<agent>.session`, with the harness and model that began it
beside it. When a worker starts it drops a session made on another seat, and for a local seat a session made with
another model or with no record, so a member respawned on a local seat never resumes an old cloud conversation. A cloud
seat keeps a session with no record. `omp` is also given `--model` when it resumes.

### What swarm does not control

Swarm enforces the seat and the model it starts. It cannot see what a harness does inside a turn. An `omp` seat may
start its own subagents on a cloud model from its profile's role map. Give a local seat a dedicated profile whose
providers are all local, such as `omp --profile local`, and check that profile's role map. The same holds for any harness
with its own model routing.
