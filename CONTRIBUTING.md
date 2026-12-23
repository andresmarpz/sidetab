# Contributing to Sidetab

## Before you start

- Read [docs/architecture.md](docs/architecture.md) for how the pieces fit together.
- Read [docs/protocol.md](docs/protocol.md) before touching anything on the wire. It is a
  contract between the host engines and the Android app.
- For a bug, open an issue with the host OS, tablet model, Android version, transport (USB or
  Wi-Fi) and the steps that reproduce it.
- For a large change, open an issue or a draft pull request first. Small pull requests are much
  easier to review.

## Repository layout

| Path | What it is |
| --- | --- |
| `core/` | Blood package. Logic every host shares, linked into the engine as a static library. |
| `engine/` | Swift package. The macOS display, capture, encode, network and input engine. |
| `app/` | Rust crate. The desktop control panel, built with [Rune](https://github.com/anomalyco/rune). |
| `windows/` | Experimental Windows engine. See [Windows testing](windows/TESTING.md). |
| `android/` | Kotlin Android app. Decoder, tiling, stills, lossless regions, touch input. `android/regions/` is its Blood REGION decoder behind JNI. |
| `docs/` | Architecture and protocol contracts. |
| `scripts/` | Build and packaging scripts. |
| `brand/` | Source artwork for the Mac and Windows icons. |
| `tools/` | Protocol probe, fake host, benchmarks and telemetry tools. |
| `research/` | Display and codec experiments with [measured results](research/results/). |
| `dist/` | Build output. Not committed. |

## Development setup

### Build the Mac app

Install Xcode Command Line Tools, Rust via rustup, `librsvg` (`brew install librsvg`) and
[Blood](#shared-core-blood).
To include the tablet installer, build the Android app first. From the repository root:

```sh
./scripts/build-mac.sh --no-install
```

Open `dist/Sidetab.app`. Omit `--no-install` to install it in `~/Applications`.

### Shared core (Blood)

`core/` holds the dynamic motion policy, written in [Blood](https://github.com/anomalyco/blood).
Blood is pre-alpha and breaks between releases, so `core/.blood-version` pins one. Building it
needs macOS 15+ on Apple silicon; the library itself runs on macOS 14.

```sh
./scripts/install-blood.sh   # once
./scripts/build-core.sh      # after every change in core/
```

After changing the policy, check it against the shared vectors. To compare two builds, run the
benchmark on both: the same digest means they made the same decisions and predictions.

```sh
engine/.build/release/sidetab-engine --check-policy-vectors docs/test-vectors/hybrid-policy.json
engine/.build/release/sidetab-engine --bench-policy 300
```

### macOS engine (Swift)

Requirements: macOS 14+, Xcode Command Line Tools and the built [shared core](#shared-core-blood).
No Xcode project is needed.

```sh
swift build -c release --package-path engine
```

The executable is `engine/.build/release/sidetab-engine`. To run it without the Rust app:

```sh
engine/.build/release/sidetab-engine --port 7878 --scale 2.0 --fps 60 --bitrate 50
```

It logs to stderr and serves the wire protocol on TCP 7878. The terminal running it needs
Screen Recording permission, because the engine captures the display.

There is no Swift test target yet. Verify the engine with `tools/probe.py` (below), and with a
real tablet when you can.

### macOS control panel (Rust)

Requirements: Rust 1.99.1, pinned by `app/rust-toolchain.toml`. The crate is its own Cargo
workspace and uses a pinned Rune revision.

```sh
cd app
cargo build --release
cargo test
cargo clippy --all-targets
cargo fmt --check
```

Render the window headlessly, without launching the GUI or needing a tablet:

```sh
cargo run -- --snap /tmp/sidetab.png --scene connected-usb --size 520x720
cargo run -- --list-scenes
```

Use sample data for snapshots. Check for device names, addresses and pairing codes before sharing.

### Android app (Kotlin)

Requirements: JDK 17, Android SDK platform 35 and build-tools 35. The project uses the Gradle
wrapper; do not install Gradle globally.

The region decoder is the Blood package `android/regions` (`tablet`), built as a JNI library for
`arm64-v8a` only. Blood's Android target supports neither 32-bit ARM nor x86-64; on other ABIs the
library is absent, HELLO does not offer regions and the engine streams video. One-time setup:

```sh
./scripts/install-blood.sh
sdkmanager "ndk;29.0.14206865"
```

`scripts/build-android.sh` requires NDK 29 (its clang 21 builds `std.compress.zstd`; NDK 27 fails),
finds it at `ANDROID_NDK_HOME` or `$ANDROID_HOME/ndk/29.0.14206865`, removes stale ABIs, and builds
`android/app/src/main/jniLibs/arm64-v8a/libsidetab_regions.so` (not committed) before Gradle.

```sh
./scripts/build-android.sh
```

The script builds and signs a release APK at `dist/sidetab.apk`. It creates a local
signing key under `~/.config/sidetab/` on first use. Keep it private and back it up.
A local build cannot update an APK signed with a different key.

JVM unit tests cover logic that does not need Android classes; the REGION
vectors in `docs/test-vectors/regions-v1.json` are read from the repository root:

```sh
cd android
./gradlew testDebugUnitTest
```

Test the rest on a device with the fake host below.

### Test tools

Both tools are plain Python 3. The probe needs the `cryptography` package for the v3 handshake:

```sh
python3 -m venv .venv
.venv/bin/pip install cryptography
```

`ffmpeg` is optional but enables the probe's decoded-PNG output and the fake host's generated
test pattern. Pillow is optional for the probe's still compositing.

#### Probe the engine without a tablet

Start the desktop app and approve the probe's pairing request when it appears:

```sh
.venv/bin/python tools/probe.py \
  --host 127.0.0.1 --port 7878 --data-dir /tmp/sidetab-probe \
  --size 2400x1600 \
  --modes '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]' \
  --stills
```

The probe performs the v3 handshake, checks
CONFIG/FRAME/TILE/STILL/DIRTY against the protocol, answers PINGs, logs touch input, and exits
non-zero if the stream breaks the contract. `--help` lists pairing, standby, ACTIVATE and
tamper-test options. Use `--out` and `--png` to keep the captured H.264 and a decoded frame.

#### Test the tablet app without a Mac

```sh
.venv/bin/python tools/fakehost.py --port 7880 --tiles 2x2 --stills
adb reverse tcp:7878 tcp:7880
```

Then open Sidetab on the tablet. The fake host sends a test pattern, logs taps, drags, long
presses and scrolls, and reports the tablet's real frame rate and RTT. `--help` lists the
options, including resizing and changing the tile grid mid-session.

## Pull requests

1. Fork the repository and create a branch from `main`.
2. Keep the change focused. If it grows past roughly 400 changed lines, split it.
3. Add or update tests where behavior is testable. A test must fail when the behavior it names
   breaks; do not add tests that only mirror the implementation.
4. Run the checks for the components you touched:
   - engine: `swift build -c release` (macOS 14+)
   - app: `cargo build --release && cargo test && cargo clippy --all-targets`
   - android: `~/.blood/bin/blood test android/regions/decoder_alloc_tests.blood --engine native --release`
     (from the repository root), then `./gradlew testDebugUnitTest assembleDebug`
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
