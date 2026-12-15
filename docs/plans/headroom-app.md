# Move the Headroom menu bar app into thebees, display only

Status: draft rev 4 (2026-12-15). Sam approved the direction: "you could move headroom into thebees", "swift should only be for the display portion of the app. logic can stay in py".

## Goal

One quota implementation. `thebees`' Python meters (`src/thebees/headroom.py`, `src/thebees/usage_live.py`, `src/thebees/config.py`) are the only code that reads Claude, Codex, and agy quotas, applies reserve and block rules, scores seats, groups accounts, picks the best account and per-vendor representatives, and caches readings. The Swift menu bar app draws what `thebees headroom --cloud-only --json` returns and holds zero parsing, collecting, grouping, sorting, or scoring logic.

Why: the same `/usage` format change broke both parsers on 2026-12-15 (thebees PR #85, headroom PR #5), and the agy empty-reset bug existed in one parser but not the other (thebees PR #86).

## Shape

```
thebees/
├── src/thebees/config.py                   ~ reserve_pct validation, SCORE_WORDS += "reserved", clean_scores msg,
│                                             seat_rank/model_rank RESERVED sentinel, hard exclusion in candidates()
├── src/thebees/headroom.py                 ~ meter_key(), reserve-first spendable-slice score(), --cloud-only, --refresh,
│                                             schema: 1 envelope (now, best, vendors[], accounts[], WINDOW_KEYS with resets_at),
│                                             run_command() accepts "reserved"
├── src/thebees/cli.py                      ~ headroom flags: --cloud-only, --refresh
├── skills/headroom/SKILL.md                ~ document reserve_pct, "reserved" score word, --cloud-only, --refresh
├── docs/seats.md, docs/setup.md            ~ document reserve_pct, "reserved" score word, Headroom app config
├── examples/picker.py, examples/config.yaml~ document "reserved" score word and reserve_pct option
├── codemaps/routing.md, codemaps/cli.md    ~ update for --cloud-only, --refresh, reserve_pct, schema: 1 contract
├── tests/fixtures/headroom-readings.json   + deterministic golden envelope, verified by both Python and Swift tests
├── tests/test_headroom_contract.py         + E2E + contract regeneration/diff + reserve/choose/cloud-only/busy tests
├── apps/headroom-mac/                      + copied from STRML/headroom origin/main (f47bfd3); history stays in archive
│   ├── Sources/HeadroomCore/               ~ JSON models, ThebeesClient, SpeedEnvironment, trimmed HeadroomModel/Prefs
│   ├── Sources/Headroom/                   ~ views & menu bar icon draw decoded HeadroomSnapshot directly
│   └── Tests/HeadroomCoreTests/            ~ golden fixture decode, ThebeesClient failure matrix, model coalescing, speed
└── .github/workflows/headroom-mac.yml      + macOS swift test job, path-filtered to app + contract files
STRML/headroom                              - archived later with README pointer (needs Sam's OK before archiving)
```

Plain copy (no `git subtree`): `STRML/headroom` has 7 commits and `thebees` squash-merges PRs, which drops subtree parent ancestry anyway. Copy from `STRML/headroom` `origin/main` (`f47bfd3`, not the diverged local checkout), cite `STRML/headroom@f47bfd3` in the commit message, and keep full history in the archived repo.

## Contract: `thebees headroom --cloud-only [--refresh] --json`

### CLI flags

- `--cloud-only`: skips Redis connection (`connect_if_local`) and `local.status()` / `probe_all` (up to 30 s per local endpoint). Guarantees an unresponsive local server cannot time out the app.
- `--refresh`: forces a live refresh of cloud seats (same flock and deduplication as `headroom refresh`), then prints the exact same `schema: 1` JSON envelope (with `busy: true` on any account whose flock was held by another process). One subprocess, one decoder. (`thebees headroom refresh --json` stays backwards-compatible for existing callers.)

### Top-level JSON envelope

Existing keys (`daily_pct`, `floor_pct`, `refresh_minutes`, `seats`) stay intact for existing consumers (`--scores`, `picker`, scripts). **Swift does not decode `seats`** (its `Codable` envelope ignores `seats`, so polymorphic `seats[name].score` never touches Swift's decoder). Additions:

| Key | Type | Meaning |
|---|---|---|
| `schema` | `int` | Starts at `1`. Additive keys never bump `schema`; removing/renaming keys or changing types bumps it. Missing `schema` (or old CLI exit 2 rejecting `--cloud-only`/`--refresh`) -> app shows "Update thebees". `schema > 1` -> app shows "Update Headroom". Neither partially decodes. |
| `now` | `float` | Unix epoch seconds from a single injected `now` in `readings(cfg, r, now=now, cloud_only=...)`. Used for deterministic golden fixtures, client-side countdown/age math, and `busy` cache-advancement checks. |
| `best` | `string \| null` | `accounts[].id` of the single recommended account, or `null` if none is ready. Picked in Python: highest `score` among accounts with `state == "ok"` and `blocked == false`; ties break by `accounts` order. |
| `vendors` | `[VendorSummary]` | Ordered array `[{vendor, account_id}]` in vendor first-appearance order, pre-selecting each vendor's representative for the default `vendorRings` menu bar icon: `best` if in that vendor, else highest-scoring ready unblocked account in that vendor, else lowest-used account (by 7d else 5h), else first account in that vendor. |
| `accounts` | `[Account]` | Ordered array of metered cloud accounts, grouped contiguously by vendor first-appearance order in `cfg["seats"]`, then config order within each vendor. Excludes local seats and seats with `meter == null` (never string-sniffing `"no meter configured"`). **Includes failed metered accounts** (`state: "failed"`, `windows: []`). |

### Stable account key (`meter_key`)

One helper `headroom.meter_key(cfg, name)` defines `accounts[].id`, `seats[name].account_id`, and (for claude/codex) `refresh_target_key`'s base key. Serialized as `<meter>:<id>` and treated as stable within a given environment (since `HeadroomPreferences.dualSeatIDs` pins it in `UserDefaults`; `claude_account` and `codex_home` fall back to `CLAUDE_CONFIG_DIR`/`CODEX_HOME` when not explicit in config):

- `claude`: `"claude:<claude_account>"` (e.g. `claude:claude`, `claude:claude-rush`)
- `codex`: `"codex:<codex_home>"` with `$HOME` collapsed to `~` (e.g. `codex:~/.codex`, `codex:~/.codex-work`); `refresh_target_key` extends with `tuple(codex_live_cmd)`
- `agy`: `"agy:pool:<pool>:<meter_pool>"` when the seat sets an explicit `pool:` (grouping wrapper seats that share one subscription pool, e.g. `agy` + `agy-worker`), else `"agy:<shlex.join(command)>:<meter_pool>"` (e.g. `agy:agy:Gemini Models`, `agy:env HOME=/tmp/a agy:Gemini Models`). Injective over full argv when unpooled so distinct wrapper commands/envs never merge (matching `agy_cache_paths` at `headroom.py:546`), while explicit `pool:` and identical-command aliases group cleanly. `refresh_target_key` stays `("agy", tuple(command))` so one `agy -p /quota` refreshes all pools for that command.
- `command`: `"command:<seat_name>"`
- `local` or `meter is None`: `None` (excluded from `accounts`)

Using `account_id` on `seats[name]` avoids colliding with the Claude seat config key `seats.<name>.account`.

### `Account` object (`accounts[]`)

| Field | Type | Meaning |
|---|---|---|
| `id` | `string` | Stable `meter_key` (`<meter>:<id>`). |
| `name` | `string` | Display title: lead (first configured) seat name for this account. |
| `subtitle` | `string` | Comma-joined `seats` when `len(seats) > 1` (e.g. `"agy, agy-worker"`), else `""`. |
| `vendor` | `string` | Open string from `config.vendor(cfg, lead_seat)` (`"anthropic"`, `"openai"`, `"google"`, or custom). Decoded in Swift as an open `String`, never a closed enum. |
| `kind` | `string` | Open string (`seat_cfg["kind"]`). |
| `meter` | `string` | Open string (`"claude"`, `"codex"`, `"agy"`, `"command"`). |
| `seats` | `[string]` | Configured seat names sharing this account, in config order. |
| `seat_scores` | `[SeatScore]` | Per-seat `{seat, score, state, reason, weight, reserve_pct, blocked}` so sibling seats with different `weight` or seat-level blocks are never conflated. |
| `windows` | `[Window]` | Shared account windows; every window carries `WINDOW_KEYS = ("length_h", "used", "left_h", "resets_at", "rolled")`. |
| `limits` | `{name: LimitWindow}` | Extra named model limits (e.g. `fable`, `sonnet`); uses the same `WINDOW_KEYS` tuple (fixing `resets_at` dropped in `scored_limits` at `headroom.py:788`) plus `score` (`float \| null`). |
| `state` | `string` | `"ok" \| "throttled" \| "failed" \| "unknown"` (Swift decodes unknown future strings to `.unknown`). |
| `reason` | `string \| null` | Structured reason: `null \| "meter_failed" \| "no_data" \| "reserve" \| "limit" \| "floor"`. Swift renders pills/colors from `state` + `reason` + `blocked`, never by substring-matching `note`. |
| `score` | `float \| null` | Strict numeric score when `state == "ok"`, else `null` (never polymorphic strings in `accounts[]`). When siblings have different weights, equals the max numeric score among unblocked `"ok"` seats in the account (or max across all `"ok"` seats if all are blocked). |
| `reserve_pct` | `float \| null` | Effective account reserve % when active (`> floor_pct`), else `null`. |
| `blocked` | `bool` | Orthogonal to `state`/`reason`. `true` when every seat in this account has an active block mark (`blocks_for(cfg)`). Blocked accounts are excluded from `best`. |
| `busy` | `bool` | `true` when a live refresh hit the refresh flock (`refresh_status == "busy"`) and returned cached data. |
| `rolled` | `bool` | `any(w["rolled"] for w in windows)`. |
| `age_s` | `float \| null` | Seconds since cache/live reading at `now`. |
| `source` | `string \| null` | `"live" \| "session" \| null`. |
| `note` | `string` | Human-readable diagnostic/failure/block text for tooltips and error lines; never parsed for logic. |
| `command` | `string \| null` | Shell-joined interactive CLI command for click-to-copy, derived from the lead seat (`launcher` for `claude`, `CODEX_HOME=... codex` or `codex` for `codex`, `command` for `agy`, `null` for `command` meter). |

### Minimal additive keys on `seats[name]`

Keep `seats[name]` minimal: existing keys plus `account_id` and `resets_at` inside `windows` (`headroom.py:763`) and `limits` (`headroom.py:788`) via one `WINDOW_KEYS` tuple. Do **not** duplicate `state`/`reason`/`reserved`/`blocked`/`reserve_pct`/`busy` onto `seats[name]` (those live in `accounts[]` and `accounts[].seat_scores[]`).

### Reserve policy (`reserve_pct`), state precedence, and hard spawn exclusion

- **Config (`config.py::check_meter`):** optional `seats.<name>.reserve_pct`, finite float in `[0, 100)` (rejects bool, NaN/inf, `< 0`, `>= 100`).
- **Floor precedence (matches Headroom):** when `reserve_pct is None` or `reserve_pct <= floor_pct`, reserve is inactive and ordinary `floor_pct` applies.
- **Account-wide consistency:** `effective_reserve_pct` for any seat is `max(seat.reserve_pct)` across all seats sharing its `meter_key`. A sibling seat on the same subscription cannot spend past the reserve.
- **Named limits exemption:** `reserve_pct` applies only to the seat's primary long window in `score()`, **not** to per-model named `limits` (`scored_limits()` passes `reserve_pct=0.0`).
- **Exact `(state, reason, seat_score)` precedence** (hard reserve evaluated **before** floor and limit checks so overlapping thresholds cannot downgrade a reserved seat to `"throttled"`):
  1. `failed == True` -> `state="failed"`, `reason="meter_failed"`, seat score `"failed"`.
  2. `windows` empty (and not `throttled`/`limit_reached`) -> `state="unknown"`, `reason="no_data"`, seat score `None`.
  3. Longest window (`length_h >= 24`) present and `effective_reserve_pct > floor_pct` and `100.0 - longest["used"] <= effective_reserve_pct` -> `state="throttled"`, `reason="reserve"`, seat score `"reserved"`.
  4. `entry.get("throttled") or entry.get("limit_reached")` -> `state="throttled"`, `reason="limit"`, seat score `"throttled"`.
  5. `min(100.0 - w["used"] for w in windows) < floor_pct` -> `state="throttled"`, `reason="floor"`, seat score `"throttled"`.
  6. Otherwise (`state="ok"`, `reason=None`): if `effective_reserve_pct > floor_pct` and longest window exists, spendable-slice formula (`HeadroomScorer.swift:184-195`): `spendable = 100.0 - effective_reserve_pct`; `raw = (free - effective_reserve_pct) - (daily_pct * spendable / 100.0) / 24.0 * left_h`. Else unchanged: `raw = free - daily_pct / 24.0 * left_h` (or `0.0` if no long window).
- **Hard exclusion across `config.py` and `headroom.py`:**
  - `config.py:683` `SCORE_WORDS = ("throttled", "reserved", "failed")` and `clean_scores()` warning text (`:698`) updated to list `"reserved"`. (`--scores` and `picker:` output may now carry `"reserved"`; documented in `skills/headroom/SKILL.md`, `docs/seats.md`, `examples/picker.py`.)
  - `config.py:704-715` `seat_rank()` handles `"reserved"` explicitly by returning a dedicated `RESERVED` sentinel (never falling through to `float("reserved")` at `:714`).
  - `config.py:751-769` `model_rank()` propagates `RESERVED` if either `seat_rank(name)` or `seat_rank(f"{name}:{limit}")` returns `RESERVED`.
  - `config.py:915-925` `candidates()` checks `if rank is RESERVED: continue` **immediately after `model_rank()` and before `if marks:` (`:920`)**, so a reserved seat never enters `OVERDUE_THROTTLED` and is never restored by sole-candidate fallback (`config.py:1055-1057`). Existing `test_overdue_picker_respects_throttle_until_only_one_seat_remains` for normal `"throttled"` stays green.
  - `headroom.py:712` `run_command()` accepts `"reserved"` alongside `"throttled"`; `score_text()` (`:1117`) prints `"reserved"` as-is.
  - **Custom `picker:` scope (`spawn.py:69-70`):** a custom `picker:` replaces built-in meters, so `reserve_pct` applies only to built-in meters; a custom picker can emit `"reserved"` (on a seat or `seat:limit`) to opt into the same hard exclusion.

## App behavior (`apps/headroom-mac/`)

- **Invocation & GUI environment:**
  - `ThebeesClient` captures the user's login-shell environment via `<SHELL> -l -c` with NUL-delimited sentinel framing (3 s timeout) so `PATH`, `THEBEES_CONFIG`, `THEBEES_STATE_DIR`, `XDG_STATE_HOME`, `CLAUDE_CONFIG_DIR`, and `CODEX_HOME` match the terminal.
  - **Never cache a failed capture:** cache only a *successful* capture for the process lifetime. If capture fails or times out (e.g. slow login startup), use the fallback standard PATH (`~/.local/bin:~/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin`) for that call, show "Using fallback environment" in the footer, and retry capture on the next refresh until it succeeds.
  - Binary resolution: user's `thebeesPath` pref (if non-empty, tilde-expanded), else `thebees` searched on the resolved `PATH`. Both lookup paths pass the resolved environment (with standard dev dirs guaranteed on `PATH`) to `Process`, preventing live meters from failing under launchd's minimal GUI `PATH` and poisoning shared `.live.failed` markers.
  - Commands: normal open/poll runs `thebees headroom --cloud-only --json`; `⌘R` runs `thebees headroom --cloud-only --refresh --json`. Both run off the main thread with a 20 s timeout (terminating the child process on timeout) and decode the last non-empty stdout line.
  - Old-CLI detection: exit code `2` with `unrecognized arguments:` naming `--cloud-only` or `--refresh` maps to `.needsThebeesUpdate` ("Update thebees"), distinct from malformed config / runtime errors; missing `schema` JSON also maps to `.needsThebeesUpdate`; `schema > 1` maps to `.needsAppUpdate` ("Update Headroom").
- **Polling, coalescing, and `busy` freshness proof (`HeadroomModel`):**
  - Keep existing display `RefreshCadence` preference (`On open only / 2 min / 5 min / 15 min`); CLI's `refresh_minutes` TTL-gates live reads (no separate app `staleAfter`).
  - Coalescing: non-forced open/timer refresh joins an already-running refresh instead of canceling it; forced `⌘R` cancels a non-forced refresh and starts a forced one; a second `⌘R` joins an in-flight forced refresh.
  - **`busy` handling (no premature fresh claim):** if `--refresh` returns any account with `busy == true`, record each busy account's baseline timestamp from the **busy response itself**: `busyReadingAt[id] = busyAccount.age_s.map { busyEnvelope.now - $0 }` (or `nil` when `age_s` is `null`), and keep `isStale = true` ("Refresh in progress elsewhere"). Schedule bounded plain re-reads (`thebees headroom --cloud-only --json`) at 3 s and 13 s (clearing `METER_DEADLINE = 12 s` + buffer). Clear the busy/stale banner **only when every previously-busy account advances strictly past its own `busyReadingAt[id]`**: if `busyReadingAt[id]` was non-`nil`, require non-`nil` `newReadingAt > busyReadingAt[id] + 0.01`; if `busyReadingAt[id]` was `nil` (no cache yet), require `newReadingAt != nil` (a still-`nil` reading does not clear). Never compare against an earlier pre-`⌘R` snapshot or a `refreshStartedAt` slack window, and never clear merely because `busy == false` on a plain read. If still unadvanced after the 13 s checkpoint, stay visibly marked stale ("Refresh in progress elsewhere — showing cached data").
- **Rendering & preferences:**
  - Renders `accounts` in exact Python order (drawing a subtle divider whenever `vendor` changes; since Python groups contiguously by vendor, each vendor appears once). Default `vendorRings` icon reads `envelope.vendors` directly — zero grouping, sorting, or argmax in Swift.
  - Uses `envelope.best` for header recommendation, star pill, and `⌘C` / Enter default; row click copies `account.command` (no-op when `null`).
  - Settings keeps Display prefs (icon mode, dual-slot pins keyed by stable `account.id`, titles, used/remaining, semantic colors, refresh cadence, launch at login), adds a `thebees` binary path override field, and replaces "Edit JSON…" + the Subscriptions tab with "Open thebees config…" (opens `$THEBEES_CONFIG` or `~/.config/thebees/config.yaml`, hinting `thebees init` when absent).
  - Speed section (`search-sessions`) is unchanged.

### Explicit file split & removals

- **Deleted files:** `Sources/HeadroomCore/{QuotaParsers,HeadroomScorer,HeadroomConfig}.swift` and `Tests/HeadroomCoreTests/{QuotaParsersTests,HeadroomScorerTests,HeadroomConfigTests}.swift`.
- **Retained & narrowed:**
  - `QuotaEnvironment.swift` -> extract a new `SpeedEnvironment` protocol (`collectSpeed`, `isSpeedToolAvailable`) implemented by `NativeSpeedEnvironment` (and a stub for `--demo`/tests); delete `NativeQuotaEnvironment` quota collectors, auto-discovery, and `DemoQuotaEnvironment` (replace `--demo` with a static decoded `HeadroomSnapshot` loaded from a bundled sample JSON); add `ThebeesClient`.
  - `UsageModels.swift` -> pure `Codable` models for `schema: 1` (`HeadroomEnvelope`, `VendorSummary`, `AccountReading`, `SeatScoreSummary`, `QuotaWindow`, `AccountState`, `ThrottleReason`, `HeadroomSnapshot`); ignores `seats` key; drops `isAuxiliaryPool`, `rankTier`, `inlineNote`, `detailNote`, `.deferred`, `limitReached`, `extraLabel`, and closed 3-case `VendorKind` decode (replaced by open `vendor: String` with display helpers).
  - `HeadroomModel.swift` -> drops `config`, `allReadings`, `managedSubscriptions`, and `setAutoDiscover`/`setSubscriptionEnabled`/`addSubscription`/`removeSubscription`.
  - `SpeedModels.swift`, `SpeedSectionView.swift`, `SpeedModelsTests.swift` -> unchanged.
  - `HeadroomModelTests.swift` -> rewritten for `ThebeesClient`, coalescing/`busy` freshness proof, and golden fixture decode.
- **Removed Headroom-only features (explicitly not ported to Swift):** auto-discovery of `~/.claude-*`/`~/.codex-*`/`agy-*` directories, `~/.config/headroom/config.json`, `deferWhileUsable` (`.deferred`), `vendorBonus`, per-seat `bonus`, `label`/`subtitle` overrides, `hidden`/`disabled` seat lists. Migration from auto-discovered profiles + `weeklyReservePct` to `~/.config/thebees/config.yaml` (`thebees init`, `seats.<name>.account`, `seats.<name>.reserve_pct`) is documented in `apps/headroom-mac/README.md`.

## Failure matrix

| # | Failure | Expected behavior | Test |
|---|---|---|---|
| 1 | `thebees` not found (missing `thebeesPath` or absent from login `PATH`) | Header shows "thebees not found" with Settings pointer; no crash | Swift: `ThebeesClient` with missing binary returns `.notFound` |
| 2 | GUI env differs from terminal (`PATH=/usr/bin:/bin`, explicit `thebeesPath`) or login-shell capture times out on first launch | Resolved `PATH` and `THEBEES_*` env passed on both lookup paths; failed env capture uses fallback PATH with footer notice and retries on next refresh (never cached permanently) | Swift: fake `thebees` at explicit path runs helper only on augmented `PATH` + echoes `THEBEES_CONFIG`; second test fails first env capture and verifies recovery on next refresh |
| 3 | CLI slower than 20 s (live reads) | Process terminated; last good snapshot stays on screen marked stale | Swift: fake CLI that sleeps past timeout |
| 4 | Unresponsive local inference server (up to 30 s `probe_timeout`) | `--cloud-only` skips Redis and `local.status()`; returns immediately with cloud accounts | Python E2E: `--cloud-only --json` with hanging local probe endpoint |
| 5 | CLI exits non-zero (e.g. malformed `config.yaml`) or prints non-JSON | Error banner shows first stderr line; last good snapshot kept (distinct from old-CLI flag rejection) | Python E2E (malformed YAML `SystemExit`) + Swift fake CLI exit 1/2 config error & non-JSON |
| 6 | CLI/app skew (old CLI rejecting `--cloud-only`/`--refresh` with exit 2, JSON missing `schema`, or `schema > 1`) | Exit-2 unrecognized flag or missing `schema` -> "Update thebees"; `schema: 99` -> "Update Headroom"; no partial decode | Swift: fake CLI exit 2 with `unrecognized arguments: --cloud-only`, fixture without `schema`, fixture with `schema: 99` |
| 7 | `⌘R` collides with worker refresh flock (`busy`) on a still-valid cache (including a cache updated between the prior poll and `⌘R`, or missing cache), or concurrent open/timer | Coalesced tasks don't cancel `⌘R`; `busy: true` records `busyReadingAt` from the busy response itself and clears only when `newReadingAt > busyReadingAt + 0.01` (or `nil -> non-nil` for missing data) within the 13 s bound; otherwise stays marked stale | Python E2E (new concurrent flock `busy` test) + Swift fake CLI tests covering both timelines (intervening cache write `400 -> 940 -> 940 -> 1005`, missing-cache `nil -> nil -> 1005`, and timeout-to-stale) |
| 8 | Redis down | `thebees headroom --json` and `--cloud-only --json` both succeed for cloud seats | Python E2E (new test with unreachable `THEBEES_REDIS_URL`) |
| 9 | No `config.yaml` (defaults-only first run / upgrade) | Succeeds with `DEFAULT_SEATS` (`claude`, `codex`, `agy`; `omp`/`cmd` omitted via `meter == null`); empty/unknown state points to `thebees init` | Python E2E (missing config file) + Swift defaults-only fixture test |
| 10 | Meter failed for one seat (`failed: true, windows: []`) | Failed metered account still appears in `accounts[]` with `state: "failed"` and `note`; healthy rows draw normally; unmetered seats absent | Golden fixture + Python & Swift assertions |
| 11 | Seat at/under `reserve_pct` (overlapping short-window `< floor_pct`, sole overdue block mark, sibling seat on same account, limit-qualified model, custom picker `"reserved"`) | Hard reserve evaluated before floor/limit -> `"reserved"` score; `seat_rank`/`model_rank` return `RESERVED` sentinel (no `float()` crash); `candidates()` skips before `if marks:`; sibling inherits max `reserve_pct`; `limits` unaffected; `reserve_pct <= floor_pct` ignored | Python E2E covering all five cases + golden fixture |
| 12 | Multiple seats share one account with different weights (`agy` 1.0, `agy-worker` 0.5), distinct `agy` wrapper commands (`env HOME=/tmp/a agy` vs `env HOME=/tmp/b agy`), or blocked seats | Identical-command aliases share one `accounts[]` row with `seats` + `seat_scores`; distinct `agy` argv wrappers stay separate accounts; lead seat `command` copied; blocked account excluded from `best`; `vendors[]` picks representative per vendor | Python E2E + golden fixture + Swift assertions |
| 13 | Window with a past reset | Rolled window (`used: 0`, next `resets_at`, `rolled: true`) in both `windows` and `limits` | Python E2E + golden fixture |
| 14 | Golden JSON drifts from `thebees` output | Python test regenerates with fixed `now` and diffs `tests/fixtures/headroom-readings.json`; Swift test decodes that exact file; macOS CI triggers on fixture + `headroom.py` + `config.py` + app + workflow | Contract tests on both sides + `.github/workflows/headroom-mac.yml` path filter |

## Steps

1. **Track A (`thebees` Python contract + docs):** implement `reserve_pct` validation + `RESERVED` sentinel/hard exclusion in `config.py`, `meter_key()` (with full-argv `agy` key), reserve-first spendable-slice `score()`, `WINDOW_KEYS` (`resets_at` in `summarize` + `scored_limits`), `--cloud-only`, `--refresh`, `schema: 1` envelope (`now`, `best`, `vendors[]`, vendor-grouped `accounts[]`), red E2E tests for failure rows 4, 5, 7-14, deterministic golden fixture `tests/fixtures/headroom-readings.json`, and doc/skill/codemap updates (`skills/headroom/SKILL.md`, `docs/seats.md`, `docs/setup.md`, `examples/picker.py`, `examples/config.yaml`, `codemaps/routing.md`, `codemaps/cli.md`).
2. **Import app files:** copy tracked files from `STRML/headroom` `origin/main` (`f47bfd3`) into `apps/headroom-mac/` on the feature branch.
3. **Track B (Swift display-only app + macOS CI):** implement `ThebeesClient` (retryable login-shell env capture, exit-2 old-CLI detection, 20 s timeout), `schema: 1` `UsageModels` (ignoring `seats`), `SpeedEnvironment`, trimmed `HeadroomModel` (coalescing + timestamp-verified `busy` re-read) and `SettingsSheetView`, switch views & `MenuBarIconRenderer` (`vendors[]`) to decoded `HeadroomSnapshot`, delete Swift logic/tests, add `HeadroomModelTests` + golden contract test + `apps/headroom-mac/README.md` migration notes + `.github/workflows/headroom-mac.yml`.
4. **Verify & ship:** run Python suite + `swift test` + cold `thebees` diff verification panel + review gate (`omp-review.sh` / `codex-review.sh`), install via `apps/headroom-mac/scripts/install.sh`, verify menu bar matches `thebees headroom --cloud-only` seat-for-seat under the same login env on this Mac, open PR and merge.
5. **Archive `STRML/headroom`:** update its README to point to `STRML/thebees/apps/headroom-mac` and archive (explicitly ask Sam before executing).

## Out of scope

Local (`omp-studio`) slot rows in the menu bar app; Linux display.
