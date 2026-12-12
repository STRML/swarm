# CLI & environment reference

Put `--url URL` before the subcommand. Write option names in full. `--room` and `--json` work on either side.
Pass `--room .` or set `SWARM_ROOM=.` to use the Git repository's main working tree basename.
Outside Git, Swarm uses the current directory name.

## Messaging & inspection

| Command | Purpose |
|---|---|
| `swarm send --from ID [--to RECIPIENTS] [--cc LIST] [--topic T] [--reply-to ID] [--kind K] [--sha SHA --status PASS\|CHANGES_NEEDED] [BODY\|-\|--body-file PATH]` | Publish a post from an argument, stdin, or a regular UTF-8 file of at most 1 MiB under the working directory. Symlinks and files with more than one hard link are refused. `--cc` names members who only need to know: they get the post without a wake. `--sha` and `--status` go together, only with `--kind verdict` (exit `2` otherwise); a verdict without them is still accepted but is never superseded. See [Wakes, cc and held posts](#wakes-cc-and-held-posts). |
| `swarm poll --as ID [--topic T]` | Read unread messages for you and advance your cursor |
| `swarm wait --as ID [--timeout S] [--topic T] [--reply-to ID] [--kind K,K] [--wake-kinds K,K]` | Block until a message addressed to you arrives. `--wake-kinds` wakes only on those kinds and holds the rest for the next wake (default `msg,question,verdict,done`). `--kind` takes only those kinds: a post the filters skip is read past and not delivered later, so see it with `tail` or `thread`. Held posts print with the waking post, oldest first |
| `swarm inbox --as ID` | Peek unread directed messages and questions without advancing your cursor |
| `swarm tail [-n 20] [--archive ID]` | Print the latest `N` posts of a live or archived room (read-only, cursor untouched) |
| `swarm history [-n 1000] [--archive ID]` | Print the first `N` posts of a live or archived room, oldest first |
| `swarm watch [-n 10] [--topic T]` | Live-follow a room (read-only observer, no presence or cursor changes) |
| `swarm thread <msg-id>` | Print the full `reply_to` tree containing `<msg-id>`. It follows parents to the root one lookup at a time, then reads forward from the root only (at most 20,000 posts past it, with a note on stderr when it stops there) |
| `swarm search TERM [--agent ID] [--regex] [-n 20] [--archive ID]` | Print the newest `N` posts whose body or topic contains `TERM` (case-insensitive), oldest first. `--agent` keeps posts that agent sent or that name it or one of its groups (in an archive, groups are not known, so only the agent itself); posts to `all` need no `--agent`. It reads back through the whole room when matches are rare |
| `swarm notes --as ID [NOTES\|-\|--body-file PATH\|--clear]` | Print your notes, or replace them (16 KB at most). A worker whose session restarts gets its notes back in its first prompt; archive and unarchive carry them, `clear` deletes them |
| `swarm prune [--keep 5000] [--force]` | Trim old stream entries (refuses if any cursor lags behind, unless `--force`) |

`poll` and `wait` exit codes:

| Code | Meaning |
|---|---|
| `0` | One or more messages delivered |
| `10` | No new messages (empty `poll` or `wait` timeout) |
| `11` | Delivered batch includes `__SHUTDOWN__` |

For spawned workers, `inbox` also honors the replay cap of 20 earlier group and `all` posts.
When `SWARM_AGENT` is present, `send`, `poll`, `state`, `tail`, `roster`, `wait`, `search`, and `notes` require
`--room` or `SWARM_ROOM`. An explicit room takes precedence. The identity in `--as` or `--from` must
match `SWARM_AGENT` for these commands. Use `swarm stop` to stop a member and `swarm done` to finish a swarm.
A non-coordinator's `swarm send --kind done` records a completion report.

### Wakes, cc and held posts

A post wakes a member only when it names the member in `--to` (directly, by `@group` or `all`) and its kind wakes.

| Kind | Wakes recipients |
|---|---|
| `msg`, `question`, `verdict`, `done` | Yes |
| `fyi`, `ack` | Never |
| Any other kind (`review`, `answer`, `system`, `auto`, custom) | Counts as `msg` |
| `stop` / shutdown, and a coordinator `done` | Always |

`--cc` members get the post without a wake. A member named in both `--to` and `--cc` is woken. The post is stored with `to` set to `to` plus `cc`, so a client older than this change still delivers it to everyone and wakes them. A new field `cc` records the split.

A post that does not wake (cc, `fyi`, `ack`, or a kind left out of `--wake-kinds`) is held:

- The member's cursor stays before it, so it stays unread. `inbox`, `poll` and the board's unread counts show it, and `prune` counts it as a lagging reader.
- The member gets it with its next real wake. A spawned worker's wake prompt lists the waking posts first, then a section "Also for you, no reply needed (cc, fyi and ack posts held since your last wake)". `swarm wait` prints held posts and the waking post together, oldest first (capped at 100 posts / 200 KiB total, keeping every waking post and the newest held posts, with a stderr note when older held posts are omitted).

`swarm stats` models wakes with these rules: mail within 3 s of a wake joins it, and mail during a turn starts one more wake after the turn. A turn ends at the seat's next post, or after 2 minutes when the seat does not post within 30. Held posts never start a wake.

When one wake (or one `swarm wait`) holds several verdicts from the same sender on the same SHA, only the newest shows.

```bash
swarm --room R send --from verifier --to auth-db --cc coordinator --kind verdict \
  --sha 3f2a9c1 --status CHANGES_NEEDED "session.py:42 still races"
swarm --room R send --from auth-db --to verifier --kind fyi "pushed 3f2a9c2"
swarm --room R wait --as coordinator --wake-kinds question,verdict,done
```

`swarm send` prints a warning on stderr, and still sends, when:

- `--to` lists more than 2 recipients.
- The body looks like a bare acknowledgment and the kind is not `fyi` or `ack`. That means under 200 characters, opening with Recorded, Acknowledged, Ack, Noted, Thanks, Got it, OK, Confirmed, Verified, or "scoped static PASS", and naming no SHA, path or job id.

To estimate what a room would save, replay its history through the wake rules:

```bash
swarm --room R history --json -n 100000 > history.ndjson
swarm --room R roster --json > roster.json
python scripts/replay_wakeups.py history.ndjson roster.json [--json] [--min-cut 0.5]
```

The script compares wakes as sent with wakes after a rewrite: bare acks become `fyi`, `question`, `verdict`, `done` and `system` posts keep waking every named recipient, and any other post with several recipients keeps the first in `--to` and cc's the rest. It exits `1` when the cut is under `--min-cut`, or when a verdict or question would stop waking a named recipient.

### Rolling a room

```bash
swarm room roll OLD NEW
```

Exits `1` when `OLD` has no stream or `NEW` already exists, and `2` when both names are the same. It:

- Copies the title, every member's roster hash (role, state, doing, model, harness and the rest), groups, notes and presence.
- Re-posts each member's newest brief to that member (topic `brief`).
- Posts a pinned summary (from `swarm`, to `all`, kind `fyi`, topic `pinned`) with each member's role, state, doing and notes, and the archive id. It wakes no one and arrives with each member's next wake.
- Writes the new room and every member's cursor before it records the move, so a post that follows the move mid-roll is still delivered. If archiving fails, it removes the new room and the move and leaves the old room as it was. It refuses a new name that was itself rolled away.
- Sets every member's cursor after the carried briefs, posts the pinned summary, carries forward the latest superseded `kind="verdict"` post per `(from, sha)` (with `cc` set to `to` so post-roll `--replay` joiners do not wake), and carries forward any unread posts for active members (up to 100 per member) plus any posts sent to `OLD` during the roll window, narrowing recipients so members who already read a post are not woken again.
- Archives `OLD` (same as `swarm archive --force`, kept for the archive retention period) and records `OLD -> NEW`.

Every command that takes `--room`, except `archive`, `clear` and `prune`, follows the move and prints `room OLD moved to NEW; using NEW` on stderr. Running spawned workers switch to `NEW` between waits (and after an in-flight turn), migrate their PID lock, session, `.lens`, usage and stop files to `NEW`'s state directory, and keep their id, session and cursor, so they need no rejoin.

## Membership & rooms

| Command | Purpose |
|---|---|
| `swarm join --as ID [--replay] [--group G]... [--role R] [--track TITLE] [--harness H] [--model M] [--workspace DIR]` | Register presence and set read cursor (`now`, or start with `--replay`) |
| `swarm state --as ID [working\|waiting\|blocked\|retired] [--doing TEXT] [--model M]` | Update roster state, doing line, or model |
| `swarm verify <agent> [--undo]` | Mark a member's work as verified, so its track counts it as done on the hive |
| `swarm usage --as ID [--tokens-in N] [--tokens-cached N] [--tokens-out N] [--cost USD]` | Add turn token and cost totals |
| `swarm title [TEXT]` | Print or set the room title |
| `swarm roster [--archive ID]` | List all members (including absent/retired), state, role, model with the seat that runs it, and groups |
| `swarm agents` | List currently present agent ids (90s presence TTL) |
| `swarm rooms [--archived]` | List live rooms (sweeping idle ones) or archived rooms. A live room with more than 1,500 posts in the last 24 hours gets a warning on stderr that suggests `swarm room roll` and `--cc` / `--kind fyi` |
| `swarm room roll OLD NEW` | Move a busy room to a fresh one. See [Rolling a room](#rolling-a-room) |
| `swarm archive (--room R [--force] \| --idle-hours N)` | Atomically archive a room or sweep idle rooms with nobody present and no worker process on this machine |
| `swarm unarchive <room>:<epoch-ms>` | Restore an archived room (refuses if the live name is taken) |
| `swarm clear --room R [--force]` | Delete every key of a room (requires explicit `--room`) |

## Swarm runtime & health

| Command | Purpose |
|---|---|
| `swarm spawn --room R --as ID [--role R] [--lens NAME_OR_PATH] [--no-snapshot] [--track TITLE] [--harness SEAT] [--model M] [--effort E] [--group G]... [--workspace DIR] [--base REF] [--brief FILE\|-] [--from coordinator]` | Pick seat, join with a replay capped at the newest 20 group and `all` posts, post brief, launch detached worker. When `--lens` is set and `--role` is omitted, `--role` defaults to the lens's `min_role` (otherwise `"worker"`); writing roles exit `2` with `--lens`, and `verifier-lite` promotes to `verifier` when `min_role == "verifier"`. Manual respawn without `--role`/`--lens` inherits the member's existing `role`, `lens`, `lens_needs_tools`, and `no_snapshot` from Redis (and passing `--role` without `--lens` rejects writing roles with exit `2`). `--no-snapshot` skips `workspace_snapshot()` on read-only `agy` seats. Exits `3` when the member already runs, `4` inside a macOS sandbox and `5` when the room's local mode forbids every candidate seat or a named local seat is full or down |
| `swarm lenses [--json]` | List built-in and user-curated (`~/.config/swarm/lenses/` or `$SWARM_LENSES_DIR`) verifier lenses with `needs_tools`, `min_role`, typical phase, and focus (no Redis needed) |
| `swarm panel-check [--base REF] [--workspace DIR] [--diff-file PATH] [--plan PATH] [--min-lenses N] [--json]` | Deterministic panel preflight (no Redis needed; also aliased as `swarm panel check`). Diff mode computes unified merge-base diff + untracked files, runs fail-closed `security_grep` (including committed `120000`/`160000` symlinks/gitlinks), extracts closed-vocab `slop_signals` (`+` lines) and `chaos_signals` (`+`/`-` lines), selects signal+size gated lenses (`grounder`, `executor`, `deslop`, `chaos`, `state`, `cartographer`, `pentester`, `simplifier` with default `--min-lenses 2` on code diffs), and flags `untrusted_in_diff` repo context paths. `--plan` mode emits `target: plan-<sha256[:12]>`, runs `security_grep`, and selects `grounder` + `architect` + `skeptic` (+ `pentester`) |
| `swarm panel (check\|spawn\|reverify\|clean) ...` | One-command verifier gauntlet orchestration. `check` aliases `panel-check` (room-less). `spawn --room R --workspace WT [--base REF] [--track T] [--lenses L,L \| --include-suggested] [--min-lenses 2] [--stage all\|chaos-first] [--invariants FILE] [--mutate-file FILE] [--dry-run]` creates an immutable per-SHA detached worktree, persists roll-safe `panel_state:<track>` expected-lens quorum, and idempotently spawns cross-vendor verifiers with injection-safe briefs. `reverify --room R --sha SHA [--track T] [--workspace WT] [--note TEXT]` pre-checks all live verifiers are idle with no unread wakes, creates a new per-SHA detached worktree, restarts seats onto it, and posts exact delta wakes. `clean --room R [--track T] [--force]` removes validated detached worktrees while keeping `panel_state:<track>` quorum declarations intact |
| `swarm mutate [--workspace DIR] [--base REF] [--path RELPATH]... [--max 12] [--timeout 60] [--quiet] [--json] -- TEST_CMD [ARGS...]` | Zero-LLM diff-scoped mutator (no Redis needed). Extracts token-safe guard/boundary/boolean mutations on `+` hunk lines (`.py` via `tokenize`+`ast.parse`; JS/TS/PHP/Go/Rust via masked longest-token matching), runs baseline + per-target-file canary + mutants in pristine `O_NOFOLLOW` `$TMPDIR` scratch copies with allowlist env + `killpg` timeout handling. Exits `0` (`all_killed`/`no_candidates`), `1` (`survived`/timeout), or `2` (error, baseline failure, or surviving canary/`unverified`) |
| `swarm verdicts [--room R] [--sha TARGET] [--track T] [--archive AID] [--json]` | Show verifier quorum table (`TARGET \| VERIFIER \| LENS \| MODEL (HARNESS) \| STATUS \| MSG_ID`). Matches hex SHAs (`7–40` chars) by bidirectional prefix (`plan-*` exact) and keeps each verifier's newest verdict. Requires all non-retired verifiers on the roster to `PASS` (`GONE` crashed verifiers keep quorum pending; `--archive AID` includes retired verifiers). Exits `0` (all `PASS`), `1` (any `CHANGES_NEEDED`), or `10` (pending/`GONE`/empty) |
| `swarm queens (join\|status\|who\|rooms\|send\|tail\|watch\|leave) ...` | Coordinator-to-coordinator HTTP/SSE mesh client (no Redis needed). Register presence by repo/branch/env, list peers and rooms, send structured messages, or stream live SSE events. Human-readable output frames peer data as untrusted guidance (`NOTICE` + `<peer-queen ...>`); `--json` omits framing and emits raw untrusted peer fields. Spawned seats do not inherit `QUEENS_*` env vars and write actions (`join`, `status`, `send`, `leave`) are refused when `SWARM_AGENT` is set. See [Queens guide](queens.md) |
| `swarm headroom [--json \| --scores \| --pick ROLE [--room R] [--track T] [--lens L]]` | Show each seat's spare-quota score, meter, age, source (`session`/`live`), windows (including Fable's weekly limit) and notes. `--scores` prints a picker-style object (with `seat:limit` keys), `--pick` the seat a spawn would choose (with `--room`/`--track`/`--lens`, honoring room load, local mode, `needs_tools`, and vendor diversity including `panel_vendor_penalty`) |
| `swarm headroom refresh [--if-older MINUTES] [--json]` | Refresh every cloud seat's live usage cache (for a timer or worker hook; skips fresher readings with `--if-older`). Exits `0` with one line per seat |
| `swarm headroom tee [--account NAME] -- CMD...` | Status line wrapper: save the JSON that carries `rate_limits`, then run `CMD` with the same stdin and pass its output and exit code through |
| `swarm headroom detect [--json]` | Read-only inventory: harnesses on `PATH`, Claude config directory names, Codex catalog, and local servers answering `/v1/models` on 127.0.0.1 |
| `swarm local [--room R] [prefer\|only\|off]` | Print the room's local mode, local seats with free slots and probe status. With a mode, set it (`--room` required). `only` lists running cloud workers and leaves them running |
| `swarm worker <id> <seat> [--model M] [--effort E] [--workspace DIR]` | Run one headless member loop (normally launched by `swarm spawn`) |
| `swarm done [--room R] [--from coordinator] [SUMMARY\|-]` | Post `--kind done` to `all` (retires every worker and marks board `✓ finished`) |
| `swarm stop [--room R] [--from coordinator] <agent> [REASON]` | Retire a single worker cleanly (`__SHUTDOWN__` to `<agent>` + stop sentinel) |
| `swarm restart [--room R] <agent> [--force] [--timeout 15] [--confirm-timeout 60] [--json]` | Stop a waiting worker via SIGTERM (waiting up to `--timeout` s) and respawn it in place with its recorded flags (`harness`, `role`, `model`, `effort`, `workspace`, groups, lens). Refuses non-`waiting` or stale seats unless `--force` is given; exits `4` inside a macOS sandbox |
| `swarm stats --room R [--hours 24] [--json]` | Per seat over the window: posts, KB sent, share of its posts that are acks, deliveries, wakes, and held posts. Wakes are modeled (see [Wakes, cc and held posts](#wakes-cc-and-held-posts)) |
| `swarm logs [--room R] [agent] [-n 50] [-f]` | List available worker logs (when `agent` is omitted) or tail `<state_dir>/<room>/<agent>.log` (`log` alias) |
| `swarm` / `swarm board [--room R \| --archived \| --archive ID] [--bell]` | Open the tabbed room picker (or live/archived board directly); `--bell` enables alerts; non-TTY or `--json` lists rooms |
| `swarm view (hive\|cards) [--room R \| --archive ID] [--bell]` | Open the board with that roster view for this run. `hive` fills the screen |
| `swarm init [--force] [--link-skills] [--codex-rule]` | Scaffold `~/.config/swarm/config.yaml` from detected harnesses on `PATH`, optionally link the bundled skills (`swarm`, `swarm-rooms`, `swarm-headroom`, `swarm-queens`), or install the optional [Codex rule](setup.md#codex) |
| `swarm selfupdate [--repo DIR] [--check] [--json]` | Fast-forward pull the installed git checkout (or remote git install) and rebuild/reinstall `agent-swarm` (alias: `self-update`; no Redis needed) |
| `swarm ratings fetch` | Fill your private [ratings file](seats.md#ratings) from the Artificial Analysis API with your own key |
| `swarm rates [--role ROLE]` | List API list prices per 1M tokens, lowest price per token first. Without `--role`, it lists your configured models and every other known one. `?` means no known price. With a [ratings file](seats.md#ratings) it also compares models |
| `swarm doctor` | Check Redis, config, seat binaries on `PATH`, the probe of each local seat, and the optional rule for Codex seats |

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `SWARM_REDIS_URL` | `redis://127.0.0.1:6379/0` | Redis connection URL |
| `SWARM_ROOM` | `main` | Default room when `--room` is omitted |
| `SWARM_AGENT` | *(unset)* | Worker identity checked by `send`, `poll`, `state`, and `wait`. |
| `SWARM_KEY_PREFIX` | `swarm` | Redis key prefix (set `bus` to read legacy `messagebus` rooms) |
| `SWARM_CONFIG` | `~/.config/swarm/config.yaml` | Seat/model/role config path (falls back to `~/.config/messagebus/swarm.yaml`) |
| `SWARM_BOARD_SETTINGS` | `~/.config/swarm/board.json` | Board preferences set in the settings pane |
| `AA_API_KEY` | *(unset)* | Key for `swarm ratings fetch`. `ratings_key_command` in the config is used when it is unset |
| `SWARM_RATINGS` | `~/.config/swarm/ratings.json` | Your private benchmark ratings |
| `SWARM_STATE_DIR` | `~/.local/state/swarm` | Worker PID locks, session ids, logs, and stop sentinels |
| `SWARM_ARCHIVE_IDLE_HOURS` | `6` | Idle cutoff for auto-archive sweep (`0` disables) |
| `SWARM_ARCHIVE_RETAIN_DAYS` | `7` | Archive retention TTL before Redis expires it |
| `SWARM_COORDINATOR` | `coordinator` | Recipient for worker crash notifications |
| `SWARM_WAIT_SECS` | `60` | Worker sleep loop timeout before re-checking stop files |
| `SWARM_HEARTBEAT_SECS` | `30` | Presence refresh interval while a seat is running |
| `SWARM_SEAT_TIMEOUT` | `7200` | Idle limit in seconds. A seat that writes nothing to stdout or stderr for this long is killed (exit 124). Any output resets the clock. The session id and usage it printed are kept, so the next message resumes it. Seats that print only at the end (`agy`, `cmd`) get this as a limit on the whole turn. `0` disables the limit |
| `SWARM_CLAUDE_FLAGS` | *(from config)* | Override extra CLI flags passed to `claude` seats |
| `SWARM_SEAT_CMD` | *(unset)* | Command string for `cmd` seats without `command:` in config |
| `SWARM_SEAT_REPLY` | *(unset)* | Set to `stdout` to always post a seat's stdout to the board |
| `SWARM_BASE` | *(auto merge-base)* | Base git ref used when snapshotting a workspace for read-only seats |
| `QUEENS_URL` | *(from config)* | Base URL (`https://`, or `http://` on loopback only) of the hosted Queens hub (`swarm queens`; overridden by `--hub`) |
| `QUEENS_TOKEN` | *(from config)* | Bearer token for `swarm queens` (falls back to `queens.token_command` in config) |
| `QUEENS_CERT` | *(from config)* | Client TLS certificate PEM path for mTLS on `swarm queens` (overridden by `--cert`) |
| `QUEENS_KEY` | *(from config)* | Client TLS private key PEM path for mTLS on `swarm queens` (overridden by `--key`) |
| `QUEENS_CA` | *(from config)* | Custom CA bundle PEM path for `swarm queens` (overridden by `--ca`) |
| `QUEENS_ID` | `<user>:<cwd>` | Default coordinator queen id for `swarm queens` (`<owner>:<name>`) |
| `QUEENS_STATE` | `<state_dir>/queens.json` | Local state file storing joined coordinator metadata (mode `0600`) |
