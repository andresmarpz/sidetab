#!/usr/bin/env bash
# Cross-builds the Windows engine and panel with Blood from macOS or Linux and assembles
# dist/Sidetab-windows-x64.zip with the same layout as the old PowerShell build.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dist="$root/dist"
build="$dist/build-windows"
stage="$dist/Sidetab-windows-x64"
zip="$dist/Sidetab-windows-x64.zip"

blood="${BLOOD:-$(command -v blood || echo "$HOME/.blood/bin/blood")}"
if [ ! -x "$blood" ]; then
  echo "error: Blood is missing; run scripts/install-blood.sh first" >&2
  exit 1
fi
version="$(cat "$root/core/.blood-version")"
found="$("$blood" --version | awk '{print $2}')"
if [ "$found" != "$version" ]; then
  echo "error: Blood $found is installed, but the project needs $version (pre-1.0 releases break each other)" >&2
  exit 1
fi

# shellcheck source-path=SCRIPTDIR
source "$root/scripts/windows-sdk.sh"
sdk="$SIDETAB_WINDOWS_SDK"

clang_bin="$(command -v clang || true)"
if [ -z "$clang_bin" ]; then
  echo "error: clang is missing; install LLVM (macOS: brew install llvm; Ubuntu: apt install clang llvm)" >&2
  exit 1
fi
llvm_rc="$(dirname "$clang_bin")/llvm-rc"
if [ ! -x "$llvm_rc" ]; then
  llvm_rc="$(command -v llvm-rc || true)"
fi
if [ -z "$llvm_rc" ] || [ ! -x "$llvm_rc" ]; then
  echo "error: llvm-rc is missing; install LLVM (macOS: brew install llvm; Ubuntu: apt install llvm)" >&2
  exit 1
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required" >&2
  exit 1
fi

rm -rf "$build"
mkdir -p "$build"

echo "==> Resources"
(cd "$root/app/windows" && "$llvm_rc" /fo "$build/sidetab.res" /I . sidetab.rc)

# Blood 0.0.19 only whitelists INCLUDE headers for external packages when the host is Windows.
# On a cross build its SDK-root whitelist reads BLOOD_MUSL_SYSROOT; point it at symlinks to the
# xwin include dirs so the ui package's C headers pass the external-package check.
sysroot="$build/sysroot"
mkdir -p "$sysroot/usr/local" "$sysroot/System/Library" "$sysroot/Library"
ln -s "$sdk/crt/include" "$sysroot/usr/include"
ln -s "$sdk/sdk/include/ucrt" "$sysroot/usr/local/include"
ln -s "$sdk/sdk/include/um" "$sysroot/include"
ln -s "$sdk/sdk/include/shared" "$sysroot/System/Library/Frameworks"
ln -s "$sdk/sdk/include/shared" "$sysroot/System/Library/SubFrameworks"
ln -s "$sdk/sdk/include/shared" "$sysroot/Library/Frameworks"
export BLOOD_MUSL_SYSROOT="$sysroot"

# Blood's manifest does not allow linker flags or extra .res inputs, so a thin clang wrapper
# swaps Blood's synthesized resource file for app/windows/sidetab.res and selects the GUI
# subsystem for the panel.
wrapper="$build/cc-wrapper.sh"
cat > "$wrapper" <<'EOF'
#!/bin/sh
link=1
for a in "$@"; do
  case "$a" in
    -c|-E|-S|-###|--version|-dumpmachine) link=0 ;;
  esac
done
if [ "$link" = 1 ] && [ -n "${SIDETAB_LINK_RES:-}" ]; then
  for a in "$@"; do
    case "$a" in
      @*)
        python3 - "$SIDETAB_LINK_RES" "${a#@}" <<'PY'
import sys
res, path = sys.argv[1], sys.argv[2]
lines = open(path).read().splitlines()
replaced = False
out = []
for line in lines:
    if line.strip().endswith("blood-embed.res"):
        out.append(res)
        replaced = True
    else:
        out.append(line)
if not replaced:
    out.append(res)
open(path, "w").write("\n".join(out) + "\n")
PY
        ;;
    esac
  done
  exec "$SIDETAB_REAL_CLANG" "$@" -Wl,/SUBSYSTEM:WINDOWS -Wl,/ENTRY:mainCRTStartup -Wl,/MANIFEST:NO
fi
exec "$SIDETAB_REAL_CLANG" "$@"
EOF
chmod +x "$wrapper"
export SIDETAB_REAL_CLANG="$clang_bin"
export BLOOD_CC="$wrapper"

echo "==> Engine"
(cd "$root/engine" && "$blood" build engine.main --release --opt s --lto full --target x86_64-pc-windows-msvc -o "$build/sidetab-engine.exe")
engine="$build/sidetab-engine.exe"
if [ ! -f "$engine" ]; then
  echo "error: Blood build finished without $engine" >&2
  exit 1
fi

echo "==> Panel"
(cd "$root/app" && SIDETAB_LINK_RES="$build/sidetab.res" "$blood" build panel.main --release --target x86_64-pc-windows-msvc -o "$build/sidetab.exe")
binary="$build/sidetab.exe"
if [ ! -f "$binary" ]; then
  echo "error: Blood build finished without $binary" >&2
  exit 1
fi

echo "==> Panel check"
(cd "$root/tools/panel_check" && "$blood" build panel_check.main --release --target x86_64-pc-windows-msvc -o "$build/panel_check.exe")
panel_check="$build/panel_check.exe"
if [ ! -f "$panel_check" ]; then
  echo "error: Blood build finished without $panel_check" >&2
  exit 1
fi

echo "==> Visual C++ runtime"
python3 "$root/scripts/fetch-vcredist.py" "$build"

echo "==> Staging dist/Sidetab-windows-x64.zip"
rm -rf "$stage" "$zip"
mkdir -p "$stage"
cp "$binary" "$engine" "$stage/"
cp "$build/msvcp140.dll" "$build/vcruntime140.dll" "$build/vcruntime140_1.dll" "$stage/"
mkdir -p "$stage/fonts"
cp "$root/app/fonts/Inter-Regular.ttf" "$root/app/fonts/Inter-Medium.ttf" "$root/app/fonts/Inter-SemiBold.ttf" "$root/app/fonts/Inter-LICENSE.txt" "$stage/fonts/"
cp "$root/scripts/install-windows.ps1" "$root/scripts/uninstall-windows.ps1" "$stage/"
cp "$root/LICENSE" "$stage/LICENSE.txt"
cp "$root/licenses/Zstandard.txt" "$stage/Zstandard.txt"

if [ -f "$dist/sidetab.apk" ]; then
  cp "$dist/sidetab.apk" "$stage/sidetab.apk"
  echo "    bundled sidetab.apk"
else
  echo "warning: dist/sidetab.apk not found; run scripts/build-android.sh first to bundle the tablet app" >&2
fi

cat > "$stage/README.txt" <<'EOF'
Sidetab for Windows (x64)
=========================

Contents
--------
- sidetab.exe         Desktop app (system tray / controls)
- sidetab-engine.exe  Host streaming engine (spawned by sidetab.exe)
- vcruntime140.dll    Microsoft Visual C++ runtime (included)
- vcruntime140_1.dll  Microsoft Visual C++ runtime (included)
- msvcp140.dll        Microsoft Visual C++ runtime (included)
- sidetab.apk         Android tablet app (install via adb install sidetab.apk)
- fonts\              Bundled Inter UI fonts
- install-windows.ps1 Installs Sidetab for this user (Start menu, Settings > Apps)

0. Install (no administrator rights)
------------------------------------
  powershell -ExecutionPolicy Bypass -File install-windows.ps1 -Launch

Then open Sidetab from Start like any app. Run it again to update.

1. Install the Virtual Display Driver (one-time)
------------------------------------------------
Sidetab uses the open-source, signed Virtual Display Driver (MIT):

  https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest

Download and run the VirtualDriverControl portable .exe (recommended) and click
"Download & install" on the Dashboard, or install via WinGet:

  winget install VirtualDrivers.Virtual-Display-Driver

Sidetab never installs drivers silently.

2. Allow Sidetab through Windows Firewall (Wi-Fi)
-------------------------------------------------
On first run, allow sidetab-engine.exe on Private networks (TCP port 7878) when
prompted by Windows Defender Firewall. Public networks should remain unchecked.

3. Connect your tablet
----------------------
- USB: enable USB debugging on the tablet and plug it in. sidetab.exe runs
  `adb reverse tcp:7878 tcp:7878` automatically and pairs over the cable.
- Wi-Fi: ensure PC and tablet are on the same local network. Select this PC
  on the tablet and confirm the 6-digit pairing code shown on both screens.

Settings and identity keys are stored in %APPDATA%\Sidetab.
EOF

python3 - "$stage" "$zip" <<'PY'
import os, sys, zipfile
stage, out = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
    for name in sorted(os.listdir(stage)):
        archive.write(os.path.join(stage, name), name)
PY
rm -rf "$stage"

echo "==> Built $zip"
