#!/usr/bin/env bash
# Decoder micro-bench for the hybrid motion stream (spec task H0).
#
# Usage: tools/decoder_bench.sh <source.png> [adb-serial]
#   source.png  a 2400x1600 screenshot-like picture (for example a bench crispness capture)
#
# Builds tools/decoder_bench/DecoderBench.java into a dex, encodes test streams with ffmpeg
# (libx264 high, no B-frames, zerolatency, one slice), pushes everything to /data/local/tmp and
# runs it with app_process, outside the Sidetab app. Prints the DECBENCH lines.
set -euo pipefail

src="$1"
serial="${2:-$(adb get-serialno)}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
sdk="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
java_home="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
build_tools="$sdk/build-tools/$(ls -1 "$sdk/build-tools" | sort -V | tail -n 1)"
export JAVA_HOME="$java_home" PATH="$java_home/bin:$PATH"
work="$(mktemp -d)"
remote=/data/local/tmp/decbench
trap 'rm -rf "$work"' EXIT

echo "==> dex"
mkdir -p "$work/classes"
"$java_home/bin/javac" --release 11 -nowarn -cp "$sdk/platforms/android-35/android.jar" \
  -d "$work/classes" "$root/tools/decoder_bench/DecoderBench.java"
"$build_tools/d8" --min-api 30 --output "$work" "$work"/classes/*.class

echo "==> streams"
# A scrolling screen picture: text and UI edges in motion, like a page scroll or a window drag.
enc() { # <out> <w> <h> <crop-filter> <seconds>
  ffmpeg -loglevel error -y -loop 1 -framerate 60 -i "$src" \
    -vf "scroll=vertical=0.004,$4scale=$2:$3:flags=area,format=yuv420p" -t "$5" -r 60 \
    -c:v libx264 -profile:v high -bf 0 -tune zerolatency -g 600 -threads 1 \
    -x264-params "sliced-threads=0:repeat-headers=1" -b:v 25M -maxrate 25M -bufsize 2M \
    -f h264 "$work/$1"
}
for size in 1632x1088 1440x960 1200x800; do
  enc "s_$size.h264" "${size%x*}" "${size#*x}" "" 10
done
# Rung switches through IDRs: 1632 -> 1440 -> 1632 -> 1440 -> 1632, 2 s each.
for i in 0 1 2 3 4; do
  if [ $((i % 2)) -eq 0 ]; then enc "seg$i.h264" 1632 1088 "" 2; else enc "seg$i.h264" 1440 960 "" 2; fi
done
cat "$work"/seg{0,1,2,3,4}.h264 > "$work/switch.h264"
# The four 1200x800 tiles of the native canvas, and the 2x1 portrait tiles of 2000x1333.
enc tile0.h264 1200 800 "crop=1200:800:0:0," 10
enc tile1.h264 1200 800 "crop=1200:800:1200:0," 10
enc tile2.h264 1200 800 "crop=1200:800:0:800," 10
enc tile3.h264 1200 800 "crop=1200:800:1200:800," 10
enc portrait0.h264 1000 1334 "scale=2000:1334,crop=1000:1334:0:0," 10
enc portrait1.h264 1000 1334 "scale=2000:1334,crop=1000:1334:1000:0," 10

echo "==> push"
adb -s "$serial" shell "rm -rf $remote; mkdir -p $remote"
adb -s "$serial" push -q "$work/classes.dex" "$work"/*.h264 "$remote/" >/dev/null

run() { adb -s "$serial" shell "CLASSPATH=$remote/classes.dex app_process / DecoderBench $*" | grep DECBENCH || true; }

echo "==> per rung (adaptive max 1632x1088)"
run single $remote/s_1632x1088.h264 1632 1088 1632 1088
run single $remote/s_1440x960.h264 1440 960 1632 1088
run single $remote/s_1200x800.h264 1200 800 1632 1088
echo "==> rung switches, adaptive (KEY_MAX 1632x1088)"
run single $remote/switch.h264 1632 1088 1632 1088
echo "==> rung switches, no adaptive keys"
run single $remote/switch.h264 1632 1088
echo "==> 4 tiles alone"
run tiles $remote/tile0.h264 $remote/tile1.h264 $remote/tile2.h264 $remote/tile3.h264
echo "==> 4 tiles + 1 scaled decoder (5 instances, max operating rate)"
run concurrent $remote/tile0.h264 $remote/tile1.h264 $remote/tile2.h264 $remote/tile3.h264 $remote/s_1632x1088.h264 1632 1088
echo "==> scaled decoder fed while 4 primed tile decoders sit idle"
run idle4 $remote/tile0.h264 $remote/tile1.h264 $remote/tile2.h264 $remote/tile3.h264 $remote/s_1632x1088.h264 1632 1088
echo "==> 2x1 portrait tiles of 1000x1334"
run pair $remote/portrait0.h264 $remote/portrait1.h264 1000 1334

adb -s "$serial" shell "rm -rf $remote"
