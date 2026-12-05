# Verifier Lenses & Unified Plan-to-Ship Debate in `swarm`

**Goal (artifact-free):** For any repository and engineering task, produce high-signal, non-overlapping adversarial critique from distinct model families and failure angles — shaping the plan before coding and verifying the diff before merge — inside one multi-agent runtime, without planner bias, duplicate-finding bloat, or untrusted skill prompt injection.

## Approaches considered

- **Reflex (rejected):** Add a generic `--persona` flag + LLM-driven "SME persona generator" inside `swarm` that scrapes external skill registries/web docs, stuffs background prose into 4–6 persistent verifier prompts, and keeps the same verifier sessions alive from plan debate through merge review.
  - *Why rejected:* (1) `cc-debate`'s empirical measurement (`workflows/review-panel.js`) showed 12 generic seats rediscovered the same defect — marginal seats pay off only when each asks an orthogonal question; (2) keeping plan-phase sessions through merge causes sunk-context planner bias and stale codebase memory; (3) auto-injecting unvetted external `SKILL.md` files into tool-using verifiers is an indirect prompt-injection & exfiltration vector; (4) embedding LLM calls inside `swarm` violates its clean non-LLM bus/launcher architecture.
- **Alternative (rejected):** Keep `cc-debate` as a separate shell/acpx tool for plan & diff review, and use `swarm` strictly for parallel implementation.
  - *Why rejected:* Duplicates ~1,100 lines of multi-harness spawning, PTY workarounds, file-polling, and wedge detection that `swarm` already solves natively, and forces manual quote-copying between reviewers instead of direct `@member` debate on one board.
- **Chosen:** Two-phase panel lifecycle (**Plan Panel → `plan-invariants.md` → Fresh Diff Panel**) with thin, deterministic `swarm` runtime primitives (`--lens`, cross-verifier vendor spread, `swarm panel-check`, `swarm verdicts`, safe auto-verdict promotion, read-only Claude verifier lockdown) + an upgraded `skills/swarm/SKILL.md` coordinator workflow with a strict Tier 0a / Tier 0b / Tier 1 / Tier 2 trust ladder.

---

## Architecture & Lifecycle

```text
Phase 0: Plan Debate (optional — no worktrees needed)
  coordinator writes plan -> `swarm panel-check --plan <path> --workspace <repo>`
       │  emits deterministic `target: plan-<sha256[:12]>`, floor lenses, and clean Tier-0b paths
       ▼  spawn 2–4 lenses across distinct vendors with `--no-snapshot` (plan text inlined in brief)
  [grounder]  [architect/simplifier]  [skeptic]  [pentester*]
       │  direct @-debate (or coordinator-mediated when a seat is tool-less `agy`) -> revise plan
       ▼  `swarm verdicts --sha plan-<hash>` == quorum PASS (exit 0)
  distill `plan-invariants.md` (15–30 lines: locked decisions + falsifiable must-hold checks)
  retire plan panel (`swarm stop`)

Phase 1: Build (worktrees cut)
  workers read brief + `plan-invariants.md` and build tracks
  (coordinator answers design questions from `plan-invariants.md`, or spawns 1 targeted lens on a genuine fork)

Phase 2: Fresh Impl Panel (cold sessions — zero planner bias)
  `swarm panel-check --base <ref> --workspace <wt>` (unified merge-base diff + untracked files + fail-closed `security_grep`)
       │
       ▼  spawn cold diff lenses (`executor`, `state`, `cartographer`, `pentester`*, pinned domain lens*)
  each verifier receives ONLY: diff + repo + `plan-invariants.md` + clean Tier-0 pointers
       │  coordinator collapses duplicate `file:line` findings & runs refutation check on disputed claims
       │  on fix rounds (`sha1 -> sha2`): wake all active track verifiers on `sha2` (or `swarm stop` satisfied lenses)
       ▼  `swarm verdicts --sha <head-sha> --track <T>` == quorum PASS (exit 0) -> `swarm verify` -> `swarm done`
```

Review-only use (direct `/debate:run` replacement) simply runs Phase 0 alone (on a plan) or Phase 2 alone (on an existing diff/PR) and calls `swarm done` — zero worktrees required.

---

## Design: Runtime Changes (`src/swarm/`)

`swarm` stays strictly **zero-LLM** (deterministic bus, seat router, launcher, TUI). Every runtime addition is small, composable, and backwards-compatible with existing single-verifier swarms.

### 1. Built-in & Custom Lenses (`src/swarm/lenses.py` + `src/swarm/prompts/lenses/*.md`)

Bundled as package data (`pyproject.toml`: `swarm = ["prompts/*.md", "prompts/lenses/*.md"]`):

| Lens | Focus (orthogonal question) | `needs_tools` | `min_role` | Typical phase |
|---|---|---|---|---|
| `executor` | Runtime control flow: exit codes, quoting, races, error propagation | `true` | `verifier-lite` | `diff` |
| `state` | State & lifecycle: clean first run, stale second run, partial writes, trailing newlines, round-tripping | `true` | `verifier-lite` | `diff` |
| `grounder` | Factual claims vs actual repo (`CONFIRMED` / `WRONG` / `UNVERIFIABLE` with `file:line`) | `true` | `verifier-lite` | `plan` |
| `cartographer` | Blast radius & drift: callers, config keys, tests, docs left stale | `true` | `verifier-lite` | `diff` |
| `pentester` | Attacker view: injection, path traversal, auth/trust boundaries, secrets, TOCTOU | `true` | `verifier` | `both` |
| `simplifier` | Accidental complexity, YAGNI, shallow wrappers, concrete lines to delete | `false` | `verifier-lite` | `both` |
| `architect` | Structural integrity, phase ordering, graceful degradation, missing alternatives | `false` | `verifier` | `plan` |
| `operator` | 3 AM reliability: observability, retries/backoff, timeouts, rollback, blast radius | `false` | `verifier-lite` | `both` |
| `skeptic` | Unstated assumptions, hang/blocking paths, consumer-side parser gaps, fatal flaw | `false` | `verifier` | `plan` |

**Resolution, anti-shadowing & anchored filesystem safety (`src/swarm/lenses.py`):**
- `--lens <name-or-path>` on `swarm spawn` (one lens per verifier seat; spawn multiple seats for a panel). All CLI validation errors write to `sys.stderr` and return/exit `2` explicitly (never `raise SystemExit("msg")`, which exits `1`).
- **Bare names vs explicit paths:**
  - Explicit paths **must contain `/`** (e.g., `./lenses/db.md`, `/abs/path/db.md`).
  - Bare names (no `/`): must match `^[A-Za-z0-9][A-Za-z0-9._-]*$` (rejects `.`, `..`, leading `.`) and must **not** end with `.md` (passing `--lens pentester.md` exits `2` with guidance to use `--lens pentester` or an explicit path containing `/`).
  - Bare-name lookup order:
    1. **Built-in lenses** (`src/swarm/prompts/lenses/<name>.md`) — **cannot be shadowed** by any user or repo file. Display label: `<name>`.
    2. **User curated lenses** (`~/.config/swarm/lenses/<name>.md`, or `$SWARM_LENSES_DIR/<name>.md`). Display label: `user:<name>`.
    3. Repo-local `.swarm/lenses/<name>.md` is **never** auto-loaded by bare name.
  - Explicit paths (`--lens ./path/to/foo.md` or `--lens /abs/path/foo.md`):
    - Must end with `.md`, have a valid non-hidden stem (`^[A-Za-z0-9][A-Za-z0-9._-]*$`), and **must not** collide with any built-in lens name (e.g. `.swarm/lenses/pentester.md` exits `2`). Display label: `path:<stem>`.
  - **Anchored safe opening (following `codex_rule._rule_directory()` pattern, NOT `cli._open_body_file()`; every loaded file requires `S_ISREG`, `st_size <= 64 KiB`, strict UTF-8, and zero NUL `\x00` bytes):**
    - User lenses: resolve `os.path.realpath(lenses_dir)` and open with `O_RDONLY | O_DIRECTORY`, then open `<name>.md` inside it with `O_NOFOLLOW | O_NONBLOCK` (no `st_nlink == 1` restriction so Nix/hardlinked dotfiles work).
    - Relative explicit paths: reject any `..` part, walk component-by-component from `cwd` with `O_NOFOLLOW | O_DIRECTORY`, open leaf with `O_NOFOLLOW | O_NONBLOCK`.
    - Absolute explicit paths outside `cwd`: reject raw `..` parts before resolution, `os.path.realpath()` the parent directory anchor (preserving macOS OS root symlinks like `/var -> private/var` and `/tmp -> private/tmp`), open anchor with `O_RDONLY | O_DIRECTORY`, then open leaf with `O_NOFOLLOW | O_NONBLOCK`.

**Unified persistence across manual respawn, room rolls & failover:**
- **Do NOT add `"lens"` to `store.MEMBER_FIELDS`** (avoids exposing unvalidated `--lens` on `swarm join` and preserves `store.join_member()`'s signature).
- **Pre-pick respawn resolution (`spawn.py`):** Before `prefetch_scores()` and `pick_and_join()`, if `k_member(room, agent)` already exists in Redis, read its existing `role`, `lens`, `lens_needs_tools`, and `no_snapshot`:
  - If `--lens` and `--role` are both omitted on a manual respawn (`swarm spawn --room R --as v1`), inherit `args.role = existing["role"]`, `lens_label = existing["lens"]`, `needs_tools = (existing["lens_needs_tools"] == "1")`, and `no_snapshot = (existing["no_snapshot"] == "1")`.
  - If `--lens` is omitted and `--role` IS explicitly passed on a member with an existing lens, reject writing roles with exit `2` (never demote a lensed verifier into an unlocked `"worker"` while keeping `<agent>.lens`), and still inherit `lens_needs_tools` / `no_snapshot` unless overridden.
  - On `failover_pick_and_join()`, `attempt_failover()` passes pre-resolved `lens_label` + `needs_tools` + `no_snapshot` directly (never re-running CLI `--lens` resolution on display labels like `user:foo` or `path:bar` which contain `:`).
- **Atomic post-pick write:** Only write `<state_dir>/<room>/<agent>.lens` inside `pick_and_join()` **after** `pick_seat()` succeeds (and after `refuse_if_sandboxed()` / `refuse_if_running()`), so failed spawns (exits 1/2/3/4/5) never clobber an existing member's `.lens` file.
- Store `lens` (display label), `lens_needs_tools` (`"1"` if true), and `no_snapshot` (`"1"` if true) on the Redis member hash in `spawn.join_or_rejoin()` (`lens_needs_tools` and `no_snapshot` in `store.PRIVATE_FIELDS`; `lens` exposed in `list_roster()`). On rejoin with a new `--lens` whose `needs_tools` is `False`, include `"lens_needs_tools"` in `drop` (`spawn.py:270-273`) so a prior `"1"` never lingers.
- `Worker._own_state_names()` (`worker.py:522-527`) adds `f"{self.agent}.lens"` so `swarm room roll` migrates it.
- `Worker.system_prompt()` (`worker.py:1068-1084`) guards `hasattr(self, "state_dir")` (for `Worker.__new__` tests), reads **only** `<state_dir>/<room>/<agent>.lens` (never opens `member["lens"]` as a file path from Redis), and appends the lens section **after** all `.replace("{...}", ...)` calls.

**Shared read-only role predicate, capability checks & Claude verifier lockdown:**
- Add shared helper `config.is_readonly_role(cfg, role)`:
  - Looks up `band = (cfg.get("roles") or {}).get(role)`.
  - Returns `True` if `isinstance(band, dict)` and `band.get("writes", True) is False`, **OR** if `band is None` and `role in ("verifier", "verifier-lite")` (ensures no-`config.yaml` `--harness` spawns work and never fail open!).
  - Use `config.is_readonly_role(cfg, role)` consistently across `spawn.py`, `claude_seat()`, `is_writer_member()`, `room_load()`, `vendor_dock()`, and `hive.py`.
- Change `spawn --role` in `cli.py:1422` to `default=None`:
  - Fresh member (not in Redis): if `--lens` set and `--role` omitted → `lens.min_role`; if both omitted → `"worker"`.
  - Existing member (manual respawn): inherit `existing["role"]` as specified above.
  - Whenever a lens is active (new or inherited) and `not config.is_readonly_role(cfg, role)` → exit `2`.
  - Whenever a lens has `min_role == "verifier"` and `role == "verifier-lite"` → promote to `"verifier"` with a stderr notice (explicit `--harness`/`--model` overrides respected with a warning).
- Shared capability helper `config.has_tools(seat_cfg)`:
  - Validate `seat.tools` and `seat.writes` as `bool` in `config.check_seat()` (`config.py:52`).
  - Returns `seat_cfg["tools"]` if explicitly configured, else `not (seat_cfg.get("kind") == "agy" and not writes(seat_cfg))`.
  - Thread `needs_tools` through `headroom.seats_in_band()`, `config.eligible()`, `config.candidates()`, `config.local_candidates()`, `config.choose()`, `config.choose_local()`, `spawn.pick_auto()` (including `mode == "prefer"`), and `local.pick_only()` (`local.py:219`) so neither cloud nor local selection nor quota prefetch picks/probes tool-less seats when `needs_tools=True`.
  - Explicit `--harness` pinning a tool-less seat with `needs_tools=True` exits `2`.
- **Read-only Claude verifier lockdown (`worker.py:1810-1832`):**
  - Guard `getattr(w, "r", None)` and `getattr(w, "cfg", None)` for `SimpleNamespace` unit tests (`tests/test_config.py`).
  - When `config.is_readonly_role(w.cfg, member_role)` is True, strip `Edit`, `Write`, and `Bash(gh:*)` from `--allowedTools` (handling both space-separated, comma-separated, and `--allowedTools=...` forms, and dropping the `--allowedTools` flag itself if its value list becomes empty so Commander never eats the next flag) AND append `--disallowedTools Edit Write Bash(gh:*)`.
  - Document that `omp` seats are unsandboxed and should not be used for untrusted external PRs.

### 2. Cross-Verifier Vendor Diversity (`src/swarm/spawn.py`, `src/swarm/config.py`, `src/swarm/headroom.py`)

- Extend `RoomLoad` (`spawn.py:67-73`) with `panel_vendors: dict[str, dict[str, int]]` (`{vendor: {pool: count}}`, matching `RoomLoad.vendors`).
- In `room_load()` (`spawn.py:76-102`), populate `panel_vendors` from live, non-retired members where `config.is_readonly_role(cfg, member.get("role"))` is True (excluding `coordinator` and excluding writing `worker`/`deep` seats that happen to run on `agy`), scoped by exact track equality: `(member.get("track") or "") == (track or "")`.
- Add `panel_vendor_penalty` config setting (default `DEFAULT_PANEL_VENDOR_PENALTY = 40.0` in `config.py`).
- In `vendor_dock()` (`config.py:525-550`) for read-only roles:
  - Dock `verifier_vendor_penalty` if `cand_vendor in track_vendors`.
  - **Plus** dock peer verifiers from `panel_vendors.get(cand_vendor)` using the same anti-double-dock math as `vendor_load` (`config.py:543-550`): `penalty * other_pool + max(0.0, penalty - spread) * same_pool` (`same_pool = 0` for local seats).
  - Never moves a candidate across tiers.
- Update `config.choose()` guard (`config.py:691`) to `if vendor_load or track_vendors or panel_vendors:` and pass `panel_vendors` in **both** `choose()` calls in `spawn.pick_auto()` (`spawn.py:126-129, 134-137`).
- Update `swarm headroom --pick ROLE [--room R] [--track T] [--lens L]` (`headroom.py:1148-1164`):
  - Apply `--lens` role validation/promotion and `needs_tools` resolution.
  - Connect to Redis when `--room`, `--track`, or `$SWARM_ROOM` is present; only hard-exit `3` on unreachable Redis when `--room` or `--track` was **explicitly** passed (degrade gracefully when only implicit `$SWARM_ROOM` is in `os.environ`, preserving offline `tests/test_headroom.py`).
  - Follow `store.moved_to()` before `room_load()`, and pass `panel_vendors` + `needs_tools` into `pick()`. Add `--lens` to `OPTIONS_WITH_VALUE` (`cli.py:1495`) if global/shared.

### 3. Auto-Reply Verdict Promotion, Loop Guard & `agy` Plan Mode (`src/swarm/worker.py`, `src/swarm/store.py`)

1. **Unified `cc` splitting & `auto` marker (`store.py`):**
   - Move `cli._split_cc(to, cc)` into `store.split_cc(to, cc)` and call it from both `cli.cmd_send` and `Worker.post()`.
   - Add `"auto"` to `store._OPTIONAL_FIELDS` (`store.py:343`) and extend `store.make_fields(..., auto=False)` and `Worker.post(..., cc="", sha="", status="", auto_generated=False)` so worker-generated auto posts always merge `cc` into `to` AND stamp `auto="1"`.
   - In `Worker.wake()`, compute `waking = [m for m in msgs if store.wakes(m, self.agent, groups)]`. Evaluate `auto_kind(waking or msgs)` where `auto_kind(batch)` checks `all(m["kind"] in (AUTO, ECHO) or m.get("auto") == "1" for m in batch)`. This ensures held `fyi`/`cc` posts can NEVER defeat the ping-pong guard and two auto-promoting verifiers can never loop `kind="verdict"`.
2. **Strict `VERDICT:` promotion on `auto_reply` (`worker.py:927-944`):**
   - Trigger on **any** verifier (`config.is_readonly_role(self.cfg, role)`) when `auto_reply` is True (covers both read-only `agy` AND sandboxed `codex` without `--codex-rule` where `posted_since()` is False) AND `auto_kind(waking or msgs) == AUTO`.
   - Parse strictly: strip fenced code blocks (` ``` ` / `~~~`), take the final non-empty non-fenced line, strip optional surrounding `**` / `` ` ``, and match:
     ```regex
     ^VERDICT:\s+(PASS|CHANGES_NEEDED)\s+([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])$
     ```
     (rejects trailing `.`, `,`, `)` and ignores quoted `VERDICT:` examples inside prose or code fences).
   - Addressing on promotion (derived **solely** from `waking` senders, never held `fyi`/`cc` bystanders; always using `self.coordinator`, never literal `"coordinator"`):
     - `PASS`: `--to self.coordinator`, `--cc <non_coord_waking_senders>`.
     - `CHANGES_NEEDED`: split `waking_senders` into `non_verifiers` and `peer_verifiers` (via `config.is_readonly_role`). If `non_verifiers` is non-empty, send `--to <non_verifiers>`, `--cc <self.coordinator + peer_verifiers>`; otherwise send `--to self.coordinator`, `--cc <peer_verifiers>`.
3. **`agy` `--no-snapshot`, `AGY_ARGV_LIMIT` budget, and `role_guide()` (`worker.py`, `src/swarm/prompts/worker.md`):**
   - Guard `getattr(w, "r", None)` in `agy_seat()`. When `no_snapshot` is set in Redis member metadata, `agy_seat()` skips `workspace_snapshot()` and uses a plan-review note instead of `AGY_NOTE`'s *"including the workspace snapshot at the end"*.
   - When `self.replies_on_stdout()` is True: omit `Reply on the board: swarm send ...` in `render()` (`worker.py:1049`) AND replace `{REPLY}`/`swarm send` instructions in `worker.md` with stdout reply wording so `system_prompt()` never contradicts `AGY_NOTE`.
   - Update `role_guide()`:
     - Stdout-only verifiers: end final reply with exact final line `VERDICT: PASS <sha-or-plan-id>` or `VERDICT: CHANGES_NEEDED <sha-or-plan-id>`.
     - Tool-capable verifiers: accept `<full-commit-sha-or-plan-id>` on `--sha`, allow targeted `--kind question` / `@<peer-lens>` cross-examination (forbidding bare acks/progress notes), AND include explicit fallback wording: *"If `swarm send` fails due to sandbox restrictions, put your full critique in your final reply and end with exact final line `VERDICT: PASS <sha-or-plan-id>` or `VERDICT: CHANGES_NEEDED <sha-or-plan-id>`."*
   - **Unconditional `AGY_ARGV_LIMIT` (`120_000` bytes) invariant:** Budget held (`riding`) posts in `Worker.render()` when `self.seat["kind"] == "agy"`, shrink `workspace_snapshot` next inside `agy_seat()`, AND apply a mandatory final UTF-8 byte-truncation fallback on `prompt` (with `\n[truncated to fit agy argv limit]`) in **both** writable and read-only branches of `agy_seat()` so `agy_prompt()` never raises `ValueError` and silently drops a wake.

### 4. Deterministic Panel Preflight (`swarm panel-check`, new module `src/swarm/panel.py`)

Zero-LLM CLI command (`swarm panel-check [--base REF] [--workspace DIR] [--diff-file PATH] [--plan PATH] [--json]`, no Redis needed — add `"panel-check"` and `"lenses"` to `_uses_room() == False` in `cli.py:1515` and dispatch both before `store.connect()` at `cli.py:1589`):

- **Diff mode (`--base` or default merge-base with `main`/`master`, or `--diff-file`):**
  - Resolves `merge_base = git -C <dir> merge-base HEAD <base>`, collects exact unquoted paths via `git -C <dir> diff --no-ext-diff --name-only -z <merge_base>` (avoiding C-quoting on spaces/non-ASCII filenames), runs `git -C <dir> diff --no-ext-diff --no-textconv <merge_base>` (committed + uncommitted, zero double-counting), and inspects untracked files via `git -C <dir> ls-files -z --others --exclude-standard` using `lstat` / `O_NOFOLLOW` (failing closed `security_grep=True` on untracked symlinks or binary files).
  - Exact hunk-scoped `files_changed`, `lines_added`, `lines_removed`.
  - **Executable agent/workflow files (never `docs_only`, always `security_grep=True` & `untrusted_in_diff=True`):** `**/CLAUDE.md`, `**/AGENTS.md`, `**/CONTEXT.md`, `**/GEMINI.md`, `CONTRIBUTING.md`, `docs/adr/**`, `.claude/**`, `.gemini/**`, `.agents/**`, `.codex/**`, `skills/**`, `src/swarm/prompts/**`, `.swarm/**`, `examples/global-rules.md`, `.mcp.json`, `.github/workflows/**`.
  - `docs_only`: true iff every changed/untracked path has a prose extension (`.md`, `.txt`, `.rst`, `.adoc`) or is `LICENSE`, AND matches none of the executable agent/workflow paths above (so `docs/conf.py` or `docs/build.sh` is never `docs_only`).
  - **`security_grep` (fail-closed):** scans **both `+` and `-` hunk lines** (catches deleted auth checks, deleted `O_NOFOLLOW`, deleted `refuse_if_sandboxed`), diff headers (`new mode 100755`), untracked file contents, and paths for: `auth|credential|password|passwd|secret|token|api[_-]?key|crypt|hmac|signature|permission|sudo|chmod|eval|exec\(|subprocess|shell=True|sanitiz|escape|injection|curl.*\|.*sh|sandbox|symlink|O_NOFOLLOW|refuse_if_sandboxed|os\.system|os\.popen|os\.exec|pickle|yaml\.load|ctypes|r\.eval|verify\s*=\s*False|dangerously-skip-permissions|allowedTools|claude_flags`. Any git/read error fails closed (`security_grep = True` with error reason).
  - Deterministic lens selection (`required` floor vs `suggested`):
    - `docs_only` and not `security_grep` → `["grounder"]`
    - Code diff floor → `["executor"]`
    - `files_changed >= 3` or `touches_filesystem` → add `state`
    - `files_changed >= 5` → add `cartographer`
    - `security_grep` → **floor** `pentester` (`role: verifier`)
    - `lines_added >= 150` → add `simplifier`
- **Plan mode (`--plan <path>`):**
  - Emits `"target": "plan-<sha256[:12]>"` directly.
  - Runs fail-closed `security_grep` over plan text and detects backticked repo path/symbol citations.
  - Floor lenses: `grounder` (when repo paths/symbols cited) + `architect` + `skeptic` (+ `pentester` floor if `security_grep` hits).
- **Repo context discovery (100% deterministic, paths only, never contents):**
  - Lists present repo context files (`CLAUDE.md`, `AGENTS.md`, `CONTEXT.md`, `GEMINI.md`, `CONTRIBUTING.md`, `docs/adr/*.md`, `.claude/skills/*/SKILL.md`, `.swarm/lenses/*.md`) and marks **every** path modified in `merge_base..working-tree` or untracked as `untrusted_in_diff: true`.
  - Does **not** run heuristic matching over `~/.agents/skills/`.

### 5. Multi-Verifier Verdicts, Quorum, Room Roll & TUI (`store.py`, `cli.py`, `hive.py`, `board.py`)

- **`swarm verdicts [--room R] [--sha TARGET] [--track T] [--archive AID] [--json]`:**
  - `store.collect_verdicts()` pages through the stream in bounded chunks (`count=500`), groups hex commit SHAs (`^[0-9a-fA-F]{7,40}$`) by **bidirectional prefix compatibility** (so a 40-char verdict and a 7-char verdict for the same commit match under either `--sha <40-char>` or `--sha <7-char>`, rejecting only divergent hex SHAs that share a prefix; `plan-*` targets stay exact), and picks each verifier's newest `id_key` *after* prefix merging (so a 40-char `PASS` supersedes an earlier 7-char `CHANGES_NEEDED` on the same commit).
  - **Fail-closed quorum (live rooms):** Expected verifiers = **all non-retired verifiers on the roster** (`config.is_readonly_role(cfg, member.get("role"))` and `member.get("state") != "retired"`, matching `--track T` when given, **regardless of `present`**). A crashed verifier whose 90s presence expired renders as `GONE` and blocks exit `0` — only explicit `swarm stop` (`state="retired"`) removes a verifier from quorum.
  - **Archived rooms (`--archive AID`):** Render verdicts from all verifiers on the archived roster including `retired` verifiers (since `swarm done` retires every member before archive).
  - **Exit codes:**
    - When `--sha TARGET` is given: `0` = every expected verifier has `PASS` on `TARGET` (and >= 1 expected verifier); `1` = any verifier has `CHANGES_NEEDED` on `TARGET`; `10` = none failed, at least one `PENDING`/`GONE` (or zero verdicts).
    - When `--sha` is omitted: evaluate each expected verifier's **latest verdict across all targets** (so a resolved Round-1 `CHANGES_NEEDED` on `sha1` never triggers exit `1` after `PASS` on `sha2`).
  - Surface any un-keyed `kind="verdict"` posts (missing `--sha`/`--status`) in a visible `WARNINGS` footer / JSON `unkeyed` list.
  - Table columns: `TARGET | VERIFIER | LENS | MODEL (HARNESS) | STATUS | MSG_ID`.
- **`swarm room roll` verdict preservation (`store.py:1503-1590`):**
  - Carry the latest superseded `kind="verdict"` post per `(from, sha)` in original stream order in `_open_successor()` (and any already-read roll-window verdicts in `_carry_pending_posts()` even when `needed == []`) into `NEW` stamped with `carried_from` AND **`cc = fields["to"]`** so `primary_targets(msg) == ""` (`store.wakes() == False` for all post-roll `swarm spawn` / `--replay` joiners while `collect_verdicts()` still reads `from`/`sha`/`status`).
- **`swarm verify <member>` (`cli.py:594-608`):** Backwards-compatible; optionally warns on stderr only if a non-retired track verifier's **newest** verdict across all SHAs is `CHANGES_NEEDED`.
- **`hive.py` (`hive.py:282-300, 351, 376, 385, 566-567`):** In `group_tracks()` (`hive.py:291`), route read-only verifier roles (`role in ("verifier", "verifier-lite")`) into uncounted `roles` cells regardless of `track`. This keeps worker track denominators (`draw_track()` lines 376 & 385, Queen tally line 567) exact (`1/1` not `1/4`) AND prevents `ZeroDivisionError` on writerless review-only tracks (`--track PR-42`).
- **`board.py` (`board.py:219, 357-360, 606-616, 1785-1830, 1902-1910`):**
  - Keep `CARD_LINES = 4` and `DETAIL_ROWS = 11` unchanged: show lens inside `runtime_text()` (e.g. `opus-5-5 · pentester (claude)` when it fits) and on `detail_view()`'s existing `role` line (`verifier · pentester`).
  - Preserve `sha` and `status` on `Post` and add `"verdict"` to `KIND_TAGS`.

---

## Design: Skill & Trust Ladder (`skills/swarm/SKILL.md` + `docs/`)

### Skill & Background Trust Ladder

| Tier | Source | Allowed action |
|---|---|---|
| **0a (User-trusted)** | `~/.config/swarm/lenses/*.md` and already-installed `~/.agents/skills/` | Auto-attach pointers/lenses freely. |
| **0b (Repo-clean)** | Repo docs (`CLAUDE.md`, `CONTEXT.md`, `docs/adr/`, `.claude/skills/`, clean `.swarm/lenses/`) **NOT flagged `untrusted_in_diff`** | Auto-attach file paths + specific falsifiable claims (for `agy` seats with `--no-snapshot`, inline the needed plan/invariants directly in `--brief`). |
| **1 (Suggest & Quarantine)** | External skill registries (`find-skills` / GitHub) when a repo uses an uncovered stack, or diff-modified repo lenses | Zero-tool text audit (rejecting bundled scripts, shell commands, URLs/network calls, secret/env access, or verdict-override text) → distill into a 15–30 line plain checklist → **save only after one-time user approval** to `~/.config/swarm/lenses/<stack>.md` (graduates to Tier 0a). |
| **2 (Hard Refusal)** | Live auto-fetch & auto-inject of unvetted external `SKILL.md` / bundled scripts, or auto-attaching any `untrusted_in_diff` repo file | Hard refusal — never run unattended. |

### Coordinator Workflow Updates

- **`skills/swarm/SKILL.md`:** Document Phase 0 (Plan Debate using `panel-check --plan` target + `--no-snapshot` + inlined plan for `agy` seats + `plan-invariants.md` handoff), Phase 2 (Fresh Impl Panel + refutation/dedupe + multi-round `sha1 -> sha2` re-wake rule), and standalone Review-only mode replacing `/debate:run`. Note coordinator-mediated contradiction rounds whenever a seat is read-only `agy`.
- **Full `CONTRIBUTING.md` doc sync:** Update `skills/swarm/SKILL.md`, `skills/rooms/SKILL.md`, `skills/headroom/SKILL.md`, `src/swarm/prompts/worker.md`, `docs/cli.md`, `docs/seats.md`, `docs/board.md`, `docs/architecture.md`, and `examples/config.yaml` in the same PR.

---

## Refusal list (explicitly NOT building)

- **No embedded LLM calls inside `swarm` Python code** (no LLM classifier, no LLM refuter daemon, no auto-persona generator).
- **No freeform "Staff Engineer SME" role-play persona templates** — lenses are strictly orthogonal failure-mode checklists.
- **No unattended external registry skill fetching/injection** (Tier 2 hard refusal), and **no auto-attaching `untrusted_in_diff` repo docs/skills/lenses**.
- **No shadowing of built-in lens names** (by bare name, `.md` suffix, or custom file stem).
- **No heuristic global `~/.agents/skills/` matching inside `panel.py`** — the coordinator already sees installed skills natively.
- **No changing Codex's `-s workspace-write` flag in this spec** — Codex verifiers currently write `.tmp/post.txt` inside the workspace for `--body-file` (`worker.py:1080`); decoupling long post transport belongs in a dedicated follow-up.
- **No breaking changes** to existing `swarm spawn --role verifier`, `swarm verify <member>`, or single-verifier workflows.

---

## Assumptions (reversible defaults taken without asking)

- Default `panel_vendor_penalty: 40.0` (matches `verifier_vendor_penalty`).
- Built-in lens set starts with the 9 proven `cc-debate` lenses (`executor`, `state`, `grounder`, `cartographer`, `pentester`, `simplifier`, `architect`, `operator`, `skeptic`).
- Un-keyed `kind="verdict"` posts stay valid in `swarm send` for backwards compatibility, but `swarm verdicts` surfaces them as explicit warnings rather than counting them toward quorum.

---

## Implementation Plan & Verification

### File tree to create / modify
- **New:**
  - `src/swarm/lenses.py` — built-in lens metadata table, anchored safe `O_NOFOLLOW | O_NONBLOCK` loader, anti-shadowing rules, `swarm lenses` command.
  - `src/swarm/prompts/lenses/{executor,state,grounder,cartographer,pentester,simplifier,architect,operator,skeptic}.md` — concise lens prompts.
  - `src/swarm/panel.py` — deterministic `panel-check` (unified `--no-ext-diff --no-textconv` merge-base diff + `ls-files -z` untracked files, `+`/`-` fail-closed `security_grep`, executable-markdown detection across all depths, plan `target` hash, `untrusted_in_diff` context audit).
  - `tests/test_lenses.py`, `tests/test_panel.py`, `tests/test_verdicts.py` — unit & integration tests (fakeredis + temp git repos).
- **Modified:**
  - `pyproject.toml` — bundle `prompts/lenses/*.md`.
  - `src/swarm/config.py` — `DEFAULT_PANEL_VENDOR_PENALTY`, `panel_vendor_penalty`, `is_readonly_role()`, `has_tools()`, `check_seat()` bool checks for `tools`/`writes`, `vendor_dock()` pool-aware `panel_vendors` docking, `needs_tools` filtering in `eligible()` / `candidates()` / `local_candidates()` / `choose()` / `choose_local()`.
  - `src/swarm/local.py` — thread `needs_tools` into `pick_only()`.
  - `src/swarm/spawn.py` — `RoomLoad.panel_vendors`, pre-pick respawn inheritance from Redis, `--lens`, `--no-snapshot`, `--role` default/promotion/writer-rejection (exit `2`), `has_tools` check across cloud & local `pick_auto()`, post-pick atomic `<agent>.lens` write, `failover_pick_and_join()` pre-resolved lens handling.
  - `src/swarm/store.py` — `split_cc()`, `"auto"` in `_OPTIONAL_FIELDS`, `PRIVATE_FIELDS` for `lens_needs_tools`/`no_snapshot`, chunked `collect_verdicts()` with bidirectional hex-prefix matching & archived-room support, carry latest verdicts across `roll_room()` with `cc = fields["to"]`.
  - `src/swarm/worker.py` — append `<agent>.lens` post-template in `system_prompt()` (with `hasattr` test guards), migrate `<agent>.lens` in `_own_state_names()`, pass pre-resolved lens/`needs_tools`/`no_snapshot` in `attempt_failover()`, Claude verifier tool lockdown (`is_readonly_role` + `--disallowedTools Edit Write Bash(gh:*)`), `agy` `--no-snapshot` + unconditional `AGY_ARGV_LIMIT` budget/truncation, `waking`-only `auto_kind()` & `VERDICT:` promotion on `auto_reply` with `auto="1"` loop guard & `split_cc`, updated `role_guide()` with Codex sandbox fallback.
  - `src/swarm/headroom.py` — thread `needs_tools` through `seats_in_band()`, update `headroom --pick` for `--lens`, offline-tolerant `$SWARM_ROOM`, `store.moved_to()`, and `panel_vendors`.
  - `src/swarm/cli.py` — `spawn --role` `default=None`, `--lens`, `--no-snapshot`, `verdicts`, Redis-free `panel-check` & `lenses`, `headroom --pick --lens`, reuse `store.split_cc`, optional `verify` warning on newest track `CHANGES_NEEDED`.
  - `src/swarm/hive.py` — route read-only verifier roles into uncounted `roles` cells in `group_tracks()` (prevents denominator inflation and writerless `ZeroDivisionError`).
  - `src/swarm/board.py` — render lens in `runtime_text()` & `detail_view()` role line, keep `sha`/`status` on `Post`, add `"verdict"` to `KIND_TAGS`.
  - `skills/swarm/SKILL.md`, `skills/rooms/SKILL.md`, `skills/headroom/SKILL.md`, `src/swarm/prompts/worker.md`, `docs/cli.md`, `docs/seats.md`, `docs/board.md`, `docs/architecture.md`, `examples/config.yaml`.

### Key E2E / unit test cases to prove first
1. `test_panel_vendor_spread_across_three_verifiers`: spawning 3 verifiers on one track (or plan with no track) spreads across distinct vendors without double-docking same-pool `spread_penalty`, while still docking the writer's vendor.
2. `test_spawn_lens_without_explicit_role_defaults_to_verifier_and_rejects_writer_role`: `--lens pentester` without `--role` selects `verifier` (even with no `config.yaml`!); `--role worker --lens grounder` exits `2`; `--role verifier-lite --lens pentester` promotes to `verifier`.
3. `test_manual_respawn_preserves_verifier_role_lens_and_needs_tools`: respawning a crashed `pentester` via `swarm spawn --room R --as v1` without `--role`/`--lens` keeps `role="verifier"`, `needs_tools=True`, Claude lockdown, and `<agent>.lens`; failed spawns never clobber existing `<agent>.lens`.
4. `test_lens_loader_rejects_symlinks_dotdot_and_dot_md_builtin_shadowing`: `--lens pentester.md`, `.swarm/lenses/pentester.md`, `..`, and symlinked `.swarm/lenses/leak.md -> ~/.ssh/config` exit `2`, while `~/.config/swarm/lenses/custom.md` and macOS `/tmp/...` paths load cleanly.
5. `test_needs_tools_excludes_toolless_agy_and_rejects_explicit_pin`: `--lens grounder` skips tool-less `agy` across cloud, local (`prefer`/`only`), and `headroom.seats_in_band` prefetch, and exits `2` on `--harness agy`, while allowing `agy` when `writes: true` or `tools: true`.
6. `test_failover_preserves_lens_needs_tools_and_no_snapshot`: blocked `user:custom` or `pentester` failing over keeps `<agent>.lens` (without re-resolving `user:` label), cannot land on tool-less `agy`, and keeps `no_snapshot`.
7. `test_agy_verdict_changes_needed_delivers_cc_to_coordinator_and_prevents_peer_ping_pong`: `CHANGES_NEEDED` merges `self.coordinator` into `to` + `cc`, ignores held `fyi`/`cc` senders, stamps `auto="1"`, and prevents two auto-verifiers from looping `kind="verdict"`.
8. `test_codex_sandboxed_auto_reply_promotes_verdict_without_codex_rule`: `codex` verifier with `posted_since=False` receives the `VERDICT:` fallback in `role_guide()` and promotes trailing `VERDICT: PASS <sha>` to `kind="verdict"`.
9. `test_verdict_parser_rejects_fenced_blocks_and_trailing_dot`: quoted `VERDICT:` inside ```` ``` ```` does not promote, and `VERDICT: PASS abc1234.` rejects trailing punctuation.
10. `test_crashed_gone_verifier_keeps_verdicts_pending`: expired presence on a non-retired `pentester` renders `GONE` and exits `10` (never `0`); explicit `swarm stop` removes it from quorum; `--archive AID` still shows retired verifiers' verdicts.
11. `test_verdicts_multi_round_sha1_to_sha2_and_bidirectional_prefix_match`: `CHANGES_NEEDED` on `sha1` followed by `PASS` on `sha2` (mixing 7-char and 40-char SHAs across seats) exits `0` both with `--sha` and without `--sha`.
12. `test_room_roll_migrates_lens_file_and_preserves_verdicts_without_waking_replay`: `swarm room roll` migrates `<agent>.lens`, preserves latest superseded verdicts with `cc=to`, and does not wake post-roll `--replay` joiners.
13. `test_hive_track_counts_exclude_panel_verifiers_and_writerless_tracks`: 1 verified worker + 3 active verifiers on `--track T` renders `1/1` done, and a review-only panel on `--track PR-42` (0 writers) renders cleanly without `ZeroDivisionError`.
14. `test_security_grep_catches_deleted_guards_docs_scripts_and_nested_agent_markdown`: diff deleting `O_NOFOLLOW`, adding `docs/conf.py`, or editing `sub/CLAUDE.md` / `.gemini/x.md` sets `docs_only=False`, `security_grep=True`, and `untrusted_in_diff=True`; docs-only README adding `curl | sh` requires `pentester`; `panel-check` and `lenses` run with Redis stopped.
15. `test_claude_verifier_strips_write_and_gh_tools`: `claude_seat` for `verifier`/`verifier-lite` (with or without `config.yaml`) strips `Edit`, `Write`, `Bash(gh:*)` (space/comma/equals forms) and passes `--disallowedTools`.
16. `test_agy_budget_trims_below_argv_limit_without_dropping_wake`: oversized waking posts + lens + snapshot truncate cleanly below `AGY_ARGV_LIMIT` (`120_000` bytes) in both writable and read-only `agy_seat()` without raising `ValueError`.
