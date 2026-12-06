#!/usr/bin/env bash
# Renders the UI corpus offscreen with headless Chrome at 2400x1600 (1200x800 points, 2x).
# Usage: research/region-codec/render_corpus.sh <out-dir>
set -euo pipefail
out="$1"; src="$(cd "$(dirname "$0")/corpus-src" && pwd)"
chrome="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
shot() { # <file> <url> [h]
  "$chrome" --headless=new --disable-gpu --hide-scrollbars --force-device-scale-factor=2 \
    --window-size=1200,"${3:-800}" --screenshot="$1" "$2" >/dev/null 2>&1
}
mkdir -p "$out"/{typing,codescroll,hover,drag}
for n in $(seq 0 40); do shot "$out/typing/$(printf %03d $n).png" "file://$src/editor.html#n=$n"; done
for n in $(seq 0 24); do shot "$out/codescroll/$(printf %03d $n).png" "file://$src/editor.html#n=40&scroll=$n"; done
i=0; for h in -1 $(seq 0 19); do shot "$out/hover/$(printf %03d $i).png" "file://$src/design.html#hover=$h"; i=$((i+1)); done
i=0; for d in $(seq 0 4 120); do shot "$out/drag/$(printf %03d $i).png" "file://$src/design.html#dx=$d"; i=$((i+1)); done
shot "$out/article-tall.png" "file://$src/article.html" 6000
