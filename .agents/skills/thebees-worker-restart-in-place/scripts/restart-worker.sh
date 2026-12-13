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

xdg=${XDG_STATE_HOME:-$HOME/.local/state}
prefix=${THEBEES_KEY_PREFIX:-thebees}
case $prefix in
  *[!A-Za-z0-9._-]*|.|..) die "bad THEBEES_KEY_PREFIX: '$prefix'" ;;
esac
if [ -n "${THEBEES_STATE_DIR:-}" ]; then
  state_root=$THEBEES_STATE_DIR
  legacy_root=""
else
  case $prefix in
    thebees) state_root=$xdg/thebees ;;
    swarm) state_root=$xdg/swarm ;;
    *)
      lower=$(printf '%s' "$prefix" | tr '[:upper:]' '[:lower:]' | cut -c1-64)
      hash=$(printf '%s' "$prefix" | { shasum -a 256 2>/dev/null || sha256sum; } | cut -c1-12)
      state_root=$xdg/thebees-prefixes/$lower-$hash
      ;;
  esac
  if [ "$state_root" = "$xdg/swarm" ]; then legacy_root=""; else legacy_root=$xdg/swarm; fi
fi
case $state_root in /*) ;; *) state_root=$PWD/$state_root ;; esac
primary_pidfile="$state_root/$room/$seat.pid"
legacy_pidfile=""
if [ -n "$legacy_root" ]; then legacy_pidfile="$legacy_root/$room/$seat.pid"; fi
key="$prefix:member:$room:$seat"
url=${THEBEES_REDIS_URL:-}
confirm_secs=${RESTART_CONFIRM_SECS:-60}

rcli() {
  if [ -n "$url" ]; then redis-cli -u "$url" "$@"; else redis-cli "$@"; fi
}
state() { rcli hget "$key" state; }
read_pid_file() { tr -d '[:space:]' < "$1"; }

pidfile=""
old=""
for candidate in "$primary_pidfile" "$legacy_pidfile"; do
  [ -n "$candidate" ] || continue
  [ -f "$candidate" ] || continue
  candidate_pid=$(read_pid_file "$candidate")
  case $candidate_pid in ''|0|1|*[!0-9]*) continue ;; esac
  if kill -0 "$candidate_pid" 2>/dev/null; then
    pidfile=$candidate
    old=$candidate_pid
    break
  fi
done
[ -n "$pidfile" ] || die "no live pid file: $primary_pidfile${legacy_pidfile:+ (also checked $legacy_pidfile)}"
cmd=$(ps -ww -p "$old" -o command=) || die "pid $old is not running (stale pid file)"
# spawn starts workers as: python -m thebees (or legacy swarm) --url U --room R worker SEAT HARNESS ...
# or via the executable directly (/path/to/thebees or /path/to/swarm), or a Python interpreter running that script.
read -r -a toks <<< "$cmd"
[ "${#toks[@]}" -ge 1 ] || die "pid $old is not a thebees/swarm worker: $cmd"
is_python() {
  base=$(printf '%s' "${1##*/}" | tr '[:upper:]' '[:lower:]')
  case $base in
    python|python[0-9]*|pypy|pypy[0-9]*) return 0 ;;
    *) return 1 ;;
  esac
}
program=""
start=1
case ${toks[0]##*/} in
  thebees|swarm) program=${toks[0]##*/} ;;
  *)
    is_python "${toks[0]}" || die "pid $old is not a thebees/swarm worker: $cmd"
    i=1
    while [ "$i" -lt "${#toks[@]}" ]; do
      tok=${toks[$i]}
      case $tok in
        -c) die "pid $old is not a thebees/swarm worker: $cmd" ;;
        -m)
          [ $((i + 1)) -lt "${#toks[@]}" ] || die "pid $old is not a thebees/swarm worker: $cmd"
          case ${toks[$((i + 1))]} in
            thebees|swarm) program=${toks[$((i + 1))]}; start=$((i + 2)) ;;
            *) die "pid $old is not a thebees/swarm worker: $cmd" ;;
          esac
          break ;;
        -m*)
          case ${tok#-m} in
            thebees|swarm) program=${tok#-m}; start=$((i + 1)) ;;
            *) die "pid $old is not a thebees/swarm worker: $cmd" ;;
          esac
          break ;;
        -X|-W|-Q) i=$((i + 2)); continue ;;
        -X*|-W*|-Q*) i=$((i + 1)); continue ;;
        -) die "pid $old is not a thebees/swarm worker: $cmd" ;;
        -*) i=$((i + 1)); continue ;;
      esac
      case ${tok##*/} in
        thebees|swarm) program=${tok##*/}; start=$((i + 1)) ;;
        *) die "pid $old is not a thebees/swarm worker: $cmd" ;;
      esac
      break
    done
    [ -n "$program" ] || die "pid $old is not a thebees/swarm worker: $cmd"
    ;;
esac
is_legacy=0
[ "$program" = swarm ] && is_legacy=1
w_idx=-1
i=$start
while [ "$i" -lt "${#toks[@]}" ]; do
  tok=${toks[$i]}
  case $tok in
    --url|--room|--model|--effort|--workspace) i=$((i + 2)); continue ;;
    --*=*) i=$((i + 1)); continue ;;
    -*) i=$((i + 1)); continue ;;
  esac
  if [ "$tok" = worker ]; then w_idx=$i; fi
  break
done
[ "$w_idx" -ge 0 ] || die "pid $old is not a thebees/swarm worker: $cmd"
[ $((w_idx + 1)) -lt "${#toks[@]}" ] || die "pid $old is not a thebees/swarm worker: $cmd"
worker_agent=${toks[$((w_idx + 1))]}
room_opt=""
i=0
while [ "$i" -lt "${#toks[@]}" ]; do
  case ${toks[$i]} in
    --room)
      [ $((i + 1)) -lt "${#toks[@]}" ] && room_opt=${toks[$((i + 1))]}
      i=$((i + 2)) ;;
    --room=*) room_opt=${toks[$i]#--room=}; i=$((i + 1)) ;;
    *) i=$((i + 1)) ;;
  esac
done
[ -z "$room_opt" ] || [ "$room_opt" = "$room" ] || die "pid $old is not in room $room (moved or reused pid): $cmd"
[ "$worker_agent" = "$seat" ] || die "pid $old is not seat $seat: $cmd"
worker_url=$(printf '%s\n' "$cmd" | sed -n 's/.* --url \([^ ]*\).*/\1/p')
[ -n "$worker_url" ] && url=$worker_url

target_prefix=$prefix
recorded_pid=$(rcli hget "$key" worker_pid 2>/dev/null || true)
if [ -n "$recorded_pid" ] && [ "$recorded_pid" != "$old" ]; then
  die "pid $old does not match recorded worker pid $recorded_pid for prefix $target_prefix"
fi
take_prefix_kv() {
  case $1 in
    SWARM_KEY_PREFIX=?*)
      if [ "$is_legacy" = 1 ]; then proc_prefix=${1#SWARM_KEY_PREFIX=}; fi ;;
    THEBEES_KEY_PREFIX=?*)
      if [ "$is_legacy" = 0 ]; then proc_prefix=${1#THEBEES_KEY_PREFIX=}; fi ;;
  esac
}
known=0
proc_prefix=""
if [ -r "/proc/$old/environ" ]; then
  known=1
  while IFS= read -r -d '' kv || [ -n "$kv" ]; do
    take_prefix_kv "$kv"
  done < "/proc/$old/environ"
else
  case $(uname -s) in
    Darwin) proc_env=$(ps -Eww -p "$old" -o command= 2>/dev/null || true) ;;
    *) proc_env=$(ps eww -p "$old" -o command= 2>/dev/null || true) ;;
  esac
  env_tail=""
  if [ -n "$proc_env" ]; then
    case $proc_env in
      "$cmd"*) env_tail=${proc_env#"$cmd"} ;;
    esac
    while :; do
      case $env_tail in
        " "*) env_tail=${env_tail# } ;;
        *) break ;;
      esac
    done
  fi
  if [ -n "$env_tail" ]; then
    set -f
    for tok in $env_tail; do
      case $tok in
        *=*)
          name=${tok%%=*}
          case $name in
            ''|*[!A-Za-z0-9_]*|[0-9]*) ;;
            *) known=1; take_prefix_kv "$tok" ;;
          esac
          ;;
      esac
    done
    set +f
  fi
fi
if [ "$known" = 1 ]; then
  if [ -z "$proc_prefix" ]; then
    if [ "$is_legacy" = 1 ]; then proc_prefix=swarm; else proc_prefix=thebees; fi
  fi
  [ "$proc_prefix" = "$target_prefix" ] || die "pid $old belongs to key prefix '$proc_prefix', not '$target_prefix'"
elif [ "$recorded_pid" != "$old" ]; then
  die "cannot confirm worker pid $old belongs to key prefix '$target_prefix'"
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
  new=$(read_pid_file "$primary_pidfile" 2>/dev/null || true)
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
