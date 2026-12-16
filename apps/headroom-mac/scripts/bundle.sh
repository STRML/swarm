#!/bin/bash
# Builds and signs build/Headroom.app.
#   SIGN_IDENTITY  codesign identity (default: Apple Development, falls back to ad-hoc `-`)
#   UNIVERSAL=1    build arm64 + x86_64 instead of the host architecture
#   VERSION        CFBundleShortVersionString to stamp (default: the one in Info.plist)
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
default_id="Apple Development: Samuel Reed (Z7JP3ZX28A)"
if [ -n "${SIGN_IDENTITY:-}" ]; then
    identity="$SIGN_IDENTITY"
elif security find-identity -v -p codesigning 2>/dev/null | grep -Fq "$default_id"; then
    identity="$default_id"
else
    identity="-"
fi

app="$root/build/Headroom.app"
build_args=(-c release)
[ "${UNIVERSAL:-0}" = 1 ] && build_args+=(--arch arm64 --arch x86_64)

cd "$root"
swift build "${build_args[@]}"
bin="$(swift build "${build_args[@]}" --show-bin-path)/Headroom"

[ -e "$app" ] && /usr/bin/trash "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$bin" "$app/Contents/MacOS/Headroom"
cp Resources/Info.plist "$app/Contents/Info.plist"
cp Resources/AppIcon.icns "$app/Contents/Resources/AppIcon.icns"
if [ -n "${VERSION:-}" ]; then
    plutil -replace CFBundleShortVersionString -string "$VERSION" "$app/Contents/Info.plist"
    plutil -replace CFBundleVersion -string "$(git rev-list --count HEAD)" "$app/Contents/Info.plist"
fi

if [ "$identity" = "-" ]; then
    codesign --force --sign - "$app"
else
    codesign --force --options runtime --timestamp \
        --entitlements Resources/Headroom.entitlements \
        --sign "$identity" "$app"
fi
codesign --verify --deep --strict --verbose=2 "$app"
echo "$app"
