#!/usr/bin/env bash
# Builds the shared Blood core into core/build: a static library and its C header.
# The engine links both, so run this before `swift build` and after every change in core/.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
version="$(cat "$root/core/.blood-version")"
blood="${BLOOD:-$(command -v blood || echo "$HOME/.blood/bin/blood")}"
if [ ! -x "$blood" ]; then
  echo "error: Blood $version is missing; see Contributing → Shared core" >&2
  exit 1
fi
found="$("$blood" --version | awk '{print $2}')"
if [ "$found" != "$version" ]; then
  echo "error: Blood $found is installed, but the core needs $version (pre-1.0 releases break each other)" >&2
  exit 1
fi

out="$root/core/build"
staging="$(mktemp -d)"
trap 'rm -rf "$staging"' EXIT
mkdir -p "$out"
cd "$root/core"
MACOSX_DEPLOYMENT_TARGET=14.0 "$blood" build sidetab --opt 3 --emit staticlib \
  --emit-header "$staging/sidetab_core.h" -o "$staging/libsidetab_core.a"

if ! cmp -s "$staging/libsidetab_core.a" "$out/libsidetab_core.a" || ! cmp -s "$staging/sidetab_core.h" "$out/sidetab_core.h"; then
  mv "$staging/libsidetab_core.a" "$staging/sidetab_core.h" "$out/"
  # SwiftPM does not track the archive, so make it link again.
  touch "$root/engine/Sources/SidetabCore/link.c"
fi
