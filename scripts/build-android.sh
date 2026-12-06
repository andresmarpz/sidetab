#!/usr/bin/env bash
# Builds the Android tablet app as a signed release apk into dist/sidetab.apk.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/platform-tools:$PATH"

printf 'sdk.dir=%s\n' "$ANDROID_HOME" > "$ROOT/android/local.properties"

# cargo-ndk needs an NDK path; take the newest one installed when the caller named none.
if [ -z "${ANDROID_NDK_HOME:-}" ]; then
    newest_ndk="$(ls -1 "$ANDROID_HOME/ndk" 2>/dev/null | sort -V | tail -n 1 || true)"
    if [ -n "$newest_ndk" ]; then
        export ANDROID_NDK_HOME="$ANDROID_HOME/ndk/$newest_ndk"
    fi
fi

# The region decoder: a JNI cdylib for all three ABIs, packaged from app/src/main/jniLibs.
(cd "$ROOT/android/regions-rs" && cargo ndk -t arm64-v8a -t armeabi-v7a -t x86_64 \
    -o ../app/src/main/jniLibs build --release)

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
