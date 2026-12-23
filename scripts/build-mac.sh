#!/usr/bin/env bash
# Builds the engine and the panel with Blood, assembles and signs dist/Sidetab.app, then installs
# it in ~/Applications (so Spotlight, Raycast and Launchpad find it). Pass --no-install to skip that.
set -euo pipefail

install=true
[ "${1:-}" = "--no-install" ] && install=false

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dist="$root/dist"
build="$dist/build-mac"
bundle="$dist/Sidetab.app"
contents="$bundle/Contents"
macos="$contents/MacOS"
resources="$contents/Resources"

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

export MACOSX_DEPLOYMENT_TARGET=14.0
rm -rf "$build"
mkdir -p "$build"

echo "==> Engine"
(cd "$root/engine" && "$blood" build engine.main --release -o "$build/sidetab-engine")
engine="$build/sidetab-engine"
if [ ! -f "$engine" ]; then
  echo "error: Blood build finished without $engine" >&2
  exit 1
fi

echo "==> Panel"
(cd "$root/app" && "$blood" build panel.main --release -o "$build/sidetab")
binary="$build/sidetab"
if [ ! -f "$binary" ]; then
  echo "error: Blood build finished without $binary" >&2
  exit 1
fi

echo "==> Performance gate"
python="${PYTHON:-$(command -v python3 || true)}"
if [ -z "$python" ]; then
  echo "error: python3 is required for the performance gate" >&2
  exit 1
fi
"$python" "$root/tools/panel_compare.py" --blood "$binary" --gate

echo "==> Bundle"
rm -rf "$bundle"
mkdir -p "$macos" "$resources"
iconset="$(mktemp -d)/Sidetab.iconset"
mkdir -p "$iconset"
for size in 16 32 128 256 512; do
  rsvg-convert -w $size -h $size "$root/brand/app-icon.svg" -o "$iconset/icon_${size}x${size}.png"
  rsvg-convert -w $((size * 2)) -h $((size * 2)) "$root/brand/app-icon.svg" -o "$iconset/icon_${size}x${size}@2x.png"
done
iconutil -c icns "$iconset" -o "$resources/Sidetab.icns"
cp "$root/LICENSE" "$resources/LICENSE.txt"
cp "$root/engine/Sources/CZstd/LICENSE" "$resources/Zstandard.txt"
mkdir -p "$resources/fonts"
cp "$root/app/fonts/Inter-Regular.ttf" "$root/app/fonts/Inter-Medium.ttf" "$root/app/fonts/Inter-SemiBold.ttf" "$root/app/fonts/Inter-LICENSE.txt" "$resources/fonts/"
cp "$binary" "$macos/sidetab"
cp "$engine" "$macos/sidetab-engine"
if [ -f "$dist/sidetab.apk" ]; then
  cp "$dist/sidetab.apk" "$resources/sidetab.apk"
  echo "    bundled sidetab.apk"
else
  echo "    no dist/sidetab.apk; run scripts/build-android.sh to bundle the tablet app"
fi

cat > "$contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleIdentifier</key>
	<string>com.andresmarpz.sidetab</string>
	<key>CFBundleName</key>
	<string>Sidetab</string>
	<key>CFBundleDisplayName</key>
	<string>Sidetab</string>
	<key>CFBundleIconFile</key>
	<string>Sidetab</string>
	<key>LSApplicationCategoryType</key>
	<string>public.app-category.utilities</string>
	<key>CFBundleExecutable</key>
	<string>sidetab</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>0.2.0</string>
	<key>CFBundleVersion</key>
	<string>2</string>
	<key>LSMinimumSystemVersion</key>
	<string>14.0</string>
	<key>NSHighResolutionCapable</key>
	<true/>
</dict>
</plist>
PLIST

echo "==> Login item"
agents="$contents/Library/LaunchAgents"
mkdir -p "$agents"
cat > "$agents/com.andresmarpz.sidetab.login.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>Label</key>
	<string>com.andresmarpz.sidetab.login</string>
	<key>BundleProgram</key>
	<string>Contents/MacOS/sidetab</string>
	<key>ProgramArguments</key>
	<array>
		<string>sidetab</string>
		<string>--login</string>
	</array>
	<key>RunAtLoad</key>
	<true/>
	<key>AssociatedBundleIdentifiers</key>
	<array>
		<string>com.andresmarpz.sidetab</string>
	</array>
</dict>
</plist>
PLIST
plutil -lint "$contents/Info.plist"
plutil -lint "$agents/com.andresmarpz.sidetab.login.plist"

echo "==> Sign"
# A stable identity keeps macOS privacy approvals across rebuilds; ad-hoc signatures change
# every build, so macOS treats each build as a new app. Create one with make-signing-cert.sh.
identity="${SIDETAB_SIGN_IDENTITY:-Sidetab Local Signing}"
if [ "$identity" = "none" ] || [ "$identity" = "-" ]; then
  identity="-"
elif ! security find-certificate -c "$identity" >/dev/null 2>&1; then
  echo "warning: no \"$identity\" signing identity (run scripts/make-signing-cert.sh); signing ad-hoc," >&2
  echo "         so macOS asks for Screen Recording again after every rebuild" >&2
  identity="-"
fi
codesign --force -s "$identity" --identifier com.andresmarpz.sidetab.engine "$contents/MacOS/sidetab-engine"
codesign --force -s "$identity" "$bundle"

echo "==> $bundle"

if [ "$install" = true ]; then
  target="$HOME/Applications/Sidetab.app"
  echo "==> Install $target"
  osascript -e 'tell application id "com.andresmarpz.sidetab" to quit' >/dev/null 2>&1 || true
  pkill -f "Sidetab.app/Contents/MacOS/sidetab" 2>/dev/null || true
  sleep 1
  mkdir -p "$HOME/Applications"
  rm -rf "$target"
  ditto "$bundle" "$target"
  /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$target" >/dev/null 2>&1 || true
  echo "    open it from Spotlight or Raycast, or: open \"$target\""
fi
