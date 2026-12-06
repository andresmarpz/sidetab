#!/usr/bin/env bash
# Creates the release signing keystore for the Android tablet app and the properties file that
# android/app/build.gradle.kts reads. Both live in ~/.config/sidetab, never in the repo. Back
# them up: without the same key a new APK cannot update an installed tablet.
set -euo pipefail

DIR="$HOME/.config/sidetab"
PROPS="$DIR/keystore.properties"
STORE="$DIR/release.keystore"

if [ -f "$PROPS" ]; then
    echo "Release keystore already set up: $PROPS"
    exit 0
fi

if [ -f "$STORE" ]; then
    echo "refusing to overwrite an existing keystore; restore keystore.properties from your backup" >&2
    exit 1
fi

mkdir -p "$DIR"
chmod 700 "$DIR"
umask 077

KEYTOOL=""
if [ -n "${JAVA_HOME:-}" ] && [ -x "$JAVA_HOME/bin/keytool" ]; then
    KEYTOOL="$JAVA_HOME/bin/keytool"
elif command -v keytool >/dev/null 2>&1; then
    KEYTOOL="$(command -v keytool)"
else
    echo "keytool not found; install a JDK or set JAVA_HOME" >&2
    exit 1
fi

if ! command -v openssl >/dev/null 2>&1; then
    echo "openssl not found; it is needed to generate the keystore password" >&2
    exit 1
fi

# Everything is written to temp files and moved into place at the end, so a failed or interrupted
# run never leaves a keystore without the properties file that holds its password (which would
# make every later run refuse to continue).
cleanup() {
    rm -f "$STORE.tmp" "$PROPS.tmp"
}
trap cleanup EXIT
rm -f "$STORE.tmp" "$PROPS.tmp"

SIDETAB_KEYSTORE_PASS="$(openssl rand -base64 24)"
export SIDETAB_KEYSTORE_PASS

# :env keeps the password out of ps. PKCS12 requires the same password for store and key.
"$KEYTOOL" -genkeypair -keystore "$STORE.tmp" -storetype PKCS12 -alias sidetab \
    -keyalg RSA -keysize 4096 -validity 10000 -dname "CN=Sidetab" \
    -storepass:env SIDETAB_KEYSTORE_PASS -keypass:env SIDETAB_KEYSTORE_PASS

cat > "$PROPS.tmp" <<EOF
storeFile=$STORE
storePassword=$SIDETAB_KEYSTORE_PASS
keyAlias=sidetab
keyPassword=$SIDETAB_KEYSTORE_PASS
EOF
chmod 600 "$STORE.tmp" "$PROPS.tmp"
# No interruption between the two moves, or the EXIT trap could delete the only password copy.
trap '' INT TERM HUP
mv "$STORE.tmp" "$STORE"
mv "$PROPS.tmp" "$PROPS"
trap - EXIT

cat <<EOF
Release keystore: $STORE
Release properties: $PROPS

Back up BOTH files now, for example in a password manager. If they are lost, future APKs cannot
update installed tablets and every user must uninstall, losing their pairings.
EOF
