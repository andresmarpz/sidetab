#!/usr/bin/env bash
# Builds the desktop panel with the macOS fast-glyph/frame patch from tools/patches applied in a
# temporary workspace. Plain `blood check` and tests keep using the locked stock ui package.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
blood="${BLOOD:-$(command -v blood || echo "$HOME/.blood/bin/blood")}"
out=""
target=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="${2:-}"; shift 2 ;;
    --target) target="${2:-}"; shift 2 ;;
    *) echo "usage: $0 -o OUTPUT [--target TRIPLE]" >&2; exit 2 ;;
  esac
done
if [ -z "$out" ]; then echo "usage: $0 -o OUTPUT [--target TRIPLE]" >&2; exit 2; fi
if [ ! -x "$blood" ]; then echo "error: Blood not found at $blood" >&2; exit 1; fi
case "$out" in /*) ;; *) out="$PWD/$out" ;; esac
mkdir -p "$(dirname "$out")"

work="$(mktemp -d "${TMPDIR:-/tmp}/sidetab-panel-build.XXXXXX")"
cleanup() { rm -rf "$work"; }
trap cleanup EXIT

# Copy the app and shared core without local build caches.
(tar -cf - -C "$root" --exclude='.blood' --exclude='target' core app) | tar -xf - -C "$work"

python3 - "$root" "$work" <<'PY'
import os, re, shutil, sys
root, work = sys.argv[1], sys.argv[2]
lock = open(os.path.join(root, "package.lock"), encoding="utf-8").read()
wanted = {"abi", "ui", "ui.app", "ui.authority", "ui.doc", "ui.handoff", "ui.render_plan", "ui.tokens"}
dirs = []
for match in re.finditer(r"LockedDep\s*\{(.*?)\}", lock, re.S):
    block = match.group(1)
    name = re.search(r'name:\s*"([^"]+)"', block)
    h = re.search(r'hash:\s*"blake3:([0-9a-f]+)"', block)
    path = re.search(r'path:\s*"([^"]+)"', block)
    if not (name and h and path) or name.group(1) not in wanted:
        continue
    hash_name = h.group(1)
    source = None
    for base in (os.path.join(root, ".blood", "pkgs"), os.path.expanduser("~/.cache/blood/pkgs")):
        candidate = os.path.join(base, hash_name)
        if os.path.isdir(candidate):
            source = candidate
            break
    if not source:
        raise SystemExit("missing locked package %s (%s); run blood pkg fetch" % (name.group(1), hash_name))
    dirs.append((source, path.group(1)))
for source, rel in dirs:
    dest = os.path.join(work, rel)
    if rel == "pkg/ui":
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copytree(source, dest, symlinks=True)
    else:
        os.makedirs(dest, exist_ok=True)
        for entry in os.listdir(source):
            src = os.path.join(source, entry)
            dst = os.path.join(dest, entry)
            if os.path.isdir(src):
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst)

members = ["core", "app", "pkg/abi", "pkg/ui", "pkg/ui/app", "pkg/ui/authority",
           "pkg/ui/doc", "pkg/ui/handoff", "pkg/ui/render_plan", "pkg/ui/tokens"]
with open(os.path.join(work, "workspace.blood"), "w", encoding="utf-8") as f:
    f.write("Workspace { members: [" + ", ".join('"%s"' % m for m in members) + "] }\n")
with open(os.path.join(work, "package.lock"), "w", encoding="utf-8") as f:
    f.write('''Lock {
  deps: [
    LockedDep {
      name: "tls"
      url: "https://github.com/anomalyco/blood.git"
      version: "0.1.0"
      ref: "refs/tags/v0.0.19"
      commit: "2d107f137191b2c89b36998034017627a48fbf34"
      hash: "blake3:f06aba0b3034235ea78c944cfdff9bde10d9b826d486ea9fab8526b195b26ad3"
      path: "pkg/tls"
      test_only: true
      caps: [.Fs]
    }
  ]
}
''')

manifest = os.path.join(work, "app", "package.blood")
text = open(manifest, encoding="utf-8").read()
text = text.replace('Dep { name: "ui", source: .Blood, allow_ffi: true, allow_callbacks: ["blood_ui_live_relayout_cb"] }',
                    'Dep { name: "ui", allow_ffi: true }')
text = text.replace('Dep { name: "ui.app", source: .Blood, allow_ffi: true }', 'Dep { name: "ui.app" }')
text = text.replace('Dep { name: "ui.tokens", source: .Blood }', 'Dep { name: "ui.tokens" }')
open(manifest, "w", encoding="utf-8").write(text)
PY

patch -s -d "$work/pkg/ui" -p1 < "$root/tools/patches/ui_mac_fast.patch"

if [ "$(uname -s)" = "Darwin" ]; then
  gen="$work/gen_ui_glyphs"
  clang -O2 -fobjc-arc -x objective-c "$root/tools/gen_ui_glyphs.c" \
    -framework Foundation -framework CoreText -framework CoreGraphics -o "$gen"
  (cd "$root" && "$gen" "$work/pkg/ui/mac/ui_glyph_cache.inc")
else
  echo "note: skipping macOS glyph preprocessing on $(uname -s)" >&2
fi

build_args=(build panel.main --release -o "$out")
if [ -n "$target" ]; then build_args+=(--target "$target"); fi
(cd "$work/app" && "$blood" "${build_args[@]}")
if [ ! -f "$out" ]; then echo "error: build finished without $out" >&2; exit 1; fi
echo "ok: built patched panel -> $out"
