#!/usr/bin/env bash
# Installs the Blood release that core/ and the Android decoder need. The checksums are pinned here.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
version="$(cat "$root/core/.blood-version")"
target="$HOME/.blood/toolchains/v$version"

case "$(uname -s)-$(uname -m)" in
  Darwin-arm64)
    platform="macos-arm64"
    sha256="37dc883a2d77a5331526331da3afc10ed796ebaae739c5d676e05614f3cd4d92"
    ;;
  Linux-x86_64|Linux-amd64)
    platform="linux-x86_64"
    sha256="84c56ebaf9043debfb346ecb1e1463bfe58f95ad533884f2b26b890d7d7d91c7"
    ;;
  Linux-aarch64|Linux-arm64)
    platform="linux-arm64"
    sha256="0a743a752bc9577bb88f3b4a73ca159025f5397d893754c868adaec1799b280c"
    ;;
  *)
    echo "error: Blood $version has no release for $(uname -s) $(uname -m)" >&2
    exit 1
    ;;
esac

if [ -x "$target/blood" ]; then
  echo "Blood $version is already in $target"
else
  staging="$(mktemp -d)"
  trap 'rm -rf "$staging"' EXIT
  curl -fsSL --retry 3 -o "$staging/blood.tar.gz" \
    "https://github.com/anomalyco/blood/releases/download/v$version/blood-$version-$platform.tar.gz"
  if command -v sha256sum >/dev/null 2>&1; then
    echo "$sha256  $staging/blood.tar.gz" | sha256sum -c -
  else
    echo "$sha256  $staging/blood.tar.gz" | shasum -a 256 -c -
  fi
  mkdir "$staging/blood"
  tar -xzf "$staging/blood.tar.gz" -C "$staging/blood"
  mkdir -p "$(dirname "$target")"
  mv "$staging/blood" "$target"
fi
mkdir -p "$HOME/.blood/bin"
[ -e "$HOME/.blood/bin/blood" ] || ln -s "$target/blood" "$HOME/.blood/bin/blood"
