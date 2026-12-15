#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
dest="$HOME/Applications/Headroom.app"
binary="$dest/Contents/MacOS/Headroom"

"$root/scripts/bundle.sh"

pkill -f "$binary" || true
waited=0
while pgrep -f "$binary" >/dev/null; do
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
