#!/usr/bin/env bash
# Builds the engine and the app, then assembles and signs dist/Sidetab.app.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dist="$root/dist"
bundle="$dist/Sidetab.app"
contents="$bundle/Contents"
macos="$contents/MacOS"
resources="$contents/Resources"

echo "==> Engine"
(cd "$root/engine" && swift build -c release)
engine="$root/engine/.build/release/sidetab-engine"
if [ ! -f "$engine" ]; then
  echo "error: swift build finished without $engine" >&2
  exit 1
fi

echo "==> App"
(cd "$root/app" && cargo build --release)
binary="$root/app/target/release/sidetab"
if [ ! -f "$binary" ]; then
  echo "error: cargo build finished without $binary" >&2
  exit 1
fi

echo "==> Bundle"
rm -rf "$bundle"
mkdir -p "$macos" "$resources"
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
	<key>CFBundleExecutable</key>
	<string>sidetab</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>0.1</string>
	<key>CFBundleVersion</key>
	<string>1</string>
	<key>LSMinimumSystemVersion</key>
	<string>14.0</string>
	<key>NSHighResolutionCapable</key>
	<true/>
</dict>
</plist>
PLIST

echo "==> Sign"
codesign --force --deep -s - "$bundle"

echo "==> $bundle"
