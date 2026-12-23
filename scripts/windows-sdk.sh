# Source this on macOS or Linux to build for Windows: it fetches the Microsoft CRT and Windows SDK
# once with xwin and points clang and lld-link at them. Needs `lld`, `llvm` and `xwin`.
sdk="${SIDETAB_WINDOWS_SDK:-$HOME/.cache/sidetab-xwin/splat}"
if [ ! -d "$sdk/sdk/lib" ]; then
  xwin --accept-license --cache-dir "$(dirname "$sdk")/cache" --arch x86_64 splat --output "$sdk"
fi
for tool in lld llvm; do
  [ -d "/opt/homebrew/opt/$tool/bin" ] && export PATH="/opt/homebrew/opt/$tool/bin:$PATH"
done
export LIB="$sdk/crt/lib/x86_64;$sdk/sdk/lib/ucrt/x86_64;$sdk/sdk/lib/um/x86_64"
export INCLUDE="$sdk/crt/include;$sdk/sdk/include/ucrt;$sdk/sdk/include/um;$sdk/sdk/include/shared"
