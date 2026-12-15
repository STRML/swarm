# Architecture: thebees

> Generated: 2026-12-08 | Base commit: 69d5906 | Token-lean codemap

Durable Redis Streams rooms, quota-aware multi-harness worker orchestration (`claude`, `codex`, `omp`, `agy`, local), cross-vendor verifier panels, and a Textual TUI board (`Python >=3.10`, entry `src/thebees/cli.py::main` / `python -m thebees`).

## Commands

| Purpose | Command |
|---|---|
| Run CLI / TUI | `thebees [--room R] <verb>` (`thebees` on TTY opens `board`) |
| Unit tests (no Redis) | `PYTHONPATH=src:tests:. python -m unittest tests/test_store.py tests/test_panel.py tests/test_worker_lenses.py` |
| Board & picker tests | `PYTHONPATH=src:tests:. python -m unittest tests/test_board_picker.py tests/test_board.py` |
| Spawn & restart E2E (needs local Redis) | `PYTHONPATH=src:tests:. python -m unittest tests/test_spawn_e2e.py tests/test_restart.py tests/test_cli_e2e.py` |
| Editable install | `pip install -e ".[dev]"` (`setuptools`, `src/thebees/`, package data `prompts/*.md`, `prompts/lenses/*.md`) |

## Where to Edit

| Task / Symptom | Start Here (`file::Symbol`) | Subsystem Map |
|---|---|---|
| Add or change a CLI verb / flag | `src/thebees/cli.py::build_parser`, `DISPATCH`, `main` | `cli.md` |
| Spawn, restart, seat locks, or sandbox guard | `src/thebees/spawn.py::run_spawn`, `run_restart`, `pick_and_join` | `routing.md` |
| Message delivery, `cc`, cursors, verdicts, roll, archive | `src/thebees/store.py::deliverable`, `collect_verdicts`, `roll_room`, `archive_room` | `store.md` |
| Worker turn loop, seat CLI args, auto-reload, failover | `src/thebees/worker.py::Worker.loop`, `launcher`, `attempt_failover` | `worker.md` |
| Fatal error classification & block cooldowns | `src/thebees/blocks.py::classify`, `record`, `find` | `worker.md` |
| Quota headroom scoring, `headroom tee`, live meters | `src/thebees/headroom.py::scores`, `run_tee`, `src/thebees/usage_live.py` | `routing.md` |
| Seat/model bands, vendor diversity, local-only modes | `src/thebees/config.py::choose`, `vendor_dock`, `src/thebees/local.py::pick_only` | `routing.md` |
| Verifier lenses, panel orchestration & mutator | `src/thebees/lenses.py::resolve_lens`, `src/thebees/panel.py::check_diff`, `src/thebees/panel_cmd.py::cmd_panel`, `src/thebees/mutate.py::run_mutations` | `routing.md` |
| Cross-engineer coordinator mesh (`thebees queens`) | `src/thebees/queens.py::cmd_queens`, `Client`, `frame`, `src/thebees/queens_board.py::QueensApp`, `config.py::parse_queens` | `cli.md` |
| TUI room picker, board panes, prompts, honeycomb hive | `src/thebees/board.py::ThebeesApp`, `PickerScreen`, `BoardScreen`, `src/thebees/hive.py` | `board.md` |
| Self-update, init/skills linking, GC, build cache, Codex allow rule | `src/thebees/selfupdate.py::run`, `src/thebees/setup.py::run_init`, `src/thebees/gc.py::run_gc`, `src/thebees/build_cache.py::env_for_workspace`, `src/thebees/codex_rule.py` | `cli.md` |

## Codemaps Index

| File | Size | Read when... |
|---|---|---|
| `codemaps/cli.md` | 42 lines / 3.4 KB | Adding/modifying CLI verbs, flags, worker scoping, exit codes, `selfupdate`, `init` |
| `codemaps/store.md` | 39 lines / 4.0 KB | Touching Redis keys, Lua archive/clear scripts, cursors, verdicts, room roll, stalls |
| `codemaps/worker.md` | 43 lines / 3.7 KB | Changing worker turn loops, wake coalescing, seat launchers, blocks/failover, session sync |
| `codemaps/routing.md` | 38 lines / 3.8 KB | Editing `spawn`/`restart`, seat/vendor selection, headroom meters, local pools, lenses, `panel-check` |
| `codemaps/board.md` | 39 lines / 3.5 KB | Working on Textual TUI screens, picker prompts, preview pane, hive rendering, settings |

## System Flow

```
CLI (cli.py::main) ───► store.py ───► Redis (streams, cursors, members, presence, locks, archives)
  │                        ▲
  ├─► panel-check / lenses (panel.py, lenses.py — offline deterministic preflight)
  ├─► spawn / restart (spawn.py) ──► config.py + headroom.py + local.py (seat pick under locks)
  │        │
  │        └──► detached worker.py::Worker (one OS process per member, <state_dir>/<room>/<agent>.pid)
  │                 ├─ WakeCollector sleeps on Redis stream -> invokes seat CLI (claude/codex/omp/agy/cmd)
  │                 ├─ blocks.py classifies fatal errors -> failover via spawn.py::failover_pick_and_join
  │                 └─ promotes trailing VERDICT: lines from read-only seats to kind="verdict"
  └─► board / view (board.py::ThebeesApp) ──reads──► store.py + worker logs (PickerScreen <-> BoardScreen)
```

## Invariants & Seams

- **macOS sandbox exit 4:** `spawn.py::refuse_if_sandboxed` exits `4` before joining or stopping anyone inside Seatbelt (children cannot drop Seatbelt).
- **Single-instance PID lock & readiness:** `worker.py::Worker.lock` owns `<state_dir>/<room>/<agent>.pid`; `THEBEES_HANDOFF_READY` signals startup readiness for failover and `thebees restart`.
- **Fail-closed verifier quorum:** `store.py::collect_verdicts` expects every non-retired read-only verifier on the roster plus any declared `panel_state:<track>` expected lenses (preserved across `roll_room` and `panel clean`; evaluated at declared `head_sha` when `sha is None`).
- **Held verdicts on room roll:** `store.py::roll_room` copies latest verdicts with `cc=to` and `origin_id`/`origin_hops` so `collect_verdicts` preserves history without waking post-roll joiners.
- **Worker identity boundary:** `worker.py` exports `THEBEES_AGENT`; `cli.py::_worker_scope_error` blocks cross-agent impersonation and reserved kinds.
- **Private member fields:** `store.py::PRIVATE_FIELDS` strips internal fields (`replay_floor`, `auto_seat`, `spawn_base`, `spawn_coordinator`, `SESSION_FIELDS`) from `list_roster` and board views.
