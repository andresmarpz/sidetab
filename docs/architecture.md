# Sidetab architecture

Sidetab turns an Android tablet into a real extended display for a Mac (and, later, a Windows
PC). macOS sees a real monitor: you arrange it in System Settings → Displays, windows move onto
it, and the pointer crosses the screen edge naturally. The tablet shows that monitor's picture
with low latency and sends touches back.

This file describes the implementation as it exists in `main`, and marks the parts that are
still designs. The wire contract lives in [protocol.md](protocol.md); the v3 pairing and encryption
design lives in [pairing.md](pairing.md); the Windows host design lives in [windows.md](windows.md).

## Status

| Area | State |
| --- | --- |
| macOS host, USB and Wi-Fi | Implemented and working |
| Tiled native-resolution streams | Implemented |
| Lossless stills | Implemented |
| Hybrid motion stream (dynamic resolution) | Implemented on Mac, Windows and Android; on by default ("Lower resolution during motion") |
| Control panel | Implemented |
| Wire protocol v3: commit-reveal pairing, one-click USB, QR, encryption, multi-computer switching | Designed ([pairing.md](pairing.md)); replaces the v2 code in the engines, desktop app and tablet |
| Windows host (`windows/`) | In progress (crate scaffold; design in [windows.md](windows.md)) |

The 0.1.0 version speaks wire protocol **v1**: no handshake, no trust store, no encryption.
`main` starts the engine in **v2** mode: the engine loads or creates its P-256 identity,
keeps `trusted.json`, requires CLIENT_HELLO/HOST_HELLO, encrypts every later frame with
AES-256-GCM, handles pairing and keeps standby clients. **v3** replaces v2 with no fallback:
CLIENT_HELLO commits to a secret nonce that is revealed only inside the encrypted
PAIR_REQUEST, the host proves its key with an encrypted HOST_CONFIRM before the tablet records
anything, USB pairing needs one click in the desktop app instead of pairing silently, and a
short-lived QR code can pair without comparing digits. Until a release announces v3 and the
tablet side is verified, treat 0.1.0 behavior as what users get; [pairing.md](pairing.md) is
the contract being implemented.

## Overview

```text
┌────────────────────────── Mac ──────────────────────────┐        ┌──────── Tablet ────────┐
│ Sidetab.app (Rust + Rune UI)                            │        │ Sidetab (Kotlin)       │
│   ├─ settings, status, permissions UI                   │        │   ├─ connect loop:     │
│   ├─ adb watcher: reverse, install, launch              │        │   │  127.0.0.1 (USB) → │
│   └─ spawns ─► sidetab-engine (Swift)   stdin/stdout JSON│        │   │  NSD (Wi-Fi)       │
│                 ├─ CGVirtualDisplay (private API)       │  TCP   │   ├─ MediaCodec H.264  │
│                 ├─ ScreenCaptureKit (420v, cursor on)   │ ◄────► │   │  one per tile     │
│                 ├─ VideoToolbox H.264 low latency       │  7878  │   ├─ tiled presenter  │
│                 ├─ Network.framework + Bonjour          │        │   ├─ still overlay     │
│                 └─ CGEvent input injection              │        │   └─ touch → pointer   │
└─────────────────────────────────────────────────────────┘        └────────────────────────┘
```

Two protocols connect these processes:

1. **Wire protocol** between the engine and the tablet, over TCP.
2. **Control protocol** between the desktop app and the engine, over the engine's stdin/stdout.

The desktop app is a supervisor and settings UI. It does not carry video.

## Repository layout

```text
docs/                protocol.md, pairing.md, windows.md and this file
engine/              Swift package, executable `sidetab-engine`
app/                 Rust crate `sidetab`, the Rune desktop app (its own Cargo workspace)
android/             Gradle project, app id `com.andresmarpz.sidetab`
windows/             Rust crate, the Windows engine (in progress; see windows.md)
scripts/build-mac.sh builds the engine and app, assembles dist/Sidetab.app (ad-hoc signed)
scripts/build-android.sh builds the debug apk into dist/sidetab.apk
tools/probe.py       headless wire-protocol client for testing the engine without a tablet
tools/fakehost.py    fake host for testing the tablet app without a Mac
```

`dist/` and all build directories are ignored. The app id embeds the author's personal handle; a
project-wide rename is possible before a stable release but would change the Android identity
and the macOS bundle id, so it is treated as a coordinated change.

## Engine (`engine/`, Swift, macOS 14+)

The package uses `swift-tools-version:5.10` and `swiftLanguageVersions: [.v5]`. It builds with
the Command Line Tools alone (`swift build -c release`), with no Xcode project and no Swift 6
strict-concurrency mode.

Targets:

- `CGVirtualDisplayPrivate`: a C target whose header declares the private `CGVirtualDisplay*`
  classes. In Swift, `applySettings:` imports as `apply(_:)` and `CGVirtualDisplay(descriptor:)`
  returns an optional.
- `sidetab-engine`: the executable. It links ScreenCaptureKit, VideoToolbox, CoreMedia,
  CoreVideo, Network, ApplicationServices, AppKit, ImageIO and UniformTypeIdentifiers.

The process sets `NSApplication`'s activation policy to `.prohibited` and runs the main run
loop, because `CGVirtualDisplay` requires a main run loop and the main queue. Input injection and
display creation happen on the main thread; capture, encoding and socket work happen on serial
queues.

### Files

- **`main.swift`** — parses options, creates the engine and server, reports permissions, and
  owns the session and client bookkeeping.
  - Options: `--control-stdio`, `--port N` (default 7878), `--serial N`, `--data-dir PATH`,
    `--treat-loopback-as-wifi`, `--scale F`, `--fps N`, `--bitrate MBPS`,
    `--position auto|left|right`, `--prefer sharpness|smoothness`, `--no-idle-refresh`,
    `--no-lossless`, `--high-refresh`, `--no-high-refresh`, `--no-bonjour`.
  - `--data-dir` is required with `--control-stdio`; without control stdio it defaults to
    `~/Library/Application Support/Sidetab`. The engine creates the directory, loads or creates
    the identity, and loads `trusted.json` and the saved computer name.
  - Client states: awaiting handshake, untrusted, awaiting HELLO, standby, active. Only one
    client is active; other paired clients stay connected in standby. A second connection from
    the same client id replaces the older one.
  - Pairing: a numeric-comparison (`code`) or USB (`usb`) request opens one pending pairing
    at a time with a 60 s timeout; the host accepts or rejects it with the app. USB pairing is
    allowed only from loopback and still needs one click in the app (`usbPairRequest`); nothing
    pairs silently. A QR request is checked against a single-use 120 s token and needs no
    click. Handshakes from unknown keys are rate limited. The trust store is updated only after
    pairing succeeds.
  - Emits `identity`, `trusted`, `pairRequest`, `usbPairRequest`, `pairDone`, `pairQR`,
    `outdatedClient`, `ready`, `permissions`, `client`
    (connected/standby/disconnected), `display`, `scale`, `stats` and `error` events.
    `stats` is once per second while a client is active.
  - A permissions timer re-emits while Screen Recording or Accessibility is missing.
  - Shutdown is idempotent: stop capture, invalidate encoders, destroy the virtual display,
    close clients, flush stdout and exit. On control stdin EOF it shuts down cleanly.
- **`Control.swift`** — reads one JSON command per line from stdin on a background thread,
  dispatches to the main queue, and writes one JSON event per line to stdout under a lock.
  Supported commands: `configure`, `disconnect`, `pair`, `pairQR`, `cancelPairQR`, `forget`,
  `rename`, `quit`.
- **`VirtualDisplay.swift`** — wraps `CGVirtualDisplay`.
  - Descriptor: name "Sidetab", vendorID `0x5354`, productID `0x7462`, a configurable serial
    (default 1), size in millimetres from the tablet's dpi (`px / dpi * 25.4`), and
    `maxPixelsWide/High` large enough for every size preset.
  - For scale > 1 the display is HiDPI: one mode at `round(width/scale) × round(height/scale)`
    points with a 2× backing store. For scale 1 it is a non-HiDPI mode at pixel size.
  - Creation is retried up to three times; `waitForActive` polls `CGGetActiveDisplayList`
    until the display appears.
  - Positioning uses `CGBeginDisplayConfiguration` / `CGConfigureDisplayOrigin` /
    `CGCompleteDisplayConfiguration(.forSession)`.
  - A display-reconfiguration callback watches for a mode change made in System Settings. The
    engine rebuilds capture for the new point size and reports the closest size preset to the
    app.
  - The display is destroyed when the session ends. The descriptor identity is stable, so macOS
    remembers the arrangement.
- **`Capture.swift`** — ScreenCaptureKit.
  - Finds the `SCDisplay` whose `displayID` matches, retrying for up to 3 seconds after creation.
  - `SCStreamConfiguration`: stream width/height, `minimumFrameInterval` from fps, pixel format
    `420v`, `showsCursor = true`, `queueDepth = 5`, `scalesToFit`, sRGB, best capture
    resolution.
  - Only `.complete` frames carry pixels. Frames carry `dirtyRects`; the engine scales them if
    the delivered buffer size differs from the stream size, and adds the old and new cursor
    rectangles when the cursor moves.
  - `captureStill` uses `SCScreenshotManager.captureSampleBuffer` at the stream size in BGRA
    for lossless stills. Not `captureImage(contentFilter:)`: on macOS 26 it renders the display
    without window shadows and the 1 px window rim, so stills pasted bare wallpaper around every
    window (`research/still-shadow/compare.swift`: 146 of 950 blocks differ, max 215).
- **`Encoder.swift`** — VideoToolbox H.264.
  - `VTCompressionSessionCreate` with low-latency rate control and a hardware-encoder
    requirement, relaxing the hardware requirement only if creation fails.
  - Real-time, no frame reordering, High profile, average bitrate, expected frame rate and
    keyframe interval from settings.
  - `MaxAllowedFrameQP` acts as a quality floor where supported: 36 at 40 Mbps and above, 38 at
    20–39 Mbps, 40 below 20 Mbps.
  - A keyframe on request, after a post-encode drop, or at the first frame after CONFIG.
  - AVCC is converted to Annex-B; keyframes start with SPS and PPS.
  - The idle refresh re-encodes the last frame as a keyframe at a much higher bitrate so static
    text is crisp. It is skipped when stills have already settled the picture.
- **`Server.swift`** — Network.framework.
  - `NWListener` on TCP 7878 with `noDelay`, advertising `_sidetab._tcp` under the computer name
    with the host id, name, OS and protocol version in its TXT record.
  - 5-byte framing: `u8 type`, `u32` big-endian length. The first frame must be an unencrypted
    CLIENT_HELLO (at most 64 KiB). After HOST_HELLO, every frame is AES-256-GCM with a 16-byte
    tag, starting with the host's HOST_CONFIRM; a failed authentication closes the connection
    without BYE, and a direction closes before its counter reaches 2^31.
  - One active client; other paired clients can stay in standby. Handles PING/PONG on the socket
    queue; all other messages go to the engine.
  - Backpressure: counts queued frames and bytes. When more than 2 frames or more than 1.5 MB
    are unacknowledged, the next captured frame is skipped before encoding, so the H.264
    reference chain is not broken. A frame dropped after encoding forces a keyframe.
- **`Session.swift`** — the per-active-client pipeline.
  1. Parse HELLO, choose the stream mode, and create the virtual display.
  2. Start capture, create the encoder or tile encoders, send CONFIG, then frames.
  3. Handle input, KEYFRAME_REQUEST, PING/PONG, ACTIVATE (active/standby), idle refresh, stills
     and stats. On deactivation it removes the display and keeps the encrypted connection in
     standby; another tablet taking over sends DEACTIVATED.
  4. On teardown, release any held pointer, stop capture, invalidate encoders, destroy the
     display and close the client.
  - One shared serial queue serializes display teardown before a new session creates a display.
  - A generation counter and a cancelling flag make stop idempotent and prevent stale callbacks
    from touching a new pipeline.
  - Mode selection follows [protocol.md](protocol.md): `sharpness` takes the largest mode,
    `smoothness` prefers the requested frame rate; the chosen mode and fps are sent in CONFIG.
  - The tablet's HELLO may declare `tilesX`/`tilesY`. Tiled modes are listed before untiled
    ones, so `sharpness` picks the native tiled mode.
- **`Tiles.swift`** — cuts one full-size 420v bi-planar frame into equal tiles from fixed
  `CVPixelBufferPool`s. A dirty-rect set becomes a tile bitmask. Each tile is encoded by its own
  `VTCompressionSession` with `bitrate / tileCount`.
- **`Stills.swift`** — block tracking, PNG encoding and rate limiting for lossless stills.
  - A 64×64 block grid over the full picture. Per block: settled or not, last change time and
    epoch.
  - A block becomes ready after 200 ms without a dirty rect. Ready blocks are merged into a few
    rectangles and sent as STILL. `DIRTY` is emitted immediately before the video frame/set it
    belongs to and unsettles the blocks it names.
  - The still is a fresh full-color capture at stream size with the cursor, cropped and encoded
    as PNG (ImageIO). Blocks are settled only after the send succeeds.
  - Token buckets limit stills to 24 MB/s over USB and 8 MB/s over Wi-Fi, with a 0.2 s burst.
- **`Crypto.swift` and `TrustStore.swift`** — the v3 layer. `Crypto.swift` parses
  CLIENT_HELLO/HOST_HELLO, checks the commit-reveal, performs the triple-DH P-256 handshake,
  derives the 6-digit pair code, the QR token proof and the per-direction AES-256-GCM keys, and encrypts/decrypts framed messages. `TrustStore.swift`
  owns `identity.key`, `trusted.json` and the host display name under the data directory, with
  atomic writes and `0600` permissions. See [pairing.md](pairing.md) for the contract.
- **`Input.swift`** — CGEvent injection.
  - A normalized (x, y) maps to `CGDisplayBounds(displayID)`; coordinates are clamped to the
    display.
  - POINTER down/move/up → `leftMouseDown` / `leftMouseDragged` (or `mouseMoved`) /
    `leftMouseUp`, posted to `.cghidEventTap`.
  - RIGHT_CLICK → right down + up. SCROLL → pixel-unit wheel event scaled by
    `displayHeight / videoHeight`.
  - Input requires Accessibility (`AXIsProcessTrusted()`). Without it, events are ignored, video
    still works, and the `permissions` event reports it. A held button is released on
    disconnect.

### Tiled streams

The full picture is captured once. `TileCutter` copies each changed tile out of the 420v buffer
into a pooled buffer. Each tile gets an independent encoder. Encoded tile sets are accumulated by
PTS and only sent when every tile in the set's mask has arrived, in ascending tile order, all
carrying the same mask. A set that stalls is discarded after 0.5 s; at most two sets are in
flight. Keyframe requests force a full keyframe set, and a full keyframe set also goes out
every 10 seconds as a safety net.

This exists because many tablet decoders accept at most 1920×1088 per H.264 stream. Four
1200×800 tiles on a 2400×1600 panel each fit, and the tablet presents them as one picture.

### Lossless stills

H.264 4:2:0 makes colored text and icons slightly soft. Once a region stops changing, the engine
sends the exact pixels as PNG and the tablet draws them above the video. When the region changes
again, `DIRTY` clears the overlay only after the corresponding video frame or tile set has been
presented. The result is pixel-exact static content and normal video latency for movement.

The engine only sends stills when the tablet opted in with `"stills":["png"]`, when `lossless`
is true, and when the network backlog is small. CONFIG resets the block state on both sides.

### Hybrid motion stream

Full-resolution tiles are exact but cost ~17 ms of tablet decode per 4-tile set, which caps
motion latency. The hybrid stream puts a smaller **scaled** H.264 picture under the native
tiles: while the screen moves the tablet shows the scaled picture, and when it settles the native
path and the stills bring it back to exact pixels. The contract is in
[protocol.md](protocol.md) ("Hybrid motion stream"); the measurements are in
[benchmarks.md](benchmarks.md).

- **Two representations.** N is the existing native path (2×2 tiles of 1200×800 on a 2400×1600
  canvas, or one untiled stream). S is one scaled stream on a ladder of rungs (1632×1088,
  1440×960, 1200×800 on the TCL tablet), each with its own encoder on the Mac and one live
  encoder at a time on Windows.
- **Per-frame policy (`MotionPolicy`).** For every capture the host picks N or a rung from the
  dirty area, EWMA tables of measured tablet cost (`tabletUs` from the 16-byte PRESENTED_ACK),
  encode time and wire time, with hysteresis, dwell times and native probes. The Python
  reference (`tools/hybrid_policy.py`), the Swift port and the Rust port all pass the shared
  vectors in `docs/test-vectors/hybrid-policy.json`.
- **Ordered sending.** Scaled frames and tile sets share one ordered queue (`pendingSets`), and
  ack pacing keeps at most 4 tile sets or 3 scaled/untiled frames unacknowledged. Keyframe debts
  are tracked per target (N or scaled); KEYFRAME_REQUEST carries a target byte.
- **Prime and settle.** At pipeline start the host sends a prime scaled IDR so the scaled
  decoder is warm, then a full N keyframe set. After scaled motion stops for 100 ms on USB, a
  settle set re-sends the stale tiles at normal quality; stills then make the picture exact.
- **Stills during motion.** In hybrid the still tracker runs while video streams (quiet time
  150 ms, at most 5 block rows per rect on USB and 3 on Wi-Fi, ordered by distance from the
  pointer), and encoded rects go through a send queue drained every 4 ms within a byte budget
  (384 KB USB, 128 KB Wi-Fi) so they slip between video frames.
- **Mac scaling.** `Scaler` wraps `VTPixelTransferSession` (average downsampling) on the encode
  queue; Windows scales with the same `GpuNv12Converter` that converts to NV12.
- **Fallback.** Without `hybrid` in HELLO, or with the setting off, the classic pipeline runs
  unchanged.

### Engine hardening

A dedicated review of the engine (18 findings, recorded in the history as the "Gemini 4 Neon
engine review") landed as a hardening pass: ordered tile sets, keyframes on request, no stale
output after CONFIG, input release on disconnect, replacement races, safe shutdown, dirty-mask
accumulation and VideoToolbox drop recovery. Keep those invariants when changing the pipeline.

## Desktop app (`app/`, Rust, Rune)

A single small window, 460×412 points by default (minimum 380×420), with a custom titlebar and a
dark, centered, scrollable column. It is built with Rune, pinned to the `anomalyco/rune` revision
in `app/Cargo.toml`; the `[patch.crates-io]` list must stay on the same revision.

Modules:

- **`main.rs`** — app setup, scene list for headless snapshots, GPU prewarm, app id.
- **`state.rs`** — `State`, the background `Backend`, message mailbox and event application.
  Handles engine liveness, connected client, stats, tablet state and errors.
- **`view.rs`** — the UI: status card, Permissions, Display, Advanced disclosure, error line.
- **`settings.rs`** — persisted settings (`scale`, `fps`, `bitrateMbps`, `prefer`,
  `idleRefresh`, `position`, `advanced`), atomic saves and migration of old presets.
- **`adb.rs`** — the USB watcher.
- **`engine.rs`** — engine discovery, process supervision and control-protocol parsing.
- **`paths.rs`** — engine and APK lookup.
- **`mail.rs`** — wake mailbox between background threads and the UI.

Behavior:

- **Engine supervision.** Spawn `sidetab-engine --control-stdio`. Read stdout lines; keep the
  last stderr lines for error reporting. If it exits, restart after 1 s, at most 5 times per
  minute; then show a cooling-down state. On quit, send `quit`, wait up to 2 s, then kill it.
- **adb watcher**, every 2 s:
  - Locate `adb` from `$ADB`, Homebrew, the Android SDK folders, or `PATH`.
  - Parse `adb devices -l`, distinguishing `device`, `unauthorized` and `offline`.
  - For each device in `device` state, run `adb -s SERIAL reverse tcp:7878 tcp:7878`.
  - Check `pm list packages com.andresmarpz.sidetab`; install the bundled APK if missing;
    launch `.MainActivity` when no client is connected.
  - Rerun forwarding after an engine restart. Setup is once per attach and repeats after a
    device disappears and returns. Transient adb failures are tolerated; a persistent failure is
    reported once.
- **Settings** live in `~/Library/Application Support/Sidetab/settings.json`. Every change is
  saved atomically and sent to a running engine as `configure`.
- **Headless snapshots.** `cargo run -- --snap out.png --scene connected-usb --size 460x412`
  renders fake connected state without starting the engine or adb. `--list-scenes` lists the
  scenes. The checked-in images in `docs/images/` come from this path.
- **UI details.** "Exact pixels when still" maps to `idleRefresh`, not to lossless stills; the
  lossless toggle is a separate `configure` field. Size presets map to scale 1.0, 1.25, 1.5 and
  2.0; position is Remember/Left/Right. Advanced exposes Priority, Frame rate and Quality.
  A pairing card shows the numeric code with Pair / Don't pair, or, for a USB request, the
  tablet name and adb model with a single Pair button. A "Pair with QR code" sheet shows a
  short-lived QR code. A Tablets section shows the
  computer's own name (renamable, which changes the Bonjour/HOST_HELLO name) and the paired
  tablets with their connection state, standby/active state and a Forget action. On Windows the
  same section reports a missing display driver and links to it. These screens depend on the v3
  control events in [pairing.md](pairing.md) §6.

## Tablet app (`android/`, Kotlin)

- Application id and namespace `com.andresmarpz.sidetab`. minSdk 26, target/compile SDK 35.
- AGP 8.7.3, Kotlin 2.0.21, Gradle wrapper 8.11.1, JDK 17.
- **No AndroidX and no Compose**: framework `Activity`, views and `MediaCodec` only. The Kotlin
  stdlib is the only dependency.
- Permissions: `INTERNET`, network/Wi-Fi state, multicast, `NEARBY_WIFI_DEVICES` (never for
  location), and `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`.
- The activity is locked to landscape, immersive, keeps the screen on, handles cutouts and asks
  once for battery-optimization exemption.

Classes:

- **`MainActivity`** — builds the view hierarchy: black `FrameLayout`, video layer with one
  `SurfaceView` per tile, `StillOverlay`, transparent input view, centered status panel, stats
  text. Owns the connection manager and the video pipeline, applies CONFIG layout, keeps the
  video aspect ratio, matches the panel refresh rate where possible, and handles the
  double-back-to-exit gesture. `--ez tiling false` and `--es forceTiles 2x2` are debug extras.
- **`ConnectionManager`** — one connection at a time, on background threads.
  1. Try `127.0.0.1:7878` (USB through `adb reverse`).
  2. Otherwise use NSD-discovered `_sidetab._tcp` hosts, preferring the last one that worked
     (SharedPreferences). A multicast lock is held while discovering.
  3. On any failure, show the reason, tear down and retry.
  - Sends HELLO with real display metrics, density and decoder modes; sets `TCP_NODELAY`; runs a
    reader and writer thread; sends PING every second and answers the host's PING.
  - A watchdog closes a connection whose host has been silent too long. Generation counters stop
    a stopped session from continuing alongside a new one.
- **`DecoderCaps`** — probes MediaCodec encoders/decoders. Chooses a hardware `video/avc`
  decoder, checks size/rate support, finds Qualcomm low-latency keys, and builds the `modes`
  list: native size, tiled variants, and smaller fallback sizes at 120/60/30 fps. A tiled mode is
  offered only when every tile divides evenly into even dimensions and the total pixel rate is
  supported.
- **`VideoDecoder`** — one codec per tile.
  - Waits for the first keyframe, extracts SPS/PPS, configures with `csd-0`/`csd-1` and the
    output Surface.
  - Sets low-latency mode on API 30+, priority and operating rate. Queues whole Annex-B access
    units.
  - Requests a keyframe when input buffers or output back up. The output thread is the only
    reader; teardown detaches, joins the output thread, then releases the codec.
- **`TileStream` / `TilePresenter`** — one decoder per tile, one Surface per tile, occupying the
  tile's rectangle. `TilePresenter` holds decoded buffers until every tile in the PTS set has
  arrived, then releases them together. An incomplete set is shown after 50 ms so decoders do not
  starve.
- **`HybridStream`** — the hybrid pipeline: the tile decoders, one adaptive scaled decoder
  (configured once at the largest rung, so rung switches are IDRs, not reconfigures), prime
  handling, per-target keyframe requests and the 16-byte PRESENTED_ACK (`tabletUs`, `decodeUs`).
- **`CanvasCompositor`** — one GL surface at canvas size. For each N region it draws the tile
  1:1 when its pts is newer than the scaled pts, otherwise the scaled texture upscaled. A still
  layer (canvas-size texture plus a per-block mask) is drawn on top; DIRTY clears the mask at the
  swap that shows the new video, and stills over scaled regions fade in over 100 ms.
- **`StillBook`** — the pure block bookkeeping shared by `StillOverlay` and `CanvasCompositor`
  (which still owns each block, which DIRTY touched it last, which DIRTYs wait for their frame).
- **`StillOverlay`** — a full-picture `View` with a 2400×1600-class ARGB bitmap. Decodes PNGs on
  one background thread in order, applies them on the main thread, and clears rectangles when
  the video frame/set with the matching PTS is presented. Only blocks older than the DIRTY PTS
  are cleared. CONFIG clears the overlay and invalidates in-flight decodes.
- **`TouchInput` / `ThreeFingerGesture`** — one finger is a direct pointer; a 500 ms hold with
  little movement is a right click; two fingers scroll; a three-finger tap toggles the stats
  overlay. Coordinates are normalized inside the video picture. If POINTER down was already sent
  for a gesture that turns into a long press or scroll, it sends POINTER up first. Multi-computer
  support adds three-finger horizontal swipes to switch computers and a swipe down for the host list;
  `ThreeFingerGesture` is the JVM-testable recognizer.
- **`Protocol`** — framing, HELLO JSON, CONFIG parsing, STILL/DIRTY parsing with block-rectangle
  validation, and the input message encoders.

## Build and packaging

- `scripts/build-android.sh` sets `JAVA_HOME` (`/opt/homebrew/opt/openjdk@17`) and
  `ANDROID_HOME` (`~/Library/Android/sdk`), writes `android/local.properties`, runs
  `./gradlew assembleDebug`, and copies the APK to `dist/sidetab.apk`.
- `scripts/build-mac.sh`:
  1. `swift build -c release` in `engine/`.
  2. `cargo build --release` in `app/`.
  3. Assemble `dist/Sidetab.app/Contents/MacOS/{sidetab,sidetab-engine}`,
     `Contents/Resources/sidetab.apk` if present, and an `Info.plist` with the bundle id,
     `LSMinimumSystemVersion 14.0` and `NSHighResolutionCapable`.
  4. `codesign --force --deep -s - dist/Sidetab.app` (ad-hoc).
- The release workflow builds the same app and APK on a tag, zips the app, and attaches both to a
  GitHub Release with install and Gatekeeper instructions.

## Testing

- `app/` has Rust unit tests (`cargo test`), including engine-event parsing, adb watcher
  behavior, settings migration and headless UI layout checks.
- `engine/` has no Swift test target. Use `tools/probe.py` against a live engine; it performs
  the v3 handshake, checks every pairing method and rejection path and encrypted framing, validates CONFIG, frames, tiles,
  keyframes, stills, dirty rectangles, ACTIVATE/standby, PING/PONG and touch messages, and exits
  non-zero on a protocol violation. It needs the `cryptography` Python package.
- `android/` has JVM unit tests for logic that does not need Android classes (the three-finger
  recognizer). Run `./gradlew testDebugUnitTest`. Use `tools/fakehost.py` for the rest: it
  generates a test pattern with `ffmpeg`, serves tiled or untiled video, sends stills and dirty
  regions, and logs the tablet's input and RTT.
- The desktop app's headless snapshots are the UI check; `--tree` writes the element tree for
  layout assertions.

## Known gaps and next steps

- Implement wire protocol v3 from [pairing.md](pairing.md) on every component, including the
  tablet side, trust storage, the three pairing methods and standby connections, then run the
  interop matrix (`tools/interop_v3.py`) and the shared test vectors in
  `docs/test-vectors/pairing-v3.json`.
- Finish the Windows host from [windows.md](windows.md): virtual display, capture, encode,
  network, input and packaging.
- Add automated protocol tests around the engine, and move the current manual probe checks into
  CI where possible.
- Decide whether the Android application id and macOS bundle id should change before 1.0.
- Ship a signed and notarized direct-download build if a Developer ID certificate is available.
  App Store distribution is not possible with the private display API.
- Add audio and clipboard only if they can be done without compromising latency or scope.
