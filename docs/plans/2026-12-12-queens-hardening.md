# Queens CLI State Store & SSE Hardening Design

## Problem & Root Cause

PR #76 introduces `thebees queens` (a new feature not yet on `main`). Review rounds 1–5 surfaced two core invariants that must hold cleanly without ad-hoc workarounds:

1. **Multi-coordinator local state without identity or lock collisions:**
   - Default path is `<state_dir>/queens.json` (overridable by `QUEENS_STATE` / `queens.state`).
   - Lock file is always `Path(f"{path}.lock")` (never `with_suffix(".lock")`), so even a state path ending in `.lock` never aliases its own lock file.
   - Schema is a single `flock`-serialized v2 JSON object:
     `{"version": 2, "queens": {<queen_id>: <record>}, "by_cwd": {<resolved_cwd>: [<queen_id>, ...]}}`
   - Default IDs include a 6-hex hash of the resolved cwd (`<user>:<cwd>-<hash6>`), preventing collisions across directories with the same basename; `join` refuses to overwrite a `queen_id` already joined from a different `cwd` or owned by another live `keepalive_pid`.
   - Identity resolution order for unqualified `status`/`send`/`leave`:
     1. Explicit `--id`
     2. `QUEENS_ID` env var or `queens.id` config
     3. `by_cwd[cwd]` (if exactly 1 active queen in this directory; fail closed with exit 2 if >1)
     4. Sole active queen in the store (if exactly 1; fail closed with exit 2 if >1)
   - Keepalive checks whether its own `queen_id` still exists in `st["queens"]` on each tick (stopping cleanly on `leave`), uses the latest stored record, retries transient errors (`5xx` / network), fails fast on fatal `4xx` / TLS errors, and clears `keepalive_pid` on exit.

2. **Bounded, fail-closed HTTP/SSE client:**
   - `Client.open` uses `NoRedirect` and fails closed to `https://` except loopback hosts.
   - Read (`who`, `rooms`, `tail`) AND write (`join`, `status`, `send`) endpoints fail closed on empty 200 bodies or missing server-stamped fields (`queen_id` / `id` / collection lists).
   - `events()` verifies `Content-Type: text/event-stream`, reads incrementally via `read1(8192)` so CR-only (`\r\r`) live streams deliver events immediately without blocking for `\n`, resets the liveness deadline on SSE comment heartbeats (`: keepalive`) and blank-line boundaries, caps line/event bytes and outgoing `send` bodies (`128 KiB`), never regex-scrapes untrusted partial JSON, and raises `MalformedEventError` immediately on oversized lines/events (advancing cursor only if a validated server SSE `id:` was present, else failing fast with exit 1). If a stream closes after an unadvanceable malformed event without strictly advancing `after > start_after`, `watch` fails fast with exit 1 even if prior duplicate IDs were replayed.
