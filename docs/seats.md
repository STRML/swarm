# Seats, role bands & quota routing

Copy [examples/config.yaml](../examples/config.yaml) to `~/.config/swarm/config.yaml` (or point `SWARM_CONFIG` at it).
Without a config file, built-in default seats (`claude`, `codex`, `omp`, `agy`, `cmd`) apply and `--harness` selects
one directly.

## Harness adapters

| Seat `kind` | First wake | Subsequent wakes | Notes |
|---|---|---|---|
| `claude` | `<launcher> -p --output-format stream-json --verbose --session-id <uuid>` | `--resume <uuid>` | `launcher` can point at multiple accounts (`[env, CLAUDE_CONFIG_DIR=..., claude]`) |
| `codex` | `<launcher> exec --json -s workspace-write` | `exec resume <thread>` | The launcher defaults to `codex`. The worker auto-posts the final answer when the sandbox blocks Redis. With user approval, `swarm init --codex-rule` allows `send`, `poll`, `state`, `tail`, `roster`, and `wait` outside the sandbox without review. [Codex setup](setup.md#codex) |
| `omp` | `omp -p --mode json --session-dir <dir>` | `-c` in the same dir | Parses `turn_end` usage and USD cost. Takes a `launcher`, such as `[omp, --profile, local]` |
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

Cloud seats can enter **blocked** when a structured error reports exhausted credits, an authentication failure,
or a disabled plan. Local seats report these errors as ordinary crashes.

When a cloud seat enters **blocked**, the worker posts the reason to its coordinator. An explicit `pool`
groups cloud seats using the same billing account. A missing or null `pool` uses the seat name. Cloud seats
with the same resulting pool name share their billing mark. Use different pool names for different accounts. Authentication marks apply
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

## Local seats

A seat with `local: true` runs on hardware you own, through an inference server such as mlx-serve, mtplx, oMLX,
llama.cpp, LM Studio or Ollama. Local seats are headroom that costs no quota. Use them for simple tracks.

```yaml
seats:
  omp-local:
    kind: omp
    local: true
    profile: local          # swarm passes --profile local; every provider in it must be local
    pool: gpu-box
    capacity: 16
    probe: "http://gpu-box.local:8080/health"
  claude-local:
    kind: claude
    local: true
    endpoint: "http://gpu-box.local:8080"   # swarm points the claude binary here itself
models:
  - {model: gpu-box/deepseek-v4, index: 48, seats: [omp-local]}
local:
  roles: [simple]
  hours: ["18:00-09:00"]
  days: [sat, sun]
  below: 20
```

Any seat kind except `agy` can be local. A local `claude`, `codex` or `omp` seat says where its server is, and swarm
points the harness there itself:

| Kind | Declare | Swarm does |
|---|---|---|
| `claude` | `endpoint: URL` (http or https) | Removes every `ANTHROPIC_*`, `CLAUDE_CODE_*`, `OPENAI_*` and `CODEX_*` variable the worker inherited. Runs claude with a private, empty `CLAUDE_CONFIG_DIR`, a dummy key, and the endpoint in a `--settings` env block passed last. The same block switches off the Bedrock, Vertex, Foundry and other provider selectors and the harness's own telemetry, update checks and non-essential traffic |
| `codex` | `endpoint: URL` (http or https) | Removes the same variables. Runs codex with a private `CODEX_HOME` holding an empty config and a dummy API-key login, and puts `-c openai_base_url`, `-c model_provider="openai"`, `-c chatgpt_base_url`, `-c analytics.enabled=false`, the three `otel` exporters set to `"none"` and `--disable plugins` before `exec` |
| `omp` | `profile: NAME` | Adds `--profile NAME`, and removes the provider keys, endpoint variables and model overrides omp reads (the list omp 19.0.1 ships, in `src/swarm/omp_providers.py`, plus the AWS, Azure, Google, Gemini and Foundry prefixes). Every model the seat serves must be named `<provider>/<model>` with both parts present, and the provider cannot be one of the cloud providers omp ships, such as `anthropic`, `openai`, `google`, `amazon-bedrock` or `azure`. A provider your profile defines, such as `gpu-box`, or a runtime omp runs here, such as `ollama`, is fine |
| `cmd` | nothing | Nothing. A `cmd` seat is your own command and your own word |

Swarm's own flags (`--model`, `--effort`, the session flags, and for claude the `--settings` block) come after yours, so a
flag in `claude_flags`, `SWARM_CLAUDE_FLAGS` or a launcher cannot override them. That only holds if nothing ends option
parsing first, so a bare `--` in `claude_flags`, `SWARM_CLAUDE_FLAGS`, a seat's `launcher` or an agy seat's `command` is refused
at load and again at run. A `--settings` in `claude_flags` is merged with swarm's block, and swarm's `env` wins. A
`--settings` file is read only when a local claude seat exists, from the working directory, as the worker reads it; a
JSON value is always checked.

The config load refuses an `endpoint` that holds whitespace, a control character, a quote or a backslash inside, that is not
http or https, that names no host or has a port that is not a number, or whose host is a cloud vendor's (anthropic.com,
claude.ai, openai.com, chatgpt.com, amazonaws.com, googleapis.com, azure.com and their subdomains). Whitespace around the
URL is stripped. The host is compared as a URL parser reads it: lower case, without a trailing dot, with percent escapes
decoded, full-width letters and ideographic dots mapped, and without userinfo or port.

An inherited `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` stays, and swarm adds the endpoint's host to `NO_PROXY` and
`no_proxy`, so the seat's own traffic goes straight to your server and nothing else is exempt.

What was measured: `tests/test_isolate_real.py` runs the real claude 2.1.333 and codex 0.172.0 as local seats. The endpoint
serves a valid turn, so each harness finishes its first wake and a resume. Every inherited variable, config file and project
settings file points at a decoy server, every proxy variable points at a logging proxy, no `NO_PROXY` is set, and all keys
are dummies. The endpoint received every request, with the dummy key. The decoy and the proxy received none. The same runs
without the isolation reached the proxy 19 times for claude (including `api.anthropic.com:443`, and requests carrying the
key from the config file) and 9 times for codex (including `chatgpt.com:443` and `github.com:443`). Before
`-c analytics.enabled=false`, codex also contacted `ab.chatgpt.com:443` once per turn. Run the test with
`SWARM_REAL_BINARIES=1`; it also checks `omp_providers.py` against the installed omp.

What swarm does not enforce: what the agent does inside a turn. A shell command it runs, an MCP server named in the
project's `.mcp.json`, a project hook, or a subagent or an auxiliary model role (smol, slow, plan) an omp profile starts on
a cloud model can all reach the network. A local claude seat runs with an empty user config directory, so it does not see
your `permissions.allow` rules, user hooks, user MCP servers or memory files, and it may ask for a permission your own
sessions already have. A `launcher` script of your own is your word too. Keep the project's tools local if you need the whole
turn local.

`endpoint` and `profile` are only for local seats of those kinds. The config load refuses a local seat that lacks them, and the
error names the seat and the fix.

`launcher` is optional on these seats. It must be exactly one word with no spaces: the path of your own wrapper script, or
the harness binary. It cannot be a shell or a program that runs another command, such as `env`, `nohup`, `caffeinate`,
`sh` or `bash`, because swarm cannot check what those run. A wrapper script of your own is your word: swarm cannot see
inside it, so keep it from calling the cloud. A cloud seat's `launcher` is unchanged and may have several words, such as
`[env, CLAUDE_CONFIG_DIR=..., claude]`.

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

A spawn that cannot take a room or pool lock within 50 seconds exits `1` and joins nobody. A named local seat that is full or down also exits `5` in any mode. In an `only` room, `swarm spawn` exits `5` before it joins anyone or posts a brief when no local seat qualifies. A
missing or unlisted `--model` is refused too, because a harness default could be a cloud model. The message names the
pool and its counts, or the allowed models. A spawn with `--role coordinator` follows the same rules, since every spawn
starts a worker. Your own open coordinator session is not a spawn and is not affected.

`swarm worker` checks the mode at startup and while waiting to retry a blocked cloud seat. When the worker
finds its seat is disallowed, it posts the reason and retires with exit `5`. The `local only` command lists
cloud workers that are still running and prints the `swarm stop` command for each.

With `local.below` and neither hours nor days, every time counts as outside the window, so local seats join only
when the cloud runs low. A cloud seat with no quota reading scores `unknown_score`. With the default of `0` it counts as not above `local.below`,
so without a `picker`, `below` admits local seats at any hour.

`local.hours` are local wall clock times. A range may cross midnight, so `18:00-09:00` covers the night. The start is
inclusive and the end is not. `local.days` count all day, in addition to the hours. A malformed value stops the config
load with the key named. A mode in Redis that this version does not know counts as `only`.

Archiving a room keeps its mode, `swarm unarchive` restores it and `swarm clear` drops it.

A worker keeps the session it resumes in `<state dir>/<room>/<agent>.<seat>.session`, and an omp worker keeps its sessions in
`<agent>.<seat>.omp/`. For a local seat the name also carries a short hash of the model. A conversation made on another seat,
or for a local seat on another model, is in a different file, so it is never looked at, and a member respawned on a local seat
cannot resume an old cloud conversation. `omp` is also given `--model` when it resumes.

### What swarm does not control

Swarm enforces the seat and the model it starts. It cannot see what a harness does inside a turn. An `omp` seat may
start its own subagents on a cloud model from its profile's role map. Give a local seat a dedicated profile whose
providers are all local, such as `omp --profile local`, and check that profile's role map. The same holds for any harness
with its own model routing.
