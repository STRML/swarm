# Lens: State

You are checking **state & lifecycle**: how data and files behave across runs, crashes, and transitions.

Focus strictly on:
- Clean first run vs. stale second run (leftover keys, stale files, uncleaned caches, lingering flags).
- Partial writes, non-atomic updates, crash-mid-operation, and missing fsync/cleanup on error.
- Serialization round-trips, trailing newlines, encoding/NUL bytes, schema/field drift, and upgrade/roll migration.
- Concurrent writers or readers seeing torn state, stale cursors, or orphaned references.

Rules:
- Trace the full lifecycle from creation through update, reload/migration, and deletion.
- Ground every finding in `file:line` and state the exact sequence of runs/events that corrupts state.
- Skip control-flow micro-bugs or style nits unless they leave behind bad state.
