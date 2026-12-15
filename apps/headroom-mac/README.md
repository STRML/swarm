<div align="center">

<img src="docs/icon.png" width="128" alt="Headroom icon">

# Headroom

**A tiny macOS menu bar app that tracks 5-hour and 7-day usage across Claude Code, Codex, and Antigravity - and tells you which subscription to spend next.**

![macOS 14+](https://img.shields.io/badge/macOS-14%2B-111?style=for-the-badge&logo=apple)
![Swift 6](https://img.shields.io/badge/Swift-6-f05138?style=for-the-badge&logo=swift&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/deps-0-2ea44f?style=for-the-badge)

<img src="docs/screenshot.png" width="580" alt="Headroom compact matrix panel with ring gauges, colored menu bar rings, and inline model speed telemetry">

</div>

## Why

Usage monitors usually do one of two annoying things: jam wide segmented progress bars into the menu bar until they clip behind the notch, or open a tall stack of horizontal bars for one account at a time.

```
 other monitors                              Headroom
 ──────────────                              ────────
 menu bar: 5h ■■■■■■■□□□ 69% · 2h (clips)    menu bar: 3 tiny colored rings (~44 pt)
 popup:    one account, giant progress bars  panel:    all seats aligned in one matrix
 math:     raw % only                        math:     projected waste-at-reset score
 auth:     Keychain nags / cookie scraping   auth:     local caches + zero-token CLI reads
```

Headroom scores each subscription by how much of its 7-day window will go unused at reset (`free% - dailyPace * daysLeft`), gated by its 5-hour window. The seat with the most to lose wins, so an expiring plan gets spent and a freshly reset plan is spared.

## What you get

| | |
|---|---|
| **Compact matrix** | Aligned `SUBSCRIPTION`, `5-HOUR`, `7-DAY`, and `HEADROOM` columns with thin ring gauges (`% used`) and reset countdowns. Inactive 5-hour windows collapse to `—`. |
| **Always-on menu bar modes** | Pick **Vendor Rings** (default, ~44 pt), **2x2 Micro Rings** (16 pt single-icon footprint), **Single Concentric** (Wi-Fi width), or **Ring + Best %**, in semantic colors (green/blue/amber/red) or macOS monochrome template. |
| **Multi-account discovery** | Auto-discovers `~/.claude` and `~/.claude-*` profiles, `~/.codex`, and `agy` / `~/.agy-*` profiles. |
| **Zero Keychain prompts** | Reads passive local caches first (`~/.cache/claude/statusline/*.json`, `~/.codex/sessions/**/*.jsonl`, `~/.cache/claude/agy*-quota.tsv`) and falls back to zero-token CLI reads (`claude -p /usage`, `codex app-server`, `agy -p /quota`) when stale or on `⌘R`. |
| **Model speed (optional)** | When [`search-sessions`](https://github.com/STRML/search-sessions) is installed, shows per-model decode rate (`t/s`), `vs prev` delta, TTFT, and 14-day sparklines below the quota matrix. Expands to all models with sorting and per-day drill-downs on click. |
| **Click or press Return to copy** | Clicking any row (or pressing `⌘C` for the top pick) copies that seat's launch command to the clipboard. |
| **Keyboard** | `↑` / `↓` move between seats, `Return` copies the focused seat, `⌘C` copies the best seat, `⌘R` refreshes live, `Esc` closes. |

## Model speed (optional, via `search-sessions`)

If [`search-sessions`](https://github.com/STRML/search-sessions) is in `~/.cargo/bin`, `~/.local/bin`, `/opt/homebrew/bin`, or `/usr/local/bin`, Headroom adds a **Model Speed** section under the quota matrix. When `search-sessions` is not installed (or has no speed samples), nothing changes.

| Behavior | Detail |
|---|---|
| Default view | Picks the top 6 models by step count and orders them fastest-first so low-sample outliers do not crowd out your daily drivers. |
| Expand & drill-down | Click `All N ▾` to see every model sorted by `Speed`, `Steps`, `Model`, or `TTFT`. Click any row for its last 7 active days (`R²` / `exact`, E2E ≥2k, TTFT, steps) and context-length TTFT buckets. |
| Refresh cadence | Paints cached telemetry via `search-sessions speed --no-sync --json` (~100 ms), then runs an incremental scan in the background on a 5-minute TTL (or on `⌘R`) without blocking quota reads. |

## Config: subscriptions and policy (optional)

Headroom auto-discovers `~/.claude*`, `~/.codex`, and `agy`/`~/.agy-*` out of the box. You can add, hide, or remove subscriptions right inside **Settings → Subscriptions**, or edit `~/.config/headroom/config.json` directly:

```json
{
  "autoDiscover": true,
  "disabled": ["agy-claude"],
  "subscriptions": [
    {
      "id": "claude-work",
      "vendor": "claude",
      "configDir": "~/.claude-work",
      "subtitle": "Work"
    },
    {
      "id": "codex-work",
      "vendor": "codex",
      "configDir": "~/.codex-work",
      "subtitle": "Work Pro"
    }
  ],
  "dailyPacePct": 14,
  "floorPct": 5,
  "staleAfterSeconds": 600,
  "vendorBonus": {
    "antigravity": 15
  },
  "seats": {
    "claude": {
      "subtitle": "Personal",
      "deferWhileUsable": "claude-pro"
    },
    "claude-team": {
      "subtitle": "Team · 80% res",
      "weight": 0.5,
      "weeklyReservePct": 80
    }
  }
}
```

- `autoDiscover`: set to `false` to track only the explicit `subscriptions` list.
- `disabled`: seat IDs to hide and skip live CLI refreshes for.
- `subscriptions`: add custom Claude (`CLAUDE_CONFIG_DIR`), Codex (`CODEX_HOME`), or Antigravity profiles (optional `label`, `subtitle`, `configDir`, `binary`, `command`, `enabled`).
- `weeklyReservePct`: keeps at least that much of a seat's 7-day window open (useful for shared team accounts) and scores only the spendable slice above it.
- `deferWhileUsable`: holds a seat back while another seat still has headroom.
- `weight`: scales a seat's score (e.g. `0.5` for a shared plan).
- `vendorBonus`: adds a preference offset to unthrottled primary seats of a vendor.

## Build from source

Requires macOS 14+ and Xcode 16+ (Swift 6).

```bash
swift test                                        # unit tests for parsers, scorer, and panel model
scripts/install.sh                                # build, sign, and install to ~/Applications/Headroom.app
Headroom.app/Contents/MacOS/Headroom --demo --open-panel   # fake multi-account data for previews
scripts/release.sh 0.1.0                          # universal build, Developer ID signing, notarized zip
```

## License

MIT
