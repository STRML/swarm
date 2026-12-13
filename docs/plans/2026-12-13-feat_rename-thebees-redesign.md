# Redesign Plan: `swarm` -> `thebees` Upgrade & Coexistence Safety (`feat/rename-thebees`)

## Context

Rounds 1-4 of the merge gate (`codex-review.sh`) on PR #78 (`feat/rename-thebees`) surfaced blocking and non-blocking migration bugs across the `swarm` -> `thebees` rename. Rounds 1-2 resolved the config, Claude flags, ratings, lenses, `mlx-router` headers, and `init --link-skills` seams, while Rounds 3-4 exposed a structural flaw in how `queens.py` selects between `~/.local/state/thebees/queens.json` and `~/.local/state/swarm/queens.json`.

This plan enumerates every blocking finding from Rounds 1-4, groups them by root mistake, locks the design that eliminates each group, and defines the verification failure matrix.

---

## Blocking Findings Inventory (Rounds 1-4)

| Round | Severity | Finding | Sites |
|---|---|---|---|
| R1 | P1 | The renamed state directory permits duplicate live workers and queens | `src/thebees/store.py:93`, `src/thebees/queens.py:397` |
| R1 | P1 | Legacy Claude configurations retain permission for the old executable (`Bash(swarm:*)`) | `src/thebees/config.py:45` |
| R1 | P1 | Existing user ratings, custom lenses, and board settings disappear after the rename | `src/thebees/ratings.py:27`, `src/thebees/lenses.py:130`, `src/thebees/settings.py:16` |
| R1 | P1 | Renamed headers (`X-Thebees-*`) break `mlx-router` request attribution and stripping | `src/thebees/isolate.py:108-109` |
| R1 | P1 | Legacy config blocks documented `thebees init --link-skills` setup | `src/thebees/config.py:45`, `src/thebees/setup.py:227` |
| R2 | P1 | Split Queens ownership when both `thebees/queens.json` and `swarm/queens.json` exist | `src/thebees/queens.py:400` |
| R2 | P1 | Directory-level lens fallback hides legacy custom lenses once `~/.config/thebees/lenses` exists | `src/thebees/lenses.py:130` |
| R3 | P1 | Coupling `queens.state_path()` to Redis `THEBEES_KEY_PREFIX` hides a joined queen when prefix changes | `src/thebees/queens.py:402` |
| R3 | P2 | Conditional sibling locking (`and candidate.exists()`) races on concurrent first joins | `src/thebees/queens.py:418` |
| R4 | P1 | Single-file precedence in `queens.state_path()` hides legacy queens when both state files exist | `src/thebees/queens.py:401` |
| R4 | P2 | Unconditional sibling locking self-deadlocks when `swarm` symlinks to `thebees` | `src/thebees/queens.py:417` |
| R4 | P2 | Unconditional sibling locking fails with `PermissionError` when unused sibling dir is read-only | `src/thebees/queens.py:417,419` |

---

## Root-Cause Groups & Structural Fixes

### Group 1: Single-file selection over a two-namespace persistent store (`queens.py`, `lenses.py`, `store.py`)
**Mistake:** Treating a rename across two coexisting namespaces (`swarm` and `thebees`) as a single path-picker problem (`pick primary OR legacy`). Any single-path picker either hides records in the unpicked file (R2, R4), flips mid-run when a directory or unrelated env var changes (R3), or splits ownership locks between live processes (R1).

**Design changes (rules out R1-Queens, R2-Queens, R2-Lenses, R3-P1, R3-P2, R4-P1, R4-P2s):**

1. **Workers (`src/thebees/store.py::state_root`):** *(already landed)*
   - Workers are strictly scoped to one Redis namespace (`THEBEES_KEY_PREFIX`).
   - When `THEBEES_STATE_DIR` is unset and `key_prefix() == "swarm"`, return `os.path.join(xdg, "swarm")` unconditionally (never conditioned on `os.path.isdir`), so live `swarm` and `thebees` workers targeting the `swarm` Redis prefix always share PID locks and stop sentinels with zero mid-run flips.

2. **Custom lenses (`src/thebees/lenses.py`):** *(already landed)*
   - `_user_lenses_dirs()` returns `[~/.config/thebees/lenses, ~/.config/swarm/lenses]` (unless explicit `lenses_dir` or `THEBEES_LENSES_DIR` is set).
   - `_load_user_lens()` and `list_lenses()` search both directories in precedence order per lens name, failing closed if a matching filename in primary is broken or invalid.

3. **Queens multi-store model (`src/thebees/queens.py`):** *(new redesign)*
   - **Redis prefix independence:** Queens talks to an HTTP/SSE hub, never Redis. Neither `state_paths(qcfg)` nor `state_path(qcfg)` reads `store.key_prefix()` or `THEBEES_KEY_PREFIX`.
   - **Canonical store list (`state_paths(qcfg) -> list[Path]`):**
     - Explicit `QUEENS_STATE` or `qcfg["state"]` -> `[Path(os.path.expanduser(raw))]` (single store; never touches legacy).
     - Explicit `THEBEES_STATE_DIR` -> `[Path(os.path.abspath(THEBEES_STATE_DIR)) / "queens.json"]` (single store; never touches legacy).
     - Default XDG state -> `[xdg / "thebees" / "queens.json", xdg / "swarm" / "queens.json"]`, deduplicated by `(os.path.realpath(p.parent), p.name)` when parents resolve to the same directory (supporting directory symlinks like `swarm -> thebees`).
     - `state_path(qcfg) -> Path` is kept as a compatibility helper returning `paths[0]` (or `paths[1]` if `len(paths) == 2` and `paths[0]` is absent while `paths[1]` exists, catching `OSError` cleanly); `cmd_queens` passes `paths = state_paths(qcfg)` directly to action handlers rather than a single `st_path`.
   - **File-alias rejection (`_check_regular_state_file(path)`):**
     - `os.replace` and `unlink` operate on directory entries, so a symlinked `queens.json` or multi-link hardlink (`st_nlink > 1`) would silently diverge across directories on save or leave a stale copy on leave.
     - Reject any existing state file where `os.lstat(path)` reports a symlink (`stat.S_ISLNK`), non-regular file (`not stat.S_ISREG`), or `st_nlink > 1` with `QueensError(1, ...)` before reading or mutating. Directory symlinks (`swarm -> thebees`) remain supported via parent-directory deduplication. Concurrent out-of-band directory symlink swaps during an active HTTP call are explicitly outside local flock guarantees.
   - **Inode-ordered, mode-explicit multi-store locking (`_lock_stores(paths, *, mode: Literal["join", "mutate", "read"]) -> set[Path]`):**
     - One clear lock policy per operation, yielding `locked_paths: set[Path]` (paths whose `f"{path}.lock"` is held under `LOCK_EX`):
       - **`mode="join"` (`_cmd_join`):** creates `paths[0].parent` (`mkdir(parents=True, exist_ok=True)`, wrapping `OSError` in `QueensError(1, ...)`), opens `f"{paths[0]}.lock"` with `O_CREAT | O_RDWR` (raising `QueensError(1, ...)` on failure). For `paths[1]` (legacy): never creates `legacy.parent`; probes `os.lstat(legacy)` (failing closed with `QueensError(1, ...)` on `PermissionError`); if `legacy` exists or `legacy.parent` is an existing directory, attempts `O_CREAT | O_RDWR` on `f"{legacy}.lock"` (skipping on `PermissionError`/`EROFS`/`ENOENT`/`ENOTDIR` when absent, or leaving `legacy` out of `locked_paths` on `PermissionError`/`EROFS` when present).
       - **`mode="mutate"` (`_cmd_status`, `_cmd_leave`):** never calls `mkdir`. For each `p` in `paths`, probes `os.lstat(p)` (failing closed with `QueensError(1, ...)` on `PermissionError`); whenever `p` exists OR `p.parent` is an existing directory, opens `f"{p}.lock"` with `O_CREAT | O_RDWR` (skipping on `PermissionError`/`EROFS`/`ENOENT`/`ENOTDIR` when `p` is absent, or leaving `p` out of `locked_paths` on `PermissionError`/`EROFS` when `p` is present). Locking an existing directory even before `queens.json` is written ensures `leave`/`status` serialize behind an in-flight first `join` holding `queens.json.lock`.
       - **`mode="read"` (`_cmd_send`):** never calls `mkdir` and never uses `O_CREAT`. For each `p` in `paths`, probes `os.lstat(p)` (failing closed with `QueensError(1, ...)` on `PermissionError`); if `f"{p}.lock"` already exists, opens `O_RDWR` (skipping on `FileNotFoundError`/`NotADirectoryError`/`PermissionError`/`EROFS`).
     - Opens all eligible lock fds **before** acquiring any `flock`, calls `os.fstat(fd)`, deduplicates by `(st_dev, st_ino)` (closing duplicates while recording every aliased `Path` whose lock fd matched that inode), and **sorts by `(st_dev, st_ino)`** before calling `fcntl.flock(fd, LOCK_EX)`. This guarantees zero AB/BA deadlocks regardless of symlinks or parent creation order, and zero self-deadlocks on aliased directories.
   - **Shared write pre-flight (`_require_writable_owner(owner_path, locked_paths)`):**
     - Called for **every** target store of `_cmd_join` (primary or `--replace` owner), `_cmd_status`, and `_cmd_leave` (every owner in `owners`) **before** any hub `PUT`/`DELETE`.
     - Verifies `owner_path in locked_paths`, `_check_regular_state_file(owner_path)` (if present), and `os.access(owner_path.parent, os.W_OK | os.X_OK)`. Fails closed with `QueensError(1, ...)` with zero hub calls if any check fails (handling a writable pre-existing `0600` `.lock` inside a `0555` read-only parent directory).
   - **Safe store loading (`load_store` & `_load_stores(paths)`):**
     - `load_store(path)` validates `_check_regular_state_file(path)` and opens/reads inside `try/except FileNotFoundError` (catching `OSError` -> `QueensError(1, ...)` instead of unguarded `path.exists()`).
     - `_load_stores(paths)` runs inside `_lock_stores`, deduplicating by resolved `(os.path.realpath(p.parent), p.name)` so directory aliases never produce two logical stores; always includes `paths[0]` plus any existing distinct `paths[1:]`.
   - **Global-ID cross-store resolution (`_resolve_queen_across_stores(stores, explicit_id, qcfg, *, allow_multi=False) -> tuple[str | None, list[tuple[Path, dict]]]`):**
     - Step 1 (select candidate ID):
       - If `explicit_id` is given: candidate is `explicit_id` (never falls through on miss).
       - Else if `QUEENS_ID` or `qcfg.get("id")` is set: candidate is `configured` (never falls through on miss).
       - Else collect unique `qid`s in `by_cwd[_cwd_key()]` across all stores: `> 1` -> `QueensError(2, ...)`, `1` -> candidate.
       - Else collect unique `qid`s across all `st["queens"]`: `> 1` -> `QueensError(2, ...)`, `1` -> candidate, `0` -> `(None, [])`.
     - Step 2 (check all owners globally regardless of selection method):
       - `owners = [(path, st) for path, st in stores if candidate in st["queens"]]`.
       - If `not owners`: return `(None, [])`.
       - If `len(owners) > 1` and not `allow_multi`: fail closed `QueensError(2, f"queen id {candidate!r} exists in multiple state files (...); run 'thebees queens leave --id {candidate}' or remove the stale file")`.
       - Return `(candidate, owners)`.
   - **Command semantics (in-place updates, retryable leave cleanup, `OSError` -> `QueensError`):**
     - `QueensError` carries optional `status: int | None = None`, populated by `Client.call` on `urllib.error.HTTPError`.
     - `save_store` and `save_state` wrap `OSError` in `QueensError(1, ...)`.
     - **`_cmd_join`:** `_lock_stores(paths, mode="join")`, `_load_stores(paths)`. Collects `owners = [(p, st) for p, st in stores if qid in st["queens"]]`:
       - `len(owners) > 1`: fail closed exit `2`.
       - `len(owners) == 1`: checks `_check_existing_owner(...)`; if `--replace` is allowed, updates **in place** in `write_path = owner_path` after `_require_writable_owner(write_path, locked_paths)` (before `_put_queen`).
       - `len(owners) == 0`: checks `_require_writable_owner(paths[0], locked_paths)`, writes new join to `write_path = paths[0]`.
       - Keepalive loop and its `finally` cleanup lock and update `write_path` directly with generation + PID guards.
     - **`_cmd_status`:** `_lock_stores(paths, mode="mutate")`, `_load_stores(paths)`, resolves `(qid, owners)` with `allow_multi=False`. If not found -> `QueensError(2, "not joined; run `thebees queens join` first")`. Calls `_require_writable_owner(owner_path, locked_paths)` before `_put_queen`, then saves in place.
     - **`_cmd_leave`:** `_lock_stores(paths, mode="mutate")`, `_load_stores(paths)`. Resolves `(qid, owners)` with `allow_multi=bool(explicit_id or configured)`. Target ID is `qid or explicit_id or configured or default_id(qcfg)` (preserving remote-only leave when `owners` is empty). Before hub `DELETE`, calls `_require_writable_owner(p, locked_paths)` for every `(p, _)` in `owners`, and persists a fresh `generation` with `keepalive_pid` removed in every owner holding a live/recorded keepalive so no heartbeat can resurrect the queen after `DELETE` (if `DELETE` fails, the stopped record remains retryable via `leave`). On hub `DELETE`: if `owners` is non-empty and hub returns HTTP `404` (confirmed already absent on retry after an interrupted local cleanup), proceeds to remove the local records cleanly; if `owners` is empty, HTTP `404` raises as before. Removes `queen_id` and prunes `by_cwd` in every `owner_path` in `owners`.
     - **`_cmd_send`:** acquires `_lock_stores(paths, mode="read")` and `_load_stores(paths)`. Always checks `_resolve_queen_across_stores(stores, explicit_id, qcfg, allow_multi=False)` so explicit `--id` also fails closed exit `2` on a split duplicate, while preserving unjoined explicit `--id` (`sender = qid or explicit_id or default_id(qcfg)`).
   - **Coexistence contract (explicit boundary with unpatched old `swarm`):**
     - `thebees` vs `thebees` (any prefix): 100% serialized on `(st_dev, st_ino)`-ordered locks; zero duplicate joins and zero hidden queens.
     - Old `swarm` first, then `thebees`: 100% caught by `thebees` (`thebees` locks and inspects `<xdg>/swarm/queens.json`, refuses duplicate joins exit `2`, and `status`/`leave`/`send`/`join --replace` operate on the legacy queen in place).
     - `thebees` first, then unpatched old `swarm`: old `swarm` never reads `<xdg>/thebees/queens.json`, so an unpatched old `swarm` binary joining after `thebees` cannot be blocked locally without patching old `swarm`. If that occurs, subsequent `thebees` commands detect the duplicate fail-closed (exit `2`) and `thebees queens leave --id <id>` clears both stores cleanly.

### Group 2: Incomplete config & setup migration (`config.py`, `worker.py`, `ratings.py`, `ratings_fetch.py`, `settings.py`, `setup.py`)
**Mistake:** Falling back to `~/.config/swarm/config.yaml` without migrating generated flags, sibling config files, or `init --link-skills` behavior.

**Design changes (already landed and verified by `v-pr78-migration-chaos` + `v-pr78-migration-executor`):**
- `config.migrate_legacy_claude_flags()` adds `Bash(thebees:*)` alongside `Bash(swarm:*)` in `--allowedTools` / `--allowed-tools` (space, comma, and `=` forms, parenthesis-aware, never touching `--disallowedTools`), invoked in both `config.load()` and `worker.claude_seat()`.
- `ratings.default_path()` and `settings.default_path()` fall back to `~/.config/swarm/{ratings,board}.json` when primary is absent; `ratings_fetch.run()` writes to `ratings.write_path()` (`~/.config/thebees/ratings.json`) using atomic no-clobber `os.link` and aborts cleanly on `FileExistsError` so concurrent primary edits are never overwritten.
- `setup.run_init()` allows `--link-skills` (and `--codex-rule`) when an existing primary or legacy config is present without overwriting it (`keep_config and not args.codex_rule and not args.link_skills`).

### Group 3: Uncoordinated external wire protocol rename (`isolate.py`)
**Mistake:** Renaming HTTP headers (`X-Swarm-Room`, `X-Swarm-Member`) read and stripped by an out-of-repo proxy (`mlx-router`) in the same commit as the CLI rename.

**Design change (already landed):**
- Keep `X-Swarm-Room`, `X-Swarm-Member`, and `X-Session-Id` on the wire in `src/thebees/isolate.py` until `mlx-router` recognizes and strips `X-Thebees-*`.

---

## Failure Matrix (`queens.py` Multi-Store + Migration Seams)

| # | Scenario | Expected Behavior | Regression Test |
|---|---|---|---|
| 1 | Legacy `swarm/queens.json` has live `alice:1`, `thebees/queens.json` absent; `thebees queens join --id alice:1` | Refuses exit `2` (`already has an active keepalive` / `already joined`) | `test_queens.py` |
| 2 | Both `thebees/queens.json` (`alice:new`) and `swarm/queens.json` (`alice:old`) exist; `queens status --id alice:old` under default or `THEBEES_KEY_PREFIX=swarm` | Finds `alice:old` in `swarm/queens.json`, PUTs to hub, updates `swarm/queens.json` in place | `test_queens.py` |
| 3 | Same dual-file state; `queens status --id alice:new` under default or `THEBEES_KEY_PREFIX=swarm` | Finds `alice:new` in `thebees/queens.json`, PUTs to hub, updates `thebees/queens.json` in place | `test_queens.py` |
| 4 | Same dual-file state; `queens leave --id alice:old` (and retry after hub 404 when local owner remains) | DELETEs on hub and removes `alice:old` from `swarm/queens.json`, leaving `thebees/queens.json` intact; retry on 404 clears stranded local owner | `test_queens.py` |
| 5 | Same dual-file state; `queens send` (no `--id`) from `alice:old`'s cwd | Takes non-creating locked read snapshot across stores, resolves sender `alice:old` from `swarm/queens.json` | `test_queens.py` |
| 6 | Same `queen_id` corruptly present in both files (matched by `--id`, `cwd`, sole queen, or explicit `send --id`) | `status`/`send`/`join` fail closed exit `2` naming both files; `leave --id <id>` clears both stores | `test_queens.py` |
| 7 | `swarm` dir is a symlink to `thebees` dir (directory alias) vs `queens.json` is a file symlink or multi-link hardlink | Directory alias deduplicates cleanly across `join`/`status`/`leave` with zero deadlock; file-level symlink or `st_nlink > 1` hardlink is rejected fail-closed with `QueensError(1, ...)` before mutation | `test_queens.py` |
| 8 | `swarm` dir is read-only (`0555`) and has no `queens.json`; `queens join` | Skips unused sibling lock; succeeds writing `thebees/queens.json` | `test_queens.py` |
| 9 | `swarm` dir does not exist at all; `queens join` | Does not create `<xdg>/swarm/`; writes only `thebees/queens.json` | `test_queens.py` |
| 10 | `swarm/queens.json` exists in a read-only (`0555`) dir — with or without a pre-existing writable `0600` `.lock` — holding `alice:ro` | `join --id alice:ro` still reads `swarm/queens.json` and refuses exit `2`; `status`/`leave`/`join --replace` on `alice:ro` (including duplicate cleanup) fail closed with `QueensError(1, ...)` with **zero** hub calls | `test_queens.py` |
| 11 | Explicit `THEBEES_STATE_DIR` or `QUEENS_STATE` set while `swarm/queens.json` exists | Operates exclusively on explicit path; never touches `<xdg>/swarm/queens.json` | `test_queens.py` |
| 12 | `queens join --replace` on stale same-cwd `alice:old` in writable `swarm/queens.json` | Updates `alice:old` in place in `swarm/queens.json` (no cross-file move, no duplicate) | `test_queens.py` |
| 13 | Old `swarm` joins first (`swarm/queens.json`), then `thebees` joins same ID (any prefix) | `thebees` locks `swarm/queens.json.lock`, reads `swarm/queens.json`, and refuses exit `2` (`swarm`-after-`thebees` is caught fail-closed on subsequent `thebees` calls and cleared by `leave --id`) | `test_queens.py` |
| 14 | `THEBEES_KEY_PREFIX=swarm` worker state (`store.state_root`) before & after `mkdir <xdg>/swarm` | Always returns `<xdg>/swarm`; zero mid-run path flip | `test_config.py` |
| 15 | Primary & legacy custom lenses with distinct names + shared name + broken primary lens | Both distinct lenses resolve/list; primary wins on collision; broken primary fails closed | `test_config.py` |
| 16 | Legacy `ratings.json` fetch + concurrent primary appearance | Normal fetch writes primary preserving manual entries & legacy bytes; concurrent primary aborts leaving both byte-identical | `test_ratings_fetch.py` |
| 17 | Legacy `Bash(swarm:*)` in `--allowedTools` / `--allowed-tools` / quoted space list / nested parens / `--disallowedTools` | Adds `Bash(thebees:*)` only to allowed tool lists; leaves disallowed and nested-paren expressions untouched | `test_config.py` |
| 18 | `thebees init --link-skills` with existing legacy `~/.config/swarm/config.yaml` | Keeps legacy config untouched and links all 4 skills; bare `thebees init` still refuses exit `1` | `test_ergonomics.py` |
