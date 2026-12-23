# Contributing to Sidetab

## Before you start

- Read [docs/architecture.md](docs/architecture.md) for how the pieces fit together.
- Read [docs/protocol.md](docs/protocol.md) before touching anything on the wire. It is a
  contract between the host engine and the Android app.
- For a bug, open an issue with the host OS, tablet model, Android version, transport (USB or
  Wi-Fi) and the steps that reproduce it.
- For a large change, open an issue or a draft pull request first. Small pull requests are much
  easier to review.

## Repository layout

| Path | What it is |
| --- | --- |
| `core/` | Blood package `sidetab`: pure logic shared by the engine, panel, tablet decoder and tests. |
| `engine/` | Blood package `engine`: the macOS and Windows host engine. Native bindings are in `engine/native/`. |
| `app/` | Blood package `panel`: the desktop control panel, built with Blood's `ui`. Windows resources are in `app/windows/`. |
| `android/` | Kotlin Android app. `android/regions/` is its Blood REGION decoder behind JNI. |
| `docs/` | Architecture, protocols, design specs and test vectors. |
| `scripts/` | Build and packaging scripts. |
| `brand/` | Source artwork for the Mac and Windows icons. |
| `tools/` | Protocol probe, fake host, stream checks, benchmarks and vector generators. |
| `research/` | Display and codec experiments with [measured results](research/results/). |
| `dist/` | Build output. Not committed. |

## Development setup

### Blood

Blood is pre-alpha and breaks between releases, so `core/.blood-version` pins one. Install it
once:

```sh
./scripts/install-blood.sh
```

The binary is `~/.blood/bin/blood`; add `~/.blood/bin` to `PATH` or call it directly. Fetch
the pinned packages when needed:

```sh
blood pkg fetch
```

From the repository root, check and test everything:

```sh
blood check
blood lint
blood test --release
```

Check the Windows target as well:

```sh
source scripts/windows-sdk.sh
BLOOD_TARGET=x86_64-pc-windows-msvc blood check
```

The shared test vectors in `docs/test-vectors/` are read by `blood test`; keep them in sync
with `tools/gen_*_vectors.py --check` when you change a policy or codec.

### Build the Mac app

Requirements: macOS 15+ on Apple silicon to build, `librsvg` (`brew install librsvg`), Xcode
Command Line Tools and Blood. The app runs on macOS 14+. To include the tablet installer,
build Android first.

```sh
./scripts/build-mac.sh --no-install
```

The bundle is `dist/Sidetab.app`. Omit `--no-install` to install it in `~/Applications`.

The script builds `engine.main` and `panel.main` with Blood, assembles the bundle and signs it
with the local signing identity. To build and run the engine directly:

```sh
mkdir -p dist/build-mac
(cd engine && blood build engine.main --release -o ../dist/build-mac/sidetab-engine)
dist/build-mac/sidetab-engine --control-stdio --port 7878 --data-dir "$HOME/Library/Application Support/Sidetab"
```

The engine logs to stderr and serves the wire protocol on TCP 7878. The terminal running it
needs Screen Recording permission, because the engine captures the display. For a run without
a real display or tablet, pass `--fake-source`. Use `tools/probe.py` or
`tools/stream_check.py` instead of a live desktop when testing protocol changes.

### Build the Windows app

From macOS or Linux, install `xwin` (`./scripts/install-xwin.sh`), LLVM and lld, then build:

```sh
./scripts/build-windows.sh
```

The script cross-builds `engine.main` and `panel.main` for `x86_64-pc-windows-msvc`, fetches
the Visual C++ runtime, and writes `dist/Sidetab-windows-x64.zip`. On Windows,
`scripts/build-windows.ps1` runs the same script with Git Bash or WSL. The engine can be built
alone from `engine/`:

```sh
source scripts/windows-sdk.sh
mkdir -p dist/build-windows
(cd engine && blood build engine.main --release --target x86_64-pc-windows-msvc -o ../dist/build-windows/sidetab-engine.exe)
```

See [docs/windows.md](docs/windows.md) for the display driver, hardware checklist and known
risks.

### Desktop control panel

The panel is the Blood package `panel` in `app/` (`package.blood`, `app/*.blood` and
`app/native/`). `./scripts/build-mac.sh` and `./scripts/build-windows.sh` build it with the
engine. Tests for state, settings, paths, adb, QR, login and supervision run under
`blood test --release`.

### Android app (Kotlin)

Requirements: JDK 17, Android SDK platform 35, build-tools 35 and NDK 29. The project uses
the Gradle wrapper; do not install Gradle globally.

The region decoder is the Blood package `android/regions` (`tablet`), built as a JNI library
for `arm64-v8a` only. Blood's Android target supports neither 32-bit ARM nor x86-64; on other
ABIs the library is absent, HELLO does not offer regions and the engine streams video.
One-time setup:

```sh
sdkmanager "ndk;29.0.14206865"
```

`scripts/build-android.sh` requires NDK 29 (its clang 21 builds `std.compress.zstd`; NDK 27
fails), finds it at `ANDROID_NDK_HOME` or `$ANDROID_HOME/ndk/29.0.14206865`, removes stale
ABIs, and builds `android/app/src/main/jniLibs/arm64-v8a/libsidetab_regions.so` (not
committed) before Gradle.

```sh
./scripts/build-android.sh
```

The script builds and signs a release APK at `dist/sidetab.apk`. It creates a local signing
key under `~/.config/sidetab/` on first use. Keep it private and back it up. A local build
cannot update an APK signed with a different key.

The region decoder allocation test runs with Blood:

```sh
blood test android/regions/decoder_alloc_tests.blood --engine native --release
```

JVM unit tests cover logic that does not need Android classes; the REGION vectors in
`docs/test-vectors/regions-v1.json` are read from the repository root:

```sh
cd android
./gradlew testDebugUnitTest
```

Test the rest on a device with the fake host below.

### Test tools

The tools are plain Python 3. Install the packages for the probe and stream checks:

```sh
python3 -m venv .venv
.venv/bin/pip install cryptography zstandard lz4 av pillow
```

`ffmpeg` is optional for the probe's decoded-PNG output and required for the fake host's test
pattern. Pillow is optional for the probe's still compositing.

#### Run the protocol checks without a tablet

Start an engine with a fake display and capture source, then run the probe or stream check:

```sh
mkdir -p dist/build-mac
(cd engine && blood build engine.main --release -o ../dist/build-mac/sidetab-engine)
.venv/bin/python tools/stream_check.py --engine dist/build-mac/sidetab-engine \
  --port 7950 --label classic -- --seconds 5
.venv/bin/python tools/stream_check.py --engine dist/build-mac/sidetab-engine \
  --port 7951 --label hybrid -- --hybrid --seconds 5
.venv/bin/python tools/stream_check.py --engine dist/build-mac/sidetab-engine \
  --port 7952 --label stills -- --stills --seconds 5
.venv/bin/python tools/stream_check.py --engine dist/build-mac/sidetab-engine \
  --port 7953 --label regions -- --hybrid --regions --seconds 5
```

`tools/stream_check.py` starts the engine with `--fake-source`, runs `tools/probe.py` and exits
non-zero on a protocol failure or a hung engine. `tools/probe.py` checks the v3 handshake,
CONFIG, frames, tiles, keyframes, stills, dirty rectangles, ACTIVATE/standby, PING/PONG and
touch messages; `--help` lists pairing, standby and tamper options. `tools/interop_v3.py`
tests pairing against a fake host and a real engine.

#### Test the tablet app without a Mac

```sh
.venv/bin/python tools/fakehost.py --port 7880 --tiles 2x2 --stills
adb reverse tcp:7878 tcp:7880
```

Then open Sidetab on the tablet. The fake host sends a test pattern, logs taps, drags, long
presses and scrolls, and reports the tablet's frame rate and RTT. `--help` lists the options,
including resizing and changing the tile grid mid-session.

## Pull requests

1. Fork the repository and create a branch from `main`.
2. Keep the change focused. If it grows past roughly 400 changed lines, split it.
3. Add or update tests where behavior is testable. A test must fail when the behavior it names
   breaks; do not add tests that only mirror the implementation.
4. Run the checks for the components you touched:
   - shared code, engine or panel: `blood check && blood lint && blood test --release`
   - Windows target: `source scripts/windows-sdk.sh && BLOOD_TARGET=x86_64-pc-windows-msvc blood check`
   - Mac app: `./scripts/build-mac.sh --no-install`
   - Windows app: `./scripts/build-windows.sh`
   - Android: `blood test android/regions/decoder_alloc_tests.blood --engine native --release`
     (from the repository root), then `cd android && ./gradlew testDebugUnitTest assembleDebug`
5. If you change the wire protocol or the control protocol, update
   [docs/protocol.md](docs/protocol.md) and both sides of the connection in the same pull
   request. If you change the architecture, update
   [docs/architecture.md](docs/architecture.md).
6. If you change the UI, include a headless snapshot in the pull request.
7. Do not include personal data, tokens, private keys, build output or `dist/` in a commit.

The pull-request description should say what changed, why, and how you tested it. Link the issue
it closes, if there is one. CI must pass before merge.

## Commit style

The history uses Conventional Commits with a component scope:

```text
feat(engine): tiled 2x2 native streams
fix(android): single connect loop and dead-link watchdog
feat(app): own titlebar and exact-pixels switch
docs: wire protocol v2 and Windows host design
test: add headless wire-protocol probe
chore: scaffold sidetab
```

Rules:

- Subject line: lowercase after the type, imperative mood, no trailing period, about 72
  characters or less.
- Use a scope when it clarifies the area: `engine`, `app`, `android`, `docs`, `tools`.
- The body explains **why**, not a restatement of the diff. Wrap it at 72–100 characters.
- One logical change per commit. Do not mix formatting with behavior changes.

## Reporting bugs and security issues

Use the issue templates for bugs and feature requests. Do **not** report security problems in a
public issue; follow [SECURITY.md](SECURITY.md).

## License

By contributing, you agree that your contribution is licensed under the MIT License in
[LICENSE](LICENSE).
