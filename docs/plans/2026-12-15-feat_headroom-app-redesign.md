# Headroom-in-thebees Redesign & Failure Matrix (Rounds 1–4 Consolidation)

Consolidates every blocking finding across review-gate rounds 1–4 on `feat/headroom-app`, groups them by root mistake, specifies the invariant that rules each group out, and documents the final contract and failure matrix before Round 5 verification.

## Blocking Findings by Root Mistake (Rounds 1–4)

### Group 1 — Secret-bearing commands & raw identifiers crossing the display/persistence boundary
- **R1 [P0]** Quota reports export inline launcher credentials (`accounts[].command`, raw `agy:` IDs, UserDefaults pins).
- **R2 [P0]** Single-word launchers with embedded flags (`["/opt/bin/claude-work --token=DEMO"]`) and legacy `agy:cmd-quota --token DEMO:...` pins bypassed display/pin checks.
- **R3 [P0]** Tab-delimited flags (`/opt/bin/claude-work\t--token DEMO`) and legacy `agy:pool-quota\t--token DEMO:...` pins bypassed space-only checks.
- **R1 [P1]** Distinct agy accounts could collide on `:` delimiter or `pool:` prefix.
- **R3 [P1]** Producer (`pool-team=prod`) and consumer (`=` rejected in pool namespace) disagreed on valid `agy:` IDs.
- **R4 [P1]** Switching `pool-` / `invalid-` to hashed IDs discarded previously persisted valid pins (`agy:pool-agy:Gemini Models`) and could retain orphaned custom titles.

**Design rule:**
1. **Single closed grammar for `agy:` IDs:** Python emits `agy:default:<meter>` or 12-hex SHA-1 digests (`agy:cmd-<12hex>:<meter>`, `agy:pool-<12hex>:<meter>`, `agy:invalid-<12hex>:<meter>`). Swift `HeadroomEnvelope.isSafeAgyAccountID` accepts only that exact grammar. Zero raw user words or commands ever appear in `agy:` IDs.
2. **Strict display-command allowlist on both sides:** Python `interactive_command` and Swift `HeadroomEnvelope.isSafeCommand` accept only exact profile-selector forms (`env -u CLAUDE_CONFIG_DIR claude`, `CLAUDE_CONFIG_DIR=... claude`, `env -u CODEX_HOME codex`, `CODEX_HOME=... codex`) or a single wrapper word with zero ASCII control chars (`< 0x20`, `0x7F`), no leading `-`, no `<whitespace>-`, and no `=` in the basename or before `/`.
3. **Deterministic pin migration & paired title cleanup:** `HeadroomPreferences.normalizeAccountPin` accepts current safe pins verbatim, deterministically migrates safe legacy `agy:pool-<encoded>:<meter>` / `agy:invalid-<encoded>:<meter>` pins (single-pass `%3A`/`%25` unescape -> `SHA1("<kind>\0<raw>")[:12]`, matching Python byte-for-byte) while keeping their titles, and rejects unsafe legacy pins (clearing both the pin and its paired `dualSeatTitles[slot]`).

### Group 2 — Partial/optional schema-1 fallbacks masking CLI skew & misdiagnosing state
- **R1 [P1]** Failed forced meter refresh dropped `status: failed` at the envelope boundary.
- **R2 [P1]** Older schema-1 CLI omitting `refresh_failed` looked fresh instead of stale.
- **R1 [P1]** First-run output (default `claude`/`codex` unknown + `agy` failed) said "throttled" instead of `thebees init`.
- **R2 [P1]** / **R3 [P1]** Inferring `needsSetup` from empty/unknown/failed meter states misdiagnosed configured failing accounts as first run.
- **R4 [P1]** Optional `configuredFlag ?? true` fallback caused an older schema-1 CLI without `configured` to misdiagnose first run as "Meter failed".
- **R2 [P1]** / **R3 [P1]** Clipped `age_s` (and `readingAt ?? now - age_s` fallback) allowed a busy account whose cache mtime was slightly ahead of `now` to falsely appear advanced on a subsequent read.

**Design rule:**
1. **Fail closed on missing contract fields:** `HeadroomEnvelope.decode` requires `schema == 1`, explicit `configured: Bool`, unclipped `reading_at` whenever `age_s != nil` (on both account and `seat_scores`), and safe IDs/commands. Any older or incomplete CLI fails closed with `.needsThebeesUpdate` instead of guessing.
2. **Explicit setup & refresh-failure signals:** Python emits `"configured": os.path.exists(resolved_config)`, `"refresh_failed": bool`, and unclipped `"reading_at": float | None` (read via single-fd `os.fstat`). Swift computes `needsSetup = !configured && !accounts.isEmpty && accounts.allSatisfy { $0.windows.isEmpty }` and compares busy freshness strictly on unclipped `readingAt` with zero `ageSeconds` fallback.

### Group 3 — Busy refresh state machine, cancellation, and stale recommendation gating
- **R1 [P1]** Busy freshness baselines dropped on omitted accounts, unchanged second `⌘R`, or failed retry.
- **R1 [P1]** Disabled refresh button blocked `⌘R` from preempting an ordinary refresh.
- **R1 [P1]** / **R2 [P1]** Cancelling the CLI only killed Python (or failed under a `SIG_IGN` TERM wrapper), orphaning meter child sessions.
- **R2 [P1]** / **R3 [P1]** Busy recheck coalescing (`read == lastTask`) could join a slow read (or panel-open refresh) taken before a lock cleared and skip the required post-checkpoint read.
- **R1 [P1]** / **R2 [P1]** Timed-out/stale snapshots still lit the green `Best` chip, froze age at "just now", and let `⌘C`/Return copy an exhausted recommendation.

**Design rule:**
1. **Per-seat monotonic freshness baselines:** `HeadroomModel` records each busy/failed seat's unclipped `readingAt`, never lowers a baseline, clears only when every tracked seat advances past its baseline, and checks `preExisting != nil && read == preExisting` on the final checkpoint so joining any earlier read always queues one fresh post-checkpoint read.
2. **Active-best gating:** `activeBestAccount` returns `nil` whenever `isStale` or `lastError != nil`, suppressing both the Best chip and `⌘C`/Return copy while showing a live-ageing stale badge.
3. **Process-group + child-session cleanup:** `ProcessRunner` spawns in a process group and escalates `SIGTERM` -> `SIGKILL` to `-pgid`; Python resets `SIGTERM` from `SIG_IGN` when installing its signal cleanup handler so meter sessions always die cleanly on cancel/timeout.

### Group 4 — Single source of truth across Python CLI and Swift app
- **R1 [P1]** Automatic routing (`scores()`) could pick a sibling after the same account hit reserve.
- **R1 [P1]** / **R2 [P1]** Settings resolved config independently (or `envelope()` re-resolved `config_path` after load), risking opening a different file.
- **R1 [P1]** / **R2 [P1]** Copied launch commands diverged from meter launch semantics (default env-unset, borrowed multi-word `env` wrappers).
- **R1 [P1]** Invalid `agy` command escaped `read_safely()` and aborted the whole report.
- **R1 [P1]** Login-shell capture accepted nonzero exit / substring sentinel truncation.
- **R1 [P1]** `--screenshot` and `make-icon.swift` swallowed write/`iconutil` failures and exited 0.

**Design rule:**
1. Account-wide reserve enforcement happens once inside `headroom.py` (`read_shared()` + `config.choose()` hard `"reserved"` exclusion) for both `--pick`/`scores()` and `--json`.
2. `cfg_path = os.path.realpath(thebees_config.config_path())` is pinned once before `config.load()` and emitted in `config_path` + `configured`.
3. `interactive_command` shares the exact launcher/wrapper normalization (`is_plain_env_wrapper`, explicit `env -u` for default profiles) used by `usage_live.py`.
4. Invalid `agy` commands stay isolated inside the account row (`invalid-<12hex>`, `state: failed`) without aborting sibling meters.
5. Login-shell capture requires exit 0, NUL-delimited sentinel records, non-truncated output, and replaces (rather than merges over) inherited env so unsets take effect.
6. Artifact commands (`--screenshot`, `make-icon.swift`) propagate non-zero exit codes on any failure.

## Failure Matrix

| Scenario | Producer (`thebees`) | Consumer (`Headroom.app`) | Verified By |
|---|---|---|---|
| Secret/flag/tab in launcher or agy wrapper | Rejected by `_is_safe_wrapper_word` (`command: null`); `agy:` ID is 12-hex SHA-1 | `isSafeCommand` / `isSafeAgyAccountID` fail closed with `.needsThebeesUpdate` | `test_headroom_contract.py`, `rejectsLegacyUnsafePayloadAndSanitizesPins` |
| Legacy valid `agy:pool-<name>` / `agy:invalid-<seat>` pin in UserDefaults | Emits `agy:pool-<12hex>:<meter>` / `agy:invalid-<12hex>:<meter>` | Deterministically migrated to matching 12-hex SHA-1; custom title preserved; idempotent on save | `rejectsLegacyUnsafePayloadAndSanitizesPins` |
| Unsafe legacy pin (`\t--token`, raw cmd) in UserDefaults | Never emitted | Dropped to `""` and paired `dualSeatTitles[slot]` cleared | `rejectsLegacyUnsafePayloadAndSanitizesPins` |
| Older/incomplete CLI missing `configured` or `reading_at` | Always emits `configured` and unclipped `reading_at` | Fails closed with `.needsThebeesUpdate` (no `configuredFlag ?? true` or clipped-age fallback) | `defaultsOnly`, `rejectsLegacyUnsafePayloadAndSanitizesPins` |
| First run (no config file, default agy failed, claude/codex unknown) | Emits `configured: false` | `needsSetup == true`; header directs user to `thebees init` | `defaultsOnly`, `test_without_a_config` |
| Configured setup with failing / empty meters | Emits `configured: true` | `needsSetup == false`; header distinguishes all-failed, partial-failed, or no-readings | `defaultsOnly`, `failedForcedRefreshWithoutCacheIsNotStale` |
| Busy account joined by panel-open or slow recheck | Emits `busy: true`, unclipped `reading_at` | `preExisting != nil && read == preExisting` queues one fresh post-checkpoint read; clears only on strictly newer `readingAt` | `slowRecheckDoesNotDelayGiveUp`, `unclippedReadingAtPreventsFalseAdvance`, `pooledSiblingUnlockWithoutWriteStaysStale` |
| Timed-out / failed refresh with retained snapshot | Exits/times out or sets `refresh_failed: true` | `activeBestAccount == nil`, `⌘C`/Return copy blocked, stale badge + live ageing shown | `timeoutKeepsLastGoodSnapshotMarkedStale`, `staleSnapshotSuppressesBestCopy` |
| Cancel/timeout through `SIG_IGN` TERM wrapper | Resets `SIGTERM` handler and reaps child meter sessions | `ProcessRunner` signals `-pgid` (`SIGTERM` -> `SIGKILL`) | `processGroupKillReapsTermIgnoringGrandchild`, `test_usage_live.py` |
