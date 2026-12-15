# swarm alias: install from init and selfupdate only

PR: STRML/thebees#87. Rounds 1-4 kept finding cases where the alias was installed by the wrong process, for the wrong
executable, or silently. Each came from adding another install point (a startup hook on every command, a subprocess in
selfupdate, PATH fallbacks). This plan cuts install points to the two commands a person runs to set up or update thebees,
and reports every outcome there.

## Design

1. **Migration evidence** stays: `~/.config/swarm`, `$XDG_CONFIG_HOME/swarm`, `~/.config/messagebus/swarm.yaml`. State
   folders do not count (thebees creates `$XDG_STATE_HOME/swarm` itself under `THEBEES_KEY_PREFIX=swarm`).
2. **Install points: `thebees init` and a successful `thebees selfupdate`.** No other command installs or repairs the alias.
   The startup hook in `cli.main` is removed, so spawned workers and every other command never touch it.
3. **Which thebees.** The running command when `argv[0]` is named `thebees` (kept as typed: a symlink on PATH stays the
   symlink). Otherwise (`python -m thebees init|selfupdate`) the first `thebees` on PATH, and the report names that path.
   No thebees found: a note, nothing written.
4. **selfupdate runs the installer in a fresh interpreter** (`python -m thebees.swarm_alias <executable>`, from `~`),
   after the rebuild, so it loads the package just installed even when `--repo` moved an editable install. The
   executable is chosen by rule 3 in the updating process. `selfupdate --check` installs nothing.
5. **One formatter** (`swarm_alias.report_line`) prints the outcome for init, its early refusals and selfupdate: the
   install path, or the note. An alias already in place prints nothing in text mode. `--json` always carries
   `swarm_alias` (null when nothing applies), including init's refusals, which print one JSON object with `error`.
6. **The alias lives beside the chosen executable**, whatever `swarm` PATH finds first. A file there with our marker is
   current only when its bytes equal the shim we would write and it is executable; otherwise it is rewritten
   atomically. A file there without the marker is never touched. When PATH finds another `swarm` first (an old shim, a
   foreign command), it is left alone and the report notes that it shadows the alias.
7. **The shim** warns on stderr and execs the chosen thebees with the same arguments and environment. It does not set
   a key prefix. Round 1 asked it to keep the legacy `swarm` Redis keyspace; that is declined on purpose: Sam wants a
   missed `swarm` call to behave as `thebees`, and live rooms are on the thebees prefix. `THEBEES_KEY_PREFIX=swarm` still
   selects the old keyspace explicitly.

## Out of scope (stated in the README)

An update started from a thebees version that predates this code runs that version's own update code, which has no
installer; no code in this branch can run in that process. The README says to run `thebees init` (or `selfupdate` again)
once after that first update. This is the same limit any self-updating tool has for behaviour added in the new version.

## What goes

`ensure_swarm_alias`, the `cli.main` hook, `path_fallback`, the selfupdate subprocess and `swarm_alias.main`, and the tests for the hook
(`test_any_command_*`, `test_python_m_process_never_installs_the_alias`, `test_cli_main_skips_workers`).

## Failure matrix

| Case | Expected |
|---|---|
| no legacy config | init/selfupdate install nothing, report nothing |
| legacy config, thebees on PATH | init installs beside it, reports the path; a second init prints nothing about it |
| `thebees rooms` (any other command) on a migrated machine | nothing installed |
| `/opt/new/bin/thebees selfupdate`, `/opt/old/bin` first on PATH | shim execs `/opt/new/bin/thebees` |
| `python -m thebees selfupdate` | installs beside the PATH thebees; report names the path |
| `selfupdate --check` on a migrated machine | nothing installed |
| selfupdate from a local editable checkout | installs and reports, as for a VCS install |
| unwritable bin directory | init and selfupdate print the note; exit status unchanged |
| foreign `swarm` on PATH, or a non-shim file at the target | left alone, note printed |
| marked shim: non-executable, stale target, other executable | rewritten |
| symlinked thebees on PATH | shim written beside the symlink |
| shim run | warning on stderr, thebees runs with the same args; key prefix untouched |
