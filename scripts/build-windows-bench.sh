#!/usr/bin/env bash
# Builds dist/Sidetab-PC-Bench.zip on macOS/Linux: Blood engine, native helper, old Rust engine,
# and an embedded Python runtime with pinned wheels for the benchmark runner.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dist="$root/dist"
build="$dist/build-pc-bench"
stage="$build/stage/Sidetab-PC-Bench"
zip_out="$dist/Sidetab-PC-Bench.zip"
old_engine="${SIDETAB_OLD_ENGINE:-}"
out_arg="${SIDETAB_PC_BENCH_OUT:-}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --old-engine)
      old_engine="$2"
      shift 2
      ;;
    --old)
      old_engine="$2"
      shift 2
      ;;
    --out)
      out_arg="$2"
      shift 2
      ;;
    *)
      echo "error: unknown argument $1" >&2
      exit 2
      ;;
  esac
done

if [ -n "$out_arg" ]; then
  zip_out="$out_arg"
fi
if [ -z "$old_engine" ]; then
  old_engine="$root/dist/old-windows/sidetab-engine.exe"
fi
if [ ! -f "$old_engine" ]; then
  echo "error: old Rust engine is missing: $old_engine" >&2
  echo "  Build it once from git history a7f1934 on windows-latest with the PC Bench workflow" >&2
  echo "  (job old-engine, artifact sidetab-engine-old-windows), then pass --old-engine PATH." >&2
  exit 1
fi

export MACOSX_DEPLOYMENT_TARGET=14.0
blood="${BLOOD:-$(command -v blood || echo "$HOME/.blood/bin/blood")}"
if [ ! -x "$blood" ]; then
  echo "error: Blood is missing; run scripts/install-blood.sh first" >&2
  exit 1
fi
version="$(cat "$root/core/.blood-version")"
found="$("$blood" --version | awk '{print $2}')"
if [ "$found" != "$version" ]; then
  echo "error: Blood $found is installed, but the project needs $version" >&2
  exit 1
fi
rm -rf "$build"
mkdir -p "$build" "$stage/runner" "$stage/native" "$stage/engines" "$stage/python"

# shellcheck source-path=SCRIPTDIR
source "$root/scripts/windows-sdk.sh"
sdk="$SIDETAB_WINDOWS_SDK"

for tool in clang clang++ python3 curl unzip; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "error: $tool is required" >&2
    exit 1
  fi
done
sysroot="$build/sysroot"
mkdir -p "$sysroot/usr/local" "$sysroot/System/Library" "$sysroot/Library"
ln -s "$sdk/crt/include" "$sysroot/usr/include"
ln -s "$sdk/sdk/include/ucrt" "$sysroot/usr/local/include"
ln -s "$sdk/sdk/include/um" "$sysroot/include"
ln -s "$sdk/sdk/include/shared" "$sysroot/System/Library/Frameworks"
ln -s "$sdk/sdk/include/shared" "$sysroot/System/Library/SubFrameworks"
ln -s "$sdk/sdk/include/shared" "$sysroot/Library/Frameworks"
export BLOOD_MUSL_SYSROOT="$sysroot"

echo "==> Blood engine (current tree)"
(cd "$root/engine" && "$blood" build engine.main --release --target x86_64-pc-windows-msvc -o "$stage/engines/sidetab-engine-new.exe")
if [ ! -f "$stage/engines/sidetab-engine-new.exe" ]; then
  echo "error: engine build produced no executable" >&2
  exit 1
fi

echo "==> Native benchmark helper"
mkdir -p "$build/native"
clang --target=x86_64-pc-windows-msvc -O1 -Wall -Wextra -c "$root/engine/native/queue.c" -o "$build/native/queue.o"
clang --target=x86_64-pc-windows-msvc -O1 -Wall -Wextra -c "$root/engine/native/net.c" -o "$build/native/net.o"
clang++ --target=x86_64-pc-windows-msvc -fuse-ld=lld -D_ALLOW_COMPILER_AND_STL_VERSION_MISMATCH \
  -O2 -Wall -Wextra \
  -I "$root/engine/native" -I "$root/engine/native/win" -I "$root/tools/pc_bench/native" \
  "$root/engine/native/win/capture.cpp" \
  "$root/engine/native/win/crypto.cpp" \
  "$root/engine/native/win/display.cpp" \
  "$root/engine/native/win/encoder.cpp" \
  "$root/engine/native/win/frame.cpp" \
  "$root/engine/native/win/input.cpp" \
  "$root/engine/native/win/media_foundation.cpp" \
  "$root/engine/native/win/nvapi.cpp" \
  "$root/engine/native/win/nvenc.cpp" \
  "$root/engine/native/win/perf.cpp" \
  "$root/engine/native/win/regions.cpp" \
  "$root/engine/native/win/system.cpp" \
  "$root/tools/pc_bench/native/bench_main.cpp" \
  "$root/tools/pc_bench/native/bench_system.cpp" \
  "$root/tools/pc_bench/native/bench_regions.cpp" \
  "$root/tools/pc_bench/native/bench_capture.cpp" \
  "$root/tools/pc_bench/native/bench_encoders.cpp" \
  "$root/tools/pc_bench/native/bench_timers.cpp" \
  "$build/native/queue.o" "$build/native/net.o" \
  -o "$stage/native/sidetab-bench-native.exe" \
  -Wl,/IGNORE:4099 -ld3d11 -ldxgi -lmfplat -lmfuuid -lole32 -loleaut32 -luser32 -lgdi32 \
  -ladvapi32 -lbcrypt -lncrypt -ldnsapi -liphlpapi -lws2_32 -lwinmm -lavrt -lshell32 -lshlwapi
if [ ! -f "$stage/native/sidetab-bench-native.exe" ]; then
  echo "error: native helper build produced no executable" >&2
  exit 1
fi

echo "==> Old Rust engine"
cp "$old_engine" "$stage/engines/sidetab-engine-old.exe"

echo "==> Visual C++ runtime"
python3 "$root/scripts/fetch-vcredist.py" "$build/vcredist"
for exe_dir in "$stage/native" "$stage/engines"; do
  cp "$build/vcredist/msvcp140.dll" "$build/vcredist/vcruntime140.dll" "$build/vcredist/vcruntime140_1.dll" "$exe_dir/"
done

echo "==> Embedded Python and pinned wheels"
download_dir="$build/downloads"
mkdir -p "$download_dir"
fetch() {
  local name="$1" url="$2" want="$3" file="$4"
  local dir="$download_dir/$name"
  mkdir -p "$dir"
  curl -fsSL --retry 3 -o "$dir/$file" "$url"
  local got
  got="$(python3 - "$dir/$file" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        h.update(chunk)
print(h.hexdigest())
PY
)"
  if [ "$got" != "$want" ]; then
    echo "error: SHA-256 mismatch for $file" >&2
    echo "  expected $want" >&2
    echo "  got      $got" >&2
    exit 1
  fi
}
python_zip="python-3.12.10-embed-amd64.zip"
fetch python-embed "https://www.python.org/ftp/python/3.12.10/$python_zip" \
  4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3 "$python_zip"

declare -a wheel_names wheel_urls wheel_hashes
add_wheel() {
  wheel_names+=("$1"); wheel_urls+=("$2"); wheel_hashes+=("$3")
}
add_wheel cryptography-51.0.1-cp39-abi3-win_amd64.whl \
  "https://files.pythonhosted.org/packages/ce/c6/45e5c33ea2d06740f297fb44a351cf9b8d1bc8d633bff45c66716ee7b149/cryptography-51.0.1-cp39-abi3-win_amd64.whl" \
  f2fba05f966c2b3e7f04b7978ffaf79c6c857d1535b8345968bd81958ff3f89b
add_wheel cffi-2.1.1-cp312-cp312-win_amd64.whl \
  "https://files.pythonhosted.org/packages/d9/79/615cc094e2fb508cade7de88d3b4f6c4ec2bab695c97bce9153dc65aadf5/cffi-2.1.1-cp312-cp312-win_amd64.whl" \
  f53e442b08449d42821fa4a4fba000095af9f62742a500f978a9f557ec44339a
add_wheel pycparser-3.12-py3-none-any.whl \
  "https://files.pythonhosted.org/packages/b6/ae/315bbeee126a769cbde43cf4908acb4b40408d8bf8bbf334dd7368d8dadf/pycparser-3.12-py3-none-any.whl" \
  a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e
add_wheel pillow-13.0.0-cp312-cp312-win_amd64.whl \
  "https://files.pythonhosted.org/packages/ff/cd/73a79ecdc822076002eb24b5e1e4a530b0bb5310fcb6d239abbec877110b/pillow-13.0.0-cp312-cp312-win_amd64.whl" \
  ff3fe9eb621fbb9db4c4be33ab946f6bac5f98ab50ca8d3260503653656c961b
add_wheel av-19.1.0-cp312-abi3-win_amd64.whl \
  "https://files.pythonhosted.org/packages/6b/d0/e684dc38aa450adc3734d3fd757d331728a90cb3e14812199ab874b7ed5d/av-19.1.0-cp312-abi3-win_amd64.whl" \
  08f65c244f6101d295d0562d7fccec842322c6835559054408d5a07a47b85bd7
add_wheel zstandard-0.26.0-cp312-cp312-win_amd64.whl \
  "https://files.pythonhosted.org/packages/64/ad/2984cd6fcb24fedfe84e6180c775b4021d4dc3fec2b046aeb648211ee09d/zstandard-0.26.0-cp312-cp312-win_amd64.whl" \
  9e8bab3f46895deceff6f1476d06023c691ba4915d3b40f593a93af30621212a
add_wheel lz4-4.4.5-cp312-cp312-win_amd64.whl \
  "https://files.pythonhosted.org/packages/a5/0b/a54cd7406995ab097fceb907c7eb13a6ddd49e0b231e448f1a81a50af65c/lz4-4.4.5-cp312-cp312-win_amd64.whl" \
  713a777de88a73425cf08eb11f742cd2c98628e79a8673d6a52e3c5f0c116f33
for i in "${!wheel_names[@]}"; do
  fetch "wheel-$i" "${wheel_urls[$i]}" "${wheel_hashes[$i]}" "${wheel_names[$i]}"
done

wheels=()
for i in "${!wheel_names[@]}"; do wheels+=("$download_dir/wheel-$i/${wheel_names[$i]}"); done
python3 - "$stage/python" "$download_dir/python-embed/$python_zip" "${wheels[@]}" <<'PY'
import os, sys, zipfile, pathlib, shutil
target = pathlib.Path(sys.argv[1]).resolve()

def extract_zip(archive_path, dest):
    dest = pathlib.Path(dest).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            rel = pathlib.PurePosixPath(name)
            if rel.is_absolute() or ".." in rel.parts:
                raise SystemExit("unsafe archive member: %s" % name)
            out = (dest / pathlib.Path(*rel.parts)).resolve()
            if not str(out).startswith(str(dest) + os.sep) and out != dest:
                raise SystemExit("archive member escapes target: %s" % name)
            out.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)

extract_zip(sys.argv[2], target)
site = target / "Lib" / "site-packages"
site.mkdir(parents=True, exist_ok=True)
for wheel in sys.argv[3:]:
    extract_zip(wheel, site)
pth = target / "python312._pth"
pth.write_text("python312.zip\n.\nLib\\site-packages\nimport site\n", encoding="utf-8")
PY

echo "==> Runner files"
cp "$root/tools/pc_bench/bench_runner.py" "$stage/runner/"
cp "$root/tools/pc_bench/win_support.py" "$stage/runner/"
cp "$root/tools/pc_bench/decode_check.py" "$stage/runner/"
cp "$root/tools/pc_bench/copy_part.py" "$stage/runner/"
cp "$root/tools/latency_lab.py" "$root/tools/lab_model.py" "$root/tools/lab_scene.py" "$stage/runner/"
cp "$root/tools/drag_picture.py" "$root/tools/stream_check.py" "$stage/runner/"
cp "$root/tools/read_windows_bench.py" "$stage/runner/"
cp "$root/tools/probe.py" "$stage/runner/probe.py"
cp "$root/tools/pc_bench/Run-Sidetab-Bench.cmd" "$stage/Run-Sidetab-Bench.cmd"
cp "$root/tools/pc_bench/README.txt" "$stage/README.txt"
# Normalise the entry to CRLF for cmd.exe.
python3 - "$stage/Run-Sidetab-Bench.cmd" <<'PY'
import sys
p = sys.argv[1]
data = open(p, "rb").read().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
open(p, "wb").write(data)
PY

echo "==> Zipping $zip_out"
mkdir -p "$(dirname "$zip_out")"
python3 - "$build/stage" "$zip_out" <<'PY'
import os, sys, zipfile
root, out = sys.argv[1], sys.argv[2]
if os.path.exists(out):
    os.remove(out)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
    for base, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        for name in files:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root)
            archive.write(full, rel)
PY
echo "==> Built $zip_out ($(python3 -c 'import os,sys; print(os.path.getsize(sys.argv[1]))' "$zip_out") bytes)"
