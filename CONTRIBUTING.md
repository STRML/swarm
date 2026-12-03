# Contributing to swarm

## Keep embedded skills and prompts in sync

Whenever a feature is added, changed, or removed, update the embedded skills, worker prompt, and user-facing docs in the **same commit or PR**. Coding agents rely directly on these files at runtime—stale skills cause coordinators and workers to miss flags, misuse commands, or break presence and wakeup rules.

Check every file below that touches your change:

| Surface | Files to update |
|---|---|
| Coordinator workflow, spawning, watching/waiting, presence, verification, reaping, wakeups, room roll | `skills/swarm/SKILL.md` |
| Joining rooms, `swarm wait` / `poll` / `watch.sh`, addressing (`--to`, `--cc`, `--kind`), notes, search | `skills/rooms/SKILL.md`, `skills/rooms/scripts/watch.sh` |
| Headroom meters, seat/model/role selection, local inference seats, rates/ratings, cost/compaction settings | `skills/headroom/SKILL.md` |
| Behavior expected of spawned headless workers and verifiers | `src/swarm/prompts/worker.md` |
| Reference docs & starter config | `docs/cli.md`, `docs/seats.md`, `docs/board.md`, `docs/setup.md`, `docs/architecture.md`, `examples/config.yaml`, `examples/global-rules.md` |

Notes:
- `swarm init --link-skills` symlinks `skills/*` directly into `~/.agents/skills/` (and agent skill dirs), so skill edits apply immediately once saved.
- `src/swarm/prompts/worker.md` is bundled as package data (`pyproject.toml`), so reinstall after editing it or Python modules.

## Development & testing

```bash
# Run the test suite
PYTHONPATH=src:tests:. python -m unittest discover -s tests -v

# Run targeted tests
PYTHONPATH=src:tests:. python -m unittest tests/test_config.py tests/test_blocks.py -v

# Pull latest commits and rebuild the installed `swarm` CLI (or reinstall from this checkout directly)
swarm selfupdate          # or: uv tool install --reinstall .
```

Add or update unit tests under `tests/` for every behavioral change, and verify relevant tests pass before committing or pushing.
