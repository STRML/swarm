# Queens CLI State Store & SSE Hardening Design

## Problem & Root Cause

PR #76 introduces `swarm queens` (a new feature not yet on `main`). Review rounds 1–4 surfaced two architectural invariants that must hold cleanly without ad-hoc patches:

1. **Multi-coordinator local state without identity collisions or destructive migrations:**
   - Default path is `<state_dir>/queens.json` (overridable by `QUEENS_STATE` / `queens.state`). Because `queens/<slug>-<hash>.json` never shipped to `main`, there is no separate per-ID directory to migrate or delete.
   - Schema is a single `flock`-serialized v2 JSON object:
     `{"version": 2, "queens": {<queen_id>: <record>}, "by_cwd": {<resolved_cwd>: [<queen_id>, ...]}}`
   - All lifecycle writes (`join`, keepalive tick, `status`, `leave`) acquire an exclusive `fcntl.flock` on `<state_path>.lock`, read-modify-write atomically via `tempfile.mkstemp` + `os.replace`, and unlink only `path` when `queens` is empty.
   - Identity resolution order for unqualified `status`/`send`/`leave`:
     1. Explicit `--id`
     2. `QUEENS_ID` env var or `queens.id` config
     3. `by_cwd[cwd]` (if exactly 1 active queen in this directory; fail closed with exit 2 if >1)
     4. Sole active queen in the store (if exactly 1; fail closed with exit 2 if >1)
   - Keepalive checks whether its own `queen_id` still exists in `st["queens"]` on each tick (stopping cleanly on `leave`), uses the latest stored record (preserving `status` updates), and retries transient errors (`5xx` / network) while failing fast on fatal `4xx` / TLS errors.

2. **Bounded, fail-closed HTTP/SSE client:**
   - `Client.open` uses `NoRedirect` and fails closed to `https://` except loopback hosts.
   - `who`, `rooms`, and `tail` fail closed on empty 200 bodies, missing keys, or null/non-list collections.
   - `events()` verifies `Content-Type: text/event-stream`, caps line/event bytes and per-event deadline, caps outgoing `send` bodies (`128 KiB`), never regex-scrapes untrusted partial JSON for cursors, and calls `on_malformed` immediately on oversize detection (before draining) so even a mid-drain connection reset or timeout fails fast with exit 1 instead of spinning forever on an unadvanceable cursor.
