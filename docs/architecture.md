# Sidetab architecture

Sidetab turns an Android tablet into a real extended display for a Mac or Windows PC.
The host OS sees a real monitor: you arrange it in display settings, windows move onto it,
and the pointer crosses the screen edge. The tablet shows that monitor's picture with low
latency and sends touches back.

The wire contract lives in [protocol.md](protocol.md); the v3 pairing and encryption design
lives in [pairing.md](pairing.md); the Windows host is described in [windows.md](windows.md).

## Status

| Area | State |
| --- | --- |
| macOS host, USB and Wi-Fi | Implemented |
| Windows host (`engine/` built for Windows) | Implemented. See [windows.md](windows.md). |
| Tiled native-resolution streams | Implemented |
| Lossless stills | Implemented |
| Lossless regions (`REGION`, COPY) | Implemented; default on macOS, off on Windows |
| Hybrid motion stream (dynamic resolution) | Implemented on macOS, Windows and Android |
| Front-buffered present | Setting exists; default off |
| 120 Hz display and adaptive capture | Setting exists; default off |
| Link-aware region budget | Implemented |
| Control panel | Blood panel in `app/` |
| Wire protocol v3: commit-reveal pairing, one-click USB, QR, encryption, multi-computer switching | Implemented ([pairing.md](pairing.md)) |

The engine loads or creates its P-256 identity and keeps a list of trusted tablets. After
CLIENT_HELLO and HOST_HELLO, both peers use AES-256-GCM. The host confirms its key before the
tablet saves the pairing. There is no fallback to older protocols.

## Overview

```text
┌──────────────────────── Host PC ─────────────────────────┐        ┌──────── Tablet ────────┐
│ Sidetab.app / sidetab.exe (Blood panel, ui package)      │        │ Sidetab (Kotlin)       │
│   ├─ settings, status, permissions UI                    │        │   ├─ connect loop:     │
│   ├─ adb watcher: reverse, install, launch               │        │   │  127.0.0.1 (USB) → │
│   └─ spawns ─► sidetab-engine (Blood + native bindings)  │        │   │  NSD (Wi-Fi)       │
│                 ├─ virtual display (CGVirtualDisplay/VDD)│  TCP   │   ├─ MediaCodec H.264  │
│                 ├─ capture (ScreenCaptureKit/DXGI)       │ ◄────► │   │  one per tile     │
│                 ├─ H.264 encoder (VideoToolbox/MF/NVENC) │  7878  │   ├─ region decoder    │
│                 ├─ TCP server + Bonjour/mDNS             │        │   ├─ still overlay     │
│                 └─ input injection (CGEvent/SendInput)   │        │   └─ touch → pointer   │
└──────────────────────────────────────────────────────────┘        └────────────────────────┘
```

Two protocols connect these processes:

1. **Wire protocol** between the engine and the tablet, over TCP.
2. **Control protocol** between the desktop panel and the engine, over the engine's
   stdin/stdout.

The desktop panel is a supervisor and settings UI. It does not carry video.

See [Repository layout](../CONTRIBUTING.md#repository-layout) for the source directories and
build scripts.

## Shared core (`core/`, Blood)

`core/` is the `sidetab` Blood package. It holds pure logic with no OS calls and no `ffi`
imports, so both the engine and tests on any host share it:

- Wire framing, HELLO/CONFIG parsing and builders, handshake, pairing and QR
  (`wire.blood`, `hello.blood`, `handshake.blood`, `pairing.blood`, `qr.blood`,
  `trust_store.blood`, `control.blood`, `settings.blood`).
- Codecs and media logic (`region_codec.blood`, `region_decode.blood`, `region_planner.blood`,
  `region_copy.blood`, `region_copy_detect.blood`, `stills.blood`, `block_mask.blood`,
  `tiles.blood`, `cursor.blood`, `color.blood`, `h264.blood`, `content_probe.blood`,
  `motion_policy.blood`, `link_budget.blood`, `rate_governor.blood`, `handshake_limiter.blood`,
  `input_math.blood`, `telemetry.blood`, `vdd_xml.blood`).

Each module has a `<module>_tests.blood` file. Tests read the shared vectors in
`docs/test-vectors/` and unit cases. The pure modules avoid per-frame allocation on hot paths
and check every length from the network before use.

## Engine (`engine/`, Blood)

`engine/` is the `engine` Blood package. It builds for macOS (`MACOSX_DEPLOYMENT_TARGET=14.0`)
and Windows (`x86_64-pc-windows-msvc`). The OS calls sit behind
`engine/native/platform.h`; `engine/platform.blood` declares the same calls.

### Processes, tasks and messages

- **Engine loop** (`engine.blood`, `main.blood`): owns clients, pairing, the one active
  session, control commands, periodic checks and shutdown. It applies input and emits events.
- **Server** (`server.blood`, `client.blood`): `run_server` listens on TCP 7878 on IPv4 and
  IPv6 in a fork and advertises `_sidetab._tcp` with Bonjour/mDNS. Each client connection
  has a `ClientLink`: a shared handle with a reader task and an ordered writer loop fed by a
  channel. `ClientLink` frames, encrypts, counts backlog, handles handshake confirm/reject and
  closes with BYE when a reason is given. A direction stops before its frame counter reaches
  2^31.
- **Session** (`session.blood`, `session_*.blood`): `run_session` runs one stream in its own
  loop and fork. It opens the virtual display, starts capture, creates the native or scaled
  encoders, sends CONFIG, handles input-adjacent messages, KEYFRAME_REQUEST, PING/PONG,
  ACTIVATE/standby, stills, regions and teardown. `session_pipeline.blood` owns the display,
  capture and teardown; `session_native.blood` the native and tiled paths; `session_policy.blood`
  the scaled path; `session_regions.blood` the lossless region path; `session_stills.blood`
  the PNG still path; `session_cursor.blood` the cursor sampler; `session_link.blood` the link
  meter, clock sync and stats.
- **Control I/O** (`control_io.blood`, `core/control.blood`): stdin lines parse into commands;
  events serialize to sorted-key JSON lines on stdout (or the log). Commands: `configure`,
  `disconnect`, `pair`, `pairQR`, `cancelPairQR`, `forget`, `rename`, `mark`, `quit`.
- **Telemetry** (`telemetry_socket.blood`, `core/telemetry.blood`): the macOS flight recorder
  writes JSONL under `~/Library/Logs/Sidetab/flight/` and serves the Unix socket
  `<dataDir>/telemetry.sock`; Windows is inert.
- **Store** (`store.blood`, `core/trust_store.blood`): `identity.key`, `trusted.json` and
  `host.json` under the data directory, with private permissions and atomic writes.

Threads talk through `mailbox.blood`: one native queue per loop for OS events and mail, with
one owner for each piece of state. A `ClientLink` is a shared capability; its functions are
safe from any thread and do not block on the network.

`mail.blood` defines `EngineMail` (commands, server readiness, clients, session notes,
telemetry) and `SessionMail` (messages, acks, presented frames, send completions,
reconfigure, stops). `engine/fake_source.blood` supplies the deterministic fake display and
capture used by `--fake-source` and CI.

### Options

`core/settings.blood` parses engine arguments and validates settings. `engine/main.blood`
resolves the data directory and host name, opens the store, and runs the engine loop. Engine
options include `--control-stdio`, `--port`, `--serial`, `--data-dir`, `--name`,
`--treat-loopback-as-wifi`, `--no-bonjour`, `--qr-ttl-seconds`, `--scale`, `--fps`,
`--bitrate`, `--position`, `--prefer`, `--no-idle-refresh`, `--no-lossless`,
`--no-dynamic-resolution`, `--no-regions`, `--no-region-copy`, `--front-buffer`,
`--no-link-budget`, `--high-refresh`, `--no-high-refresh`, `--fake-source`,
`--software-encoder`, `--remove-gpu-profile` and `--watchdog-detach`.

### Native bindings

The bindings are thin: no policy, only one OS job per call, returning data to Blood.

- **macOS** (`engine/native/mac/`): `display.m` wraps the private `CGVirtualDisplay` API,
  `capture.m` uses ScreenCaptureKit, `encoder.m` uses VideoToolbox, `regions.m` runs the Metal
  region kernels, `input.m` posts CGEvent input, `crypto.m` uses CryptoKit/Security,
  `frame.m` stores frames and pixels, `system.m` handles permissions, sockets and DNS-SD.
  `engine/native/mac/CGVirtualDisplayPrivate.h` declares the private classes.
- **Windows** (`engine/native/win/`): `display.cpp` controls the Virtual Display Driver
  through CCD and its pipe, `capture.cpp` uses DXGI Desktop Duplication and a GPU cursor, the
  encoder path uses direct NVENC (`nvenc.cpp`) or Media Foundation
  (`encoder.cpp`, `media_foundation.cpp`), `regions.cpp` runs the D3D11 compute kernels,
  `input.cpp` sends Win32 input, `crypto.cpp` uses BCrypt, `nvapi.cpp` sets/removes the
  NVIDIA DRS profile, `system.cpp` handles sockets, firewall-friendly binding, mDNS and
  scheduling. `selftest*.cpp` are the native tests.
- **Shared C** (`engine/native/`): `queue.c` and `net.c` implement the event queue and TCP
  sockets.

### Platform behaviour

- **Virtual display.** macOS creates a HiDPI or native-resolution `CGVirtualDisplay`, watches
  mode changes from System Settings and reports the closest scale preset. Windows attaches
  the configured Virtual Display Driver monitor with CCD, sets its DPI scale and position,
  and runs a watchdog child to detach it if the engine dies. Teardown is idempotent and
  serialized before a new session creates a display.
- **Capture.** macOS captures 420v or BGRA from ScreenCaptureKit at the stream rate, with
  dirty rectangles and cursor rectangles. Windows captures with Desktop Duplication on its
  own D3D11 device and composites the cursor on the GPU.
- **Encode.** macOS uses VideoToolbox H.264 with low-latency rate control, High profile, no
  B-frames, a quality floor from `MaxAllowedFrameQP`, keyframes on demand and Annex-B output
  with SPS/PPS before each IDR. Windows uses direct NVENC on NVIDIA adapters, Media Foundation
  hardware MFTs otherwise, then the software MFT. Each tile has its own encoder.
- **Tiled streams.** The picture is captured once and cut into equal tiles. Encoded tile
  sets are accumulated by PTS and sent when every tile in the mask has arrived, in ascending
  tile order. A stalled set is dropped. Keyframe requests force a full keyframe set, with a
  10 s refresh as a safety net.
- **Lossless stills.** A 64 px block grid tracks settled blocks. Ready blocks merge into
  rectangles and go as PNG STILL messages. `DIRTY` clears the tablet overlay at the matching
  video PTS. Block masks and PNG encoding are shared in `core/stills.blood`.
- **Lossless regions.** A 64 px block grid classifies changed blocks as lossless regions or
  video. Lossless blocks are packed as RGB24, optionally compressed with zstd-1, an LZ4 block
  or raw, and sent as REGION messages. A reference GPU texture filters unchanged pixels.
  COPY detection finds scroll and move shifts and sends block copies. Stills and settle
  timers fill in static content. The region budget limits lossless bytes from the measured
  link and falls back to video when the link is short. The pure format and planner live in
  `core/region_*.blood`; the Metal and D3D11 kernels live in `engine/native/*/regions`.
- **Hybrid motion stream.** The hybrid stream puts a smaller scaled H.264 picture under the
  native tiles. While the screen moves the tablet shows the scaled picture; when it settles
  the native path and stills restore exact pixels. `core/motion_policy.blood` chooses the
  representation from dirty area and measured tablet, encode and wire cost. The Python
  reference and shared vectors are in `tools/hybrid_policy.py` and
  `docs/test-vectors/hybrid-policy.json`. `core/rate_governor.blood` adapts capture to a
  120 Hz virtual display while keeping the video rate.
- **Input.** Normalized tablet coordinates map to display bounds. Pointer down/move/up,
  right-click and scroll become OS events; a held button is released on disconnect. The
  engine loop injects input so it does not wait behind frame work.

### Engine hardening

The pipeline keeps these invariants: ordered tile sets, keyframes on request, no stale
output after CONFIG, input release on disconnect, replacement and teardown races, safe
shutdown, dirty-mask accumulation and encoder drop recovery.

## Desktop app (`app/`, Blood)

The desktop panel is built as the `panel` Blood package with Blood's `ui` package. It is a
supervisor and settings UI around the engine:

- `supervisor.blood` spawns `sidetab-engine --control-stdio`, reads its events and sends
  commands.
- `state.blood` holds the app state and applies engine events.
- `settings.blood` saves display settings and sends `configure` to the engine.
- `adb.blood` watches USB devices and runs `adb reverse`, APK install and launch.
- `paths.blood` finds the engine, the data directory, the APK and the repository root.
- `qr.blood`, `login.blood`, `mail.blood`, `nav.blood`, `panel_os.blood` and the view modules
  provide the window, navigation, pairing QR, login item, wake mailbox and platform panel
  services.
- `native/panel_*.m`, `native/panel_win.c` and `native/panel.h` are the thin window/panel
  bindings. `app/windows/` holds the Windows icon, manifest and resource script.
- `snapshots.blood` renders the headless popover scenes; `layout_checks.blood` asserts button,
  segment and menu-row text centring from element boxes for both `blood test` and the Windows
  `panel_check` binary.

The panel's data directory is `~/Library/Application Support/Sidetab` on macOS and
`%APPDATA%\Sidetab` on Windows. Engine supervision restarts a dead engine with a cooling-off
limit and stops it cleanly on quit. Headless snapshots and layout tests run under
`blood test`.

## Tablet app (`android/`, Kotlin + Blood)

- Application id and namespace `com.andresmarpz.sidetab`; minSdk 26, target/compile SDK 35.
- Kotlin owns the Android activity, view hierarchy, connection manager, MediaCodec H.264
  decoders, canvas compositor, still overlay, touch input and protocol parser.
- `android/regions/` is the Blood package `tablet`, built as the JNI cdylib
  `libsidetab_regions.so` for `arm64-v8a`. It parses, decompresses and expands REGION
  payloads using the shared `core/region_decode.blood` and `std.compress.zstd`. Other ABIs
  have no library, omit `regions` from HELLO and stream video.
- The activity is landscape, immersive and keeps the screen on. `ConnectionManager` tries
  `127.0.0.1:7878` over USB, then discovers `_sidetab._tcp` over Wi-Fi, sends HELLO, and
  keeps TCP_NODELAY with PING/PONG and a silence watchdog.
- `DecoderCaps` chooses hardware H.264 decoders and offers native, tiled and smaller modes.
  Each tile has its own decoder. `HybridStream` adds one adaptive scaled decoder and sends
  16-byte PRESENTED_ACK stats. `CanvasCompositor` draws tiles, scaled frames, lossless
  regions and stills. `StillBook` tracks blocks and DIRTY waits. `TouchInput` sends pointer,
  right-click and scroll messages and implements three-finger gestures for stats and host
  switching.

## Build and packaging

- `scripts/build-mac.sh` builds `engine.main` and `panel.main` with Blood, assembles
  `dist/Sidetab.app`, copies the APK if present, writes the Info.plist and login item, signs
  with the local identity (or ad-hoc) and installs to `~/Applications` unless `--no-install`.
- `scripts/build-windows.sh` cross-builds both programs for `x86_64-pc-windows-msvc`, fetches
  the Visual C++ runtime and writes `dist/Sidetab-windows-x64.zip`. `scripts/build-windows.ps1`
  runs it on Windows.
- `scripts/build-android.sh` checks NDK 29, builds `android/regions` as a Blood cdylib, runs
  Gradle release and unit tests, and verifies `dist/sidetab.apk`.
- `.github/workflows/windows.yml` runs the engine and its bindings on a real Windows. It only starts by
  hand. Nothing runs on a push, and releases are built on a Mac.

## Testing

- `./dev check` answers "does it still work?" in about 30 seconds: unit tests, a Windows build and every
  stream mode. `./dev check --all` adds the panel.
- `./dev bench` answers "is it better or worse?" in about 2 minutes. It runs this source and the commit in
  `tools/baseline.txt` side by side against a simulated tablet.
- `blood check`, `blood lint` and `blood test --release` at the repository root cover the
  pure core, engine state, panel, tools and tests that call the native bindings. Windows target:
  `source scripts/windows-sdk.sh; BLOOD_TARGET=x86_64-pc-windows-msvc blood check`.
- `tools/stream_check.py` starts an engine with `--fake-source`, runs `tools/probe.py` and
  checks protocol v3 handshake, CONFIG, frames, tiles, keyframes, stills, regions and clean
  quit. `tools/interop_v3.py` checks pairing against a fake host and a real engine.
- `tools/probe.py` validates a live engine over a tablet-like connection; `tools/fakehost.py`
  serves a test pattern and exercises the tablet app.
- The Windows native self-test (`engine/native/win/selftest*.cpp`) covers capture, encoder,
  system and region bindings.
- `android/` JVM tests cover protocol parsing and the region decoder; `./gradlew
  testDebugUnitTest` runs them from `android/`.

## Known gaps

- No audio, clipboard or stylus support.
- The Android region decoder builds only for `arm64-v8a`.
- The Mac app is ad-hoc signed, not notarized; App Store distribution is not possible with the
  private display API.
