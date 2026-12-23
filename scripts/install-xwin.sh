#!/usr/bin/env bash
# Installs the pinned xwin release used to fetch the Windows CRT and SDK for cross builds.
set -euo pipefail

version="0.10.0"
target="$HOME/.local/bin/xwin"

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64|Linux-amd64)
    asset="xwin-$version-x86_64-unknown-linux-musl.tar.gz"
    sha256="d870eb4b2f390878af6da1ccd3cf321d22fcb72720984853b4be732ae597fc88"
    ;;
  Linux-aarch64|Linux-arm64)
    asset="xwin-$version-aarch64-unknown-linux-musl.tar.gz"
    sha256="6d56d28537a86f37aa3d041318898f25ee3100c6b6ec332ad873c28faf37be23"
    ;;
  *)
    echo "error: xwin has no pinned checksum for $(uname -s) $(uname -m)" >&2
    exit 1
    ;;
esac

if [ -x "$target" ] && [ "$("$target" --version 2>/dev/null || true)" = "xwin $version" ]; then
  echo "xwin $version is already in $target"
else
  staging="$(mktemp -d)"
  trap 'rm -rf "$staging"' EXIT
  curl -fsSL --retry 3 -o "$staging/xwin.tar.gz" \
    "https://github.com/Jake-Shadle/xwin/releases/download/$version/$asset"
  if command -v sha256sum >/dev/null 2>&1; then
    echo "$sha256  $staging/xwin.tar.gz" | sha256sum -c -
  else
    echo "$sha256  $staging/xwin.tar.gz" | shasum -a 256 -c -
  fi
  tar -xzf "$staging/xwin.tar.gz" -C "$staging" --strip-components=1
  mkdir -p "$(dirname "$target")"
  mv "$staging/xwin" "$target"
  chmod +x "$target"
fi
