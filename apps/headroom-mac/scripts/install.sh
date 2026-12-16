#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
dest="$HOME/Applications/Headroom.app"
binary="$dest/Contents/MacOS/Headroom"

"$root/scripts/bundle.sh"

matching_pids() {
  ps -eo pid=,comm= | awk -v target="$binary" '{
    pid = $1
    sub(/^[[:space:]]*[0-9]+[[:space:]]+/, "")
    if ($0 == target) print pid
  }'
}

pids="$(matching_pids)"
if [ -n "$pids" ]; then
  # shellcheck disable=SC2086
  kill -TERM $pids 2>/dev/null || true
fi
waited=0
while [ -n "$(matching_pids)" ]; do
  waited=$((waited + 1))
  if [ "$waited" -ge 50 ]; then
    echo "install: $binary is still running after 5 s; quit it and run this again" >&2
    exit 1
  fi
  sleep 0.1
done

mkdir -p "$HOME/Applications"
[ -e "$dest" ] && /usr/bin/trash "$dest"
ditto "$root/build/Headroom.app" "$dest"
/usr/bin/open "$dest" --args "$@"
echo "$dest"
