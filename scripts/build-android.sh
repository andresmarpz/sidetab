#!/usr/bin/env bash
# Builds the Android tablet app as a signed release apk into dist/sidetab.apk.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/platform-tools:$PATH"

printf 'sdk.dir=%s\n' "$ANDROID_HOME" > "$ROOT/android/local.properties"

# Blood's std.compress.zstd Android build needs NDK r29's clang 21; r27 is too old.
ndk_version="29.0.14206865"
if [ -z "${ANDROID_NDK_HOME:-}" ]; then
    export ANDROID_NDK_HOME="$ANDROID_HOME/ndk/$ndk_version"
fi
if [ ! -d "$ANDROID_NDK_HOME" ] || ! grep -Eq '^Pkg\.Revision = 29\.' "$ANDROID_NDK_HOME/source.properties" 2>/dev/null; then
    echo "error: Android NDK 29 is required at $ANDROID_NDK_HOME (Blood's Android zstd decoder needs clang 21, which NDK 29 ships; NDK 27 fails to build)." >&2
    echo "Install it with: sdkmanager \"ndk;$ndk_version\" and leave ANDROID_NDK_HOME unset or point it at that NDK." >&2
    exit 1
fi

blood="${BLOOD:-$(command -v blood || echo "$HOME/.blood/bin/blood")}"
if [ ! -x "$blood" ]; then
    echo "error: Blood is missing; run scripts/install-blood.sh first" >&2
    exit 1
fi

# The region decoder: one JNI cdylib for arm64-v8a only (Blood has no 32-bit ARM or x86-64 Android target).
# Other ABIs load no library, offer no regions in HELLO, and stream video.
jni="$ROOT/android/app/src/main/jniLibs"
rm -rf "$jni"
mkdir -p "$jni/arm64-v8a"
(cd "$ROOT" && "$blood" build tablet --emit cdylib --target android-arm64 --opt 3 --lto thin \
    -o "$jni/arm64-v8a/libsidetab_regions.so")

"$ROOT/scripts/make-android-keystore.sh"

cd "$ROOT/android"
./gradlew assembleRelease testDebugUnitTest

APK=app/build/outputs/apk/release/app-release.apk
if [ ! -f "$APK" ]; then
    echo "no signed release APK; check ~/.config/sidetab/keystore.properties" >&2
    exit 1
fi

mkdir -p "$ROOT/dist"
cp "$APK" "$ROOT/dist/sidetab.apk"

BUILD_TOOLS="$ANDROID_HOME/build-tools/$(ls -1 "$ANDROID_HOME/build-tools" | sort -V | tail -n 1)"
"$BUILD_TOOLS/apksigner" verify --print-certs "$ROOT/dist/sidetab.apk"

echo "Built $ROOT/dist/sidetab.apk (release, signed)"
