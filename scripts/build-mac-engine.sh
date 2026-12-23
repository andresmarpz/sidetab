#!/usr/bin/env bash
# The one place for the release flags of the Mac engine. tools/mac_gate.py hashes this file.
# usage: build-mac-engine.sh <source-root> <output>
set -euo pipefail

blood="${BLOOD:-$(command -v blood || echo "$HOME/.blood/bin/blood")}"
export MACOSX_DEPLOYMENT_TARGET=14.0
mkdir -p "$(dirname "$2")"
out="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"
cd "$1/engine"
"$blood" build engine.main --release --opt s --lto full -o "$out"
