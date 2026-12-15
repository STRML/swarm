#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
dest="$HOME/Applications/Headroom.app"

"$root/scripts/bundle.sh"

pkill -x Headroom || true
while pgrep -x Headroom >/dev/null; do sleep 0.1; done

mkdir -p "$HOME/Applications"
[ -e "$dest" ] && /usr/bin/trash "$dest"
ditto "$root/build/Headroom.app" "$dest"
/usr/bin/open "$dest" --args "$@"
echo "$dest"
