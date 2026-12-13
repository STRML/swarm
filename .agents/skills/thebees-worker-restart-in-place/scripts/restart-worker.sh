#!/usr/bin/env bash
# Replace one waiting thebees worker with a fresh process on the same seat.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: restart-worker.sh [--go] ROOM SEAT -- --harness H --role R --model M --workspace W [more spawn flags]
Without --go it only checks the seat and prints the plan.
Honors THEBEES_REDIS_URL, THEBEES_KEY_PREFIX, THEBEES_STATE_DIR and XDG_STATE_HOME as thebees does.
EOF
  exit 2
}

die() { echo "restart-worker: $*" >&2; exit 1; }

go=0
if [ "${1:-}" = "--go" ]; then go=1; shift; fi
[ $# -ge 3 ] || usage
room=$1
seat=$2
shift 2
[ "$1" = "--" ] || usage
shift

for v in "$room" "$seat"; do
  case $v in ''|-*|.*|*/*) die "bad room or seat name: $v" ;; esac
done
for flag in --harness --role --model --workspace; do
  found=0
  for a in "$@"; do
    case $a in "$flag"|"$flag"=*) found=1 ;; esac
  done
  [ "$found" = 1 ] || die "missing spawn flag: $flag"
done
for a in "$@"; do
  case $a in --as|--as=*|--room|--room=*) die "do not pass $a after --; use the ROOM and SEAT arguments" ;; esac
done

if [ -n "${THEBEES_STATE_DIR:-}" ]; then
  state_root=$THEBEES_STATE_DIR
else
  case "${THEBEES_KEY_PREFIX:-thebees}" in
    thebees) state_root=${XDG_STATE_HOME:-$HOME/.local/state}/thebees ;;
    *) state_root=${XDG_STATE_HOME:-$HOME/.local/state}/swarm ;;
  esac
fi
case $state_root in /*) ;; *) state_root=$PWD/$state_root ;; esac
pidfile="$state_root/$room/$seat.pid"
key="${THEBEES_KEY_PREFIX:-thebees}:member:$room:$seat"
url=${THEBEES_REDIS_URL:-}
confirm_secs=${RESTART_CONFIRM_SECS:-60}

rcli() {
  if [ -n "$url" ]; then redis-cli -u "$url" "$@"; else redis-cli "$@"; fi
}
state() { rcli hget "$key" state; }
read_pid() { tr -d '[:space:]' < "$pidfile"; }

[ -f "$pidfile" ] || die "no pid file: $pidfile"
old=$(read_pid)
case $old in ''|0|1|*[!0-9]*) die "bad pid in $pidfile: '$old'" ;; esac
cmd=$(ps -p "$old" -o command=) || die "pid $old is not running (stale pid file)"
# spawn starts workers as: python -m thebees (or legacy swarm) --url U --room R worker SEAT HARNESS ...
# or via the executable directly (/path/to/thebees or /path/to/swarm).
first=${cmd%% *}
first_base=${first##*/}
is_legacy=0
case "$first_base" in
  thebees) ;;
  swarm) is_legacy=1 ;;
  *)
    case " $cmd " in
      *" -m thebees "*) ;;
      *" -m swarm "*) is_legacy=1 ;;
      *) die "pid $old is not a thebees/swarm worker: $cmd" ;;
    esac
    ;;
esac
case " $cmd " in *" --room $room "*) ;; *) die "pid $old is not in room $room (moved or reused pid): $cmd" ;; esac
case " $cmd " in *" worker $seat "*) ;; *) die "pid $old is not seat $seat: $cmd" ;; esac
worker_url=$(printf '%s\n' "$cmd" | sed -n 's/.* --url \([^ ]*\).*/\1/p')
[ -n "$worker_url" ] && url=$worker_url

target_prefix=${THEBEES_KEY_PREFIX:-thebees}
recorded_pid=$(rcli hget "$key" worker_pid 2>/dev/null || true)
if [ -n "$recorded_pid" ] && [ "$recorded_pid" != "$old" ]; then
  die "pid $old does not match recorded worker pid $recorded_pid for prefix $target_prefix"
fi
proc_prefix=""
if [ -r "/proc/$old/environ" ]; then
  while IFS= read -r -d '' kv || [ -n "$kv" ]; do
    case $kv in
      THEBEES_KEY_PREFIX=?*) proc_prefix=${kv#THEBEES_KEY_PREFIX=} ;;
      SWARM_KEY_PREFIX=?*) [ -z "$proc_prefix" ] && proc_prefix=${kv#SWARM_KEY_PREFIX=} ;;
    esac
  done < "/proc/$old/environ"
else
  proc_env=$(ps eww -p "$old" -o command= 2>/dev/null || true)
  for tok in $proc_env; do
    case $tok in
      THEBEES_KEY_PREFIX=?*) proc_prefix=${tok#THEBEES_KEY_PREFIX=} ;;
      SWARM_KEY_PREFIX=?*) [ -z "$proc_prefix" ] && proc_prefix=${tok#SWARM_KEY_PREFIX=} ;;
    esac
  done
fi
if [ -n "$proc_prefix" ] && [ "$proc_prefix" != "$target_prefix" ]; then
  die "pid $old belongs to key prefix '$proc_prefix', not '$target_prefix'"
fi
if [ -z "$proc_prefix" ] && [ "$is_legacy" = 1 ] && [ "$target_prefix" != "swarm" ] && [ "$recorded_pid" != "$old" ]; then
  die "cannot confirm legacy swarm worker pid $old belongs to key prefix '$target_prefix'"
fi

s=$(state) || die "cannot read $key from redis"
[ "$s" = waiting ] || die "seat state is '$s', not 'waiting'; nothing stopped"

echo "seat:    $room/$seat"
echo "pid:     $old (state $s)"
echo "command: $cmd"
printf 'respawn: thebees%s --room %q spawn --as %q' "${url:+ --url $url}" "$room" "$seat"
printf ' %q' "$@"
printf '\n'

if [ "$go" != 1 ]; then
  echo "dry run: add --go to restart"
  exit 0
fi

s=$(state) || die "cannot re-read $key; nothing stopped"
[ "$s" = waiting ] || die "seat state changed to '$s'; nothing stopped"
kill -TERM "$old" || die "could not signal pid $old"

i=0
while kill -0 "$old" 2>/dev/null; do
  i=$((i + 1))
  [ "$i" -le 15 ] || die "pid $old still alive after 15s; not respawning"
  sleep 1
done

thebees ${url:+--url "$url"} --room "$room" spawn --as "$seat" "$@" ||
  die "spawn failed and the seat is down; fix the cause, then run the respawn line above"

i=0
new=''
s=''
while [ "$i" -lt "$confirm_secs" ]; do
  new=$(read_pid 2>/dev/null || true)
  s=$(state 2>/dev/null || true)
  case $new in
    ''|*[!0-9]*|"$old") ;;
    *)
      # A respawned seat with queued messages starts a turn at once, so working counts too.
      if { [ "$s" = waiting ] || [ "$s" = working ]; } && kill -0 "$new" 2>/dev/null; then
        echo "restarted: pid $old -> $new, state $s"
        echo "now compare role, model, group and workspace in: thebees --room $room roster"
        exit 0
      fi
      ;;
  esac
  i=$((i + 1))
  sleep 1
done
die "not confirmed after ${confirm_secs}s (pid '$new', state '$s'); do not re-run, check: thebees --room $room roster"
