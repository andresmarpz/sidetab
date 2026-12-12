#!/usr/bin/env bash
# On-device decode study for docs/architecture-review.md. NEEDS EXCLUSIVE TABLET TIME (~10 min).
#   research/decode-lab/run.sh <corpus-dir> <region-payload-dir> [serial]
# <corpus-dir> comes from research/region-codec/render_corpus.sh, <region-payload-dir> from
# `region-codec encode`. Encodes typing/hover/scroll tile streams with VideoToolbox (H.264 and
# HEVC, as the engine would), then on the tablet times queue->output per frame for:
#   hardware AVC low-latency (Surface and ByteBuffer output), software AVC (c2.android),
#   hardware HEVC low-latency; and the lossless region decoder (LZ4/zstd/QOI + canvas copy).
set -euo pipefail
corpus="$1"; payloads="$2"; serial="${3:-$(adb get-serialno)}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
sdk="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
export PATH="$JAVA_HOME/bin:$PATH"
bt="$sdk/build-tools/$(ls -1 "$sdk/build-tools" | sort -V | tail -n 1)"
work="$(mktemp -d)"; remote=/data/local/tmp/decodelab
trap 'rm -rf "$work"' EXIT
adb() { command adb -s "$serial" "$@"; }

mkdir -p "$work/classes"
javac --release 11 -nowarn -cp "$sdk/platforms/android-35/android.jar" -d "$work/classes" "$root/research/decode-lab/DecodeLab.java"
"$bt/d8" --min-api 30 --output "$work" "$work"/classes/*.class

# 120-frame sequences (forward, back, forward) so steady-state P-frames dominate.
seqlist() { local d="$corpus/$1"; local n; n=$(ls "$d" | wc -l | tr -d ' ')
  { for i in $(seq 0 $((n-1))); do echo "file '$d/$(printf %03d $i).png'"; done
    for i in $(seq $((n-1)) -1 0); do echo "file '$d/$(printf %03d $i).png'"; done
    for i in $(seq 0 $((n-1))); do echo "file '$d/$(printf %03d $i).png'"; done; } > "$work/$1.txt"; }
enc() { # <seq> <vf> <codec> <out>
  ffmpeg -loglevel error -y -r 60 -f concat -safe 0 -i "$work/$1.txt" -vf "$2,format=nv12" -r 60 \
    -c:v "$3" -realtime 1 -b:v 12M -g 100000 -bf 0 -f "${4##*.}" "$work/$4"
}
for s in typing hover codescroll; do
  seqlist "$s"
  enc "$s" "crop=1200:800:0:800" h264_videotoolbox "${s}_tile.h264"
  enc "$s" "crop=1200:800:0:800" hevc_videotoolbox "${s}_tile.hevc"
  enc "$s" "scale=1200:800:flags=area" h264_videotoolbox "${s}_s2.h264"
done

adb shell "rm -rf $remote; mkdir -p $remote"
adb push -q "$work/classes.dex" "$work"/*.h264 "$work"/*.hevc "$remote/" >/dev/null
run() { adb shell "CLASSPATH=$remote/classes.dex app_process / DecodeLab $*" | grep DECODELAB || true; }
for s in typing hover codescroll; do
  echo "==> $s tile 1200x800"
  run c2.qti.avc.decoder.low_latency avc surface single $remote/${s}_tile.h264 1200 800
  run c2.qti.avc.decoder.low_latency avc buffer single $remote/${s}_tile.h264 1200 800
  run c2.android.avc.decoder avc buffer single $remote/${s}_tile.h264 1200 800
  run c2.android.avc.decoder avc surface single $remote/${s}_tile.h264 1200 800
  run c2.qti.hevc.decoder.low_latency hevc surface single $remote/${s}_tile.hevc 1200 800
  echo "==> $s s2 1200x800 (scaled)"
  run c2.qti.avc.decoder.low_latency avc surface single $remote/${s}_s2.h264 1200 800
done

echo "==> lossless region decode (aarch64 static, one A78/A55 core as scheduled)"
cargo build --release --target aarch64-unknown-linux-musl --manifest-path "$root/research/region-codec/Cargo.toml" \
  --config 'target.aarch64-unknown-linux-musl.linker="rust-lld"' >/dev/null 2>&1
adb push -q "$root/research/region-codec/target/aarch64-unknown-linux-musl/release/region-codec" "$remote/" >/dev/null
adb push -q "$payloads" "$remote/payloads" >/dev/null
adb shell "chmod 755 $remote/region-codec; taskset 80 $remote/region-codec decode $remote/payloads 2>/dev/null || $remote/region-codec decode $remote/payloads"
adb shell "rm -rf $remote"
