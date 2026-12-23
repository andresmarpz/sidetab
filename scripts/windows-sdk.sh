# shellcheck shell=bash
# Source this on macOS or Linux to build for Windows: it fetches the Microsoft CRT and Windows SDK
# once with xwin and points clang and lld-link at them. Needs `lld`, `llvm` and `xwin`.
sdk="${SIDETAB_WINDOWS_SDK:-$HOME/.cache/sidetab-xwin/splat}"
if [ ! -d "$sdk/sdk/lib" ]; then
  if ! command -v xwin >/dev/null 2>&1 && [ -x "$HOME/.local/bin/xwin" ]; then
    export PATH="$HOME/.local/bin:$PATH"
  fi
  if ! command -v xwin >/dev/null 2>&1; then
    echo "error: xwin is missing; run scripts/install-xwin.sh (or brew install xwin)" >&2
    return 1
  fi
  xwin --accept-license --cache-dir "$(dirname "$sdk")/cache" --arch x86_64 splat --output "$sdk"
fi
for tool in lld llvm; do
  if [ -d "/opt/homebrew/opt/$tool/bin" ]; then
    export PATH="/opt/homebrew/opt/$tool/bin:$PATH"
  fi
done
if ! command -v llvm-rc >/dev/null 2>&1; then
  for dir in $(printf '%s\n' /usr/lib/llvm-*/bin | sort -V -r); do
    if [ -x "$dir/llvm-rc" ]; then
      export PATH="$dir:$PATH"
      break
    fi
  done
fi
if ! command -v lld-link >/dev/null 2>&1; then
  for dir in $(printf '%s\n' /usr/lib/llvm-*/bin | sort -V -r); do
    if [ -x "$dir/lld-link" ]; then
      export PATH="$dir:$PATH"
      break
    fi
  done
fi
export SIDETAB_WINDOWS_SDK="$sdk"
export LIB="$sdk/crt/lib/x86_64;$sdk/sdk/lib/ucrt/x86_64;$sdk/sdk/lib/um/x86_64"
export INCLUDE="$sdk/crt/include;$sdk/sdk/include/ucrt;$sdk/sdk/include/um;$sdk/sdk/include/shared"
