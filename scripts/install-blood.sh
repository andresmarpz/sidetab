#!/usr/bin/env bash
# Installs the Blood release that core/ and the Android decoder need. The checksums are pinned here.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
version="$(cat "$root/core/.blood-version")"
target="$HOME/.blood/toolchains/v$version"

case "$(uname -s)-$(uname -m)" in
  Darwin-arm64)
    platform="macos-arm64"
    sha256="7cbb55dae59d7224e2d1fb1c6a204a4d360105c258f7a8a0e463637ced922128"
    ;;
  Linux-x86_64|Linux-amd64)
    platform="linux-x86_64"
    sha256="1ed9c1a22f26a5de04901a0cd2ac4e5dc86fc74dc1151231d30cc01f88a1b9c8"
    ;;
  Linux-aarch64|Linux-arm64)
    platform="linux-arm64"
    sha256="248d179c4d42c238a05ab8508b5de2c9ee32782290532274e8056393e46d1e90"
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
