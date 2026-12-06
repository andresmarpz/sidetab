#!/usr/bin/env bash
# Builds the present-lab research APK into research/present-lab/dist/presentlab.apk.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
export ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
export PATH="$JAVA_HOME/bin:$ANDROID_HOME/platform-tools:$PATH"

printf 'sdk.dir=%s\n' "$ANDROID_HOME" > "$ROOT/local.properties"

cd "$ROOT"
./gradlew assembleDebug

APK=app/build/outputs/apk/debug/app-debug.apk
if [ ! -f "$APK" ]; then
    echo "no debug APK at $APK" >&2
    exit 1
fi

mkdir -p "$ROOT/dist"
cp "$APK" "$ROOT/dist/presentlab.apk"
echo "Built $ROOT/dist/presentlab.apk"
