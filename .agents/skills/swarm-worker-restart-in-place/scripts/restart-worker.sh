#!/usr/bin/env bash
# Replace one waiting swarm worker with a fresh process on the same seat.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: restart-worker.sh [--go] ROOM SEAT -- --harness H --role R --model M --workspace W [more spawn flags]
Without --go it only checks the seat and prints the plan.
Honors SWARM_REDIS_URL, SWARM_KEY_PREFIX, SWARM_STATE_DIR and XDG_STATE_HOME as swarm does.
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

state_root=${SWARM_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/swarm}
pidfile="$state_root/$room/$seat.pid"
key="${SWARM_KEY_PREFIX:-swarm}:member:$room:$seat"

rcli() {
  if [ -n "${SWARM_REDIS_URL:-}" ]; then redis-cli -u "$SWARM_REDIS_URL" "$@"; else redis-cli "$@"; fi
}
state() { rcli hget "$key" state; }
read_pid() { tr -d '[:space:]' < "$pidfile"; }

[ -f "$pidfile" ] || die "no pid file: $pidfile"
old=$(read_pid)
case $old in ''|0|1|*[!0-9]*) die "bad pid in $pidfile: '$old'" ;; esac
cmd=$(ps -p "$old" -o command=) || die "pid $old is not running (stale pid file)"
case $cmd in *swarm*) ;; *) die "pid $old does not look like a swarm worker: $cmd" ;; esac
case $cmd in *"$seat"*) ;; *) die "pid $old command does not name seat $seat, inspect it: $cmd" ;; esac

s=$(state) || die "cannot read $key from redis"
[ "$s" = waiting ] || die "seat state is '$s', not 'waiting'; nothing stopped"

echo "seat:    $room/$seat"
echo "pid:     $old (state $s)"
echo "command: $cmd"
printf 'respawn: swarm --room %q spawn --as %q' "$room" "$seat"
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

swarm --room "$room" spawn --as "$seat" "$@" ||
  die "spawn failed and the seat is down; fix the cause, then run the respawn line above"

i=0
new=''
s=''
while [ "$i" -lt 30 ]; do
  new=$(read_pid 2>/dev/null || true)
  s=$(state 2>/dev/null || true)
  case $new in
    ''|*[!0-9]*|"$old") ;;
    *)
      if [ "$s" = waiting ] && kill -0 "$new" 2>/dev/null; then
        echo "restarted: pid $old -> $new, state $s"
        echo "now compare role, model, group and workspace in: swarm --room $room roster"
        exit 0
      fi
      ;;
  esac
  i=$((i + 1))
  sleep 1
done
die "not confirmed after 30s (pid '$new', state '$s'); check: swarm --room $room roster"
