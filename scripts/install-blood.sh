#!/usr/bin/env bash
# Installs the Blood release that core/ needs, for Apple silicon Macs. The checksum is pinned here.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
version="$(cat "$root/core/.blood-version")"
sha256="7cbb55dae59d7224e2d1fb1c6a204a4d360105c258f7a8a0e463637ced922128"
target="$HOME/.blood/toolchains/v$version"

if [ -x "$target/blood" ]; then
  echo "Blood $version is already in $target"
else
  staging="$(mktemp -d)"
  trap 'rm -rf "$staging"' EXIT
  curl -fsSL --retry 3 -o "$staging/blood.tar.gz" \
    "https://github.com/anomalyco/blood/releases/download/v$version/blood-$version-macos-arm64.tar.gz"
  echo "$sha256  $staging/blood.tar.gz" | shasum -a 256 -c -
  mkdir "$staging/blood"
  tar -xzf "$staging/blood.tar.gz" -C "$staging/blood"
  mkdir -p "$(dirname "$target")"
  mv "$staging/blood" "$target"
fi
mkdir -p "$HOME/.blood/bin"
[ -e "$HOME/.blood/bin/blood" ] || ln -s "$target/blood" "$HOME/.blood/bin/blood"
