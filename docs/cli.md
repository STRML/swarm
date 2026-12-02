# CLI & environment reference

Put `--url URL` before the subcommand. Write option names in full. `--room` and `--json` work on either side.
Pass `--room .` or set `SWARM_ROOM=.` to use the Git repository's main working tree basename.
Outside Git, Swarm uses the current directory name.

## Messaging & inspection

| Command | Purpose |
|---|---|
| `swarm send --from ID [--to RECIPIENTS] [--topic T] [--reply-to ID] [--kind K] [BODY\|-\|--body-file PATH]` | Publish a post from an argument, stdin, or a regular UTF-8 file of at most 1 MiB under the working directory. Symlinks and files with more than one hard link are refused. |
| `swarm poll --as ID [--topic T]` | Read unread messages for you and advance your cursor |
| `swarm wait --as ID [--timeout S] [--topic T] [--reply-to ID] [--kind K,K]` | Block until a message addressed to you arrives. A post the filters skip is read past and not delivered later: see it with `tail` or `thread` |
| `swarm inbox --as ID` | Peek unread directed messages and questions without advancing your cursor |
| `swarm tail [-n 20] [--archive ID]` | Print the latest `N` posts of a live or archived room (read-only, cursor untouched) |
| `swarm history [-n 1000] [--archive ID]` | Print the first `N` posts of a live or archived room, oldest first |
| `swarm watch [-n 10] [--topic T]` | Live-follow a room (read-only observer, no presence or cursor changes) |
| `swarm thread <msg-id>` | Print the full `reply_to` tree containing `<msg-id>` |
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

## Membership & rooms

| Command | Purpose |
|---|---|
| `swarm join --as ID [--replay] [--group G]... [--role R] [--track TITLE] [--harness H] [--model M] [--workspace DIR]` | Register presence and set read cursor (`now`, or start with `--replay`) |
| `swarm state --as ID (working\|waiting\|retired) [--doing TEXT]` | Update roster status line |
| `swarm verify <agent> [--undo]` | Mark a member's work as verified, so its track counts it as done on the hive |
| `swarm usage --as ID [--tokens-in N] [--tokens-cached N] [--tokens-out N] [--cost USD]` | Add turn token and cost totals |
| `swarm title [TEXT]` | Print or set the room title |
| `swarm roster [--archive ID]` | List all members (including absent/retired), state, role, model with the seat that runs it, and groups |
| `swarm agents` | List currently present agent ids (90s presence TTL) |
| `swarm rooms [--archived]` | List live rooms (sweeping idle ones) or archived rooms |
| `swarm archive (--room R [--force] \| --idle-hours N)` | Atomically archive a room or sweep idle rooms with nobody present and no worker process on this machine |
| `swarm unarchive <room>:<epoch-ms>` | Restore an archived room (refuses if the live name is taken) |
| `swarm clear --room R [--force]` | Delete every key of a room (requires explicit `--room`) |

## Swarm runtime & health

| Command | Purpose |
|---|---|
| `swarm spawn --room R --as ID [--role worker] [--track TITLE] [--harness SEAT] [--model M] [--effort E] [--group G]... [--workspace DIR] [--base REF] [--brief FILE\|-] [--from coordinator]` | Pick seat, join with a replay capped at the newest 20 group and `all` posts, post brief, launch detached worker. Exits `3` when the member already runs, `4` inside a macOS sandbox and `5` when the room's local mode forbids every candidate seat or a named local seat is full or down |
| `swarm headroom [--json \| --scores \| --pick ROLE [--room R] [--track T]]` | Show each seat's spare-quota score, meter, age, source (`session`/`live`), windows (including Fable's weekly limit) and notes. `--scores` prints a picker-style object (with `seat:limit` keys), `--pick` the seat a spawn would choose (with `--room`/`--track`, honoring room load, local mode and vendor diversity) |
| `swarm headroom refresh [--if-older MINUTES] [--json]` | Refresh every cloud seat's live usage cache (for a timer or worker hook; skips fresher readings with `--if-older`). Exits `0` with one line per seat |
| `swarm headroom tee [--account NAME] -- CMD...` | Status line wrapper: save the JSON that carries `rate_limits`, then run `CMD` with the same stdin and pass its output and exit code through |
| `swarm headroom detect [--json]` | Read-only inventory: harnesses on `PATH`, Claude config directory names, Codex catalog, and local servers answering `/v1/models` on 127.0.0.1 |
| `swarm local [--room R] [prefer\|only\|off]` | Print the room's local mode, local seats with free slots and probe status. With a mode, set it (`--room` required). `only` lists running cloud workers and leaves them running |
| `swarm worker <id> <seat> [--model M] [--effort E] [--workspace DIR]` | Run one headless member loop (normally launched by `swarm spawn`) |
| `swarm done [--room R] [--from coordinator] [SUMMARY\|-]` | Post `--kind done` to `all` (retires every worker and marks board `✓ finished`) |
| `swarm stop [--room R] [--from coordinator] <agent> [REASON]` | Retire a single worker cleanly (`__SHUTDOWN__` to `<agent>` + stop sentinel) |
| `swarm logs [--room R] [agent] [-n 50] [-f]` | List available worker logs (when `agent` is omitted) or tail `<state_dir>/<room>/<agent>.log` (`log` alias) |
| `swarm` / `swarm board [--room R \| --archived \| --archive ID] [--bell]` | Open the tabbed room picker (or live/archived board directly); `--bell` enables alerts; non-TTY or `--json` lists rooms |
| `swarm view (hive\|cards) [--room R \| --archive ID] [--bell]` | Open the board with that roster view for this run. `hive` fills the screen |
| `swarm init [--force] [--link-skills] [--codex-rule]` | Scaffold `~/.config/swarm/config.yaml` from detected harnesses on `PATH`, optionally link the bundled skills (`swarm`, `swarm-rooms`, `swarm-headroom`), or install the optional [Codex rule](setup.md#codex) |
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
