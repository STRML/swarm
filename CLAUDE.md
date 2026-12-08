# swarm

## Codemaps

Before exploring or editing code, read `codemaps/architecture.md` first, then only the subsystem map matching your task. Refresh with `/update-codemaps` after structural changes.

## Commands

```bash
# Editable install with dev deps (fakeredis[lua])
pip install -e ".[dev]"

# Full suite (matches .github/workflows/ci.yml; requires local Redis)
SWARM_TEST_REQUIRE_REDIS=1 SWARM_TEST_URL=redis://127.0.0.1:6379/15 \
  PYTHONPATH=src:tests:. python -m unittest discover -s tests -v

# Targeted unit/TUI tests (no Redis required for non-E2E classes)
PYTHONPATH=src:tests:. python -m unittest tests/test_store.py tests/test_panel.py tests/test_board_picker.py -v
```

## Repo Rules

- **Keep skills, prompts, and docs in sync** in the same commit or PR - see `CONTRIBUTING.md` for the exact surface table (`skills/*/SKILL.md`, `src/swarm/prompts/worker.md`, `src/swarm/prompts/lenses/*.md`, `docs/*.md`, `examples/*`).
- **Package data:** `src/swarm/prompts/*.md` and `src/swarm/prompts/lenses/*.md` are bundled via `pyproject.toml`. Reinstall (or use editable install) after editing them or Python modules.
- **Redis member privacy:** Any internal metadata added to `swarm:member:<room>:<agent>` must be listed in `src/swarm/store.py::PRIVATE_FIELDS` so `swarm roster` and board views stay clean.
- **State paths & env:** Resolve room state files through `store.room_file()` (honoring `SWARM_STATE_DIR` / `XDG_STATE_HOME`), Redis URL through `store.default_url()` (`SWARM_REDIS_URL`), and prefix through `store.key_prefix()` (`SWARM_KEY_PREFIX`).
- **macOS sandbox:** `swarm spawn`, `swarm restart`, `swarm panel spawn`, and `swarm panel reverify` exit `4` inside a Seatbelt sandbox because children inherit it and cannot drop it. Run them outside the sandbox.
- **Mutation test isolation:** `swarm mutate` sets `SWARM_AGENT=mutate-<nonce>` in test subprocesses so mutated code cannot spawn workers; tests exercising coordinator-only paths must scrub `SWARM_AGENT` in `setUp`.
- **TUI safety:** Sanitize untrusted Redis text (`store.terminal_line` / `clean`) in all `board.py` render paths, and keep `PICKER_HINTS` / `ARCHIVE_PICKER_HINTS` slot parity.
- **Codemaps:** Refresh `codemaps/` whenever modules, CLI verbs, or Redis/worker invariants change.
