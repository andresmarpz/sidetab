# Sidetab architecture

Sidetab turns an Android tablet into a real extended display for a Mac. macOS sees a real monitor: you arrange it in System Settings → Displays, windows move onto it, and the pointer crosses the screen edge naturally. The tablet shows that monitor's picture with low lag and sends touches back.

```
┌────────────────────────── Mac ──────────────────────────┐        ┌──────── Tablet ────────┐
│ Sidetab.app (Rust + Rune UI)                            │        │ Sidetab (Kotlin)       │
│   ├─ settings, status, permissions UI                   │        │   ├─ connect loop:     │
│   ├─ adb watcher: `adb reverse`, install apk, launch app│        │   │  127.0.0.1 (USB) → │
│   └─ spawns ─► sidetab-engine (Swift)   stdin/stdout JSON│        │   │  NSD (Wi-Fi)       │
│                 ├─ CGVirtualDisplay (private API)       │  TCP   │   ├─ MediaCodec H.264  │
│                 ├─ ScreenCaptureKit (420v, cursor on)   │ ◄────► │   │  → SurfaceView     │
│                 ├─ VideoToolbox H.264 low-latency       │  7878  │   └─ gestures → input  │
│                 ├─ Network.framework server + Bonjour   │        │                        │
│                 └─ CGEvent input injection              │        │                        │
└─────────────────────────────────────────────────────────┘        └────────────────────────┘
```

The real-display behaviour comes from `CGVirtualDisplay`. To macOS the virtual display is like a plugged-in monitor, so dragging windows and the cursor crossing edges come for free. The cursor is drawn into the captured video (`showsCursor = true`).

We confirmed it on this Mac (macOS 27.2.1, Apple M5): a 1280×800 HiDPI virtual display shows up as an active display with a 2560×1600 backing store.

## Repo layout

```
docs/                protocol.md (the wire and control contract) and this file
engine/              Swift package, executable `sidetab-engine`
app/                 Rust crate `sidetab`, the Rune desktop app (its own cargo workspace)
android/             Gradle project, app id `com.andresmarpz.sidetab`
scripts/build-mac.sh builds the engine and app and assembles dist/Sidetab.app (ad-hoc signed, apk inside)
scripts/build-android.sh builds the debug apk into dist/sidetab.apk
tools/probe.py       a headless wire-protocol client for testing the engine without a tablet
```

## Engine (`engine/`, Swift 5 language mode, macOS 14+)

The package uses `swift-tools-version:5.10` and `swiftLanguageVersions: [.v5]`. Keep strict concurrency off and don't use Swift 6 mode. It must build with the Command Line Tools only (`swift build -c release`), with no Xcode project.

Targets:
- `CGVirtualDisplayPrivate`: a C target (already in the repo) whose header declares the private `CGVirtualDisplay*` classes. In Swift, the method `applySettings:` is imported as `apply(_:)`, and `CGVirtualDisplay(descriptor:)` returns an optional.
- `sidetab-engine`: the executable. It links ScreenCaptureKit, VideoToolbox, CoreMedia, CoreVideo, Network, ApplicationServices and AppKit.

Files and their jobs (suggested):
- `main.swift`: parses arguments (`--control-stdio`, `--port N`, `--scale F`, `--fps N`, `--bitrate MBPS`, `--position auto|left|right`), sets up `NSApplication.shared` with the `.prohibited` activation policy, then runs `NSApplication.shared.run()` so the main run loop runs. Without `--control-stdio` it starts with the CLI values and logs to stderr, which is used for testing.
- `Control.swift`: reads stdin lines on a background thread, decodes the commands and dispatches them to the main queue. It writes events as single-line JSON to stdout, one `print` per line, and flushes. On stdin EOF it shuts down.
- `VirtualDisplay.swift`: `final class VirtualDisplay` wraps CGVirtualDisplay.
  - descriptor: name "Sidetab", vendorID `0x5354`, productID `0x7462`, serialNum `0x0001`. These are stable, so macOS remembers the arrangement.
  - `sizeInMillimeters` comes from the tablet's dpi: `px / dpi * 25.4`.
  - `maxPixelsWide/High` = the backing pixel size, and `queue` = main.
  - For scale > 1: `hiDPI = 1`, one mode at `round(w/scale) x round(h/scale)` points, refreshRate = fps.
  - For scale == 1: `hiDPI = 0`, mode `w x h`.
  - After `apply`, poll `CGGetActiveDisplayList` (every 50 ms, up to 3 s) until `displayID` appears.
  - Positioning uses `CGBeginDisplayConfiguration` / `CGConfigureDisplayOrigin` / `CGCompleteDisplayConfiguration(.forSession)`.
  - Release the CGVirtualDisplay object to remove the display.
- `Capture.swift`: ScreenCaptureKit. Find the `SCDisplay` whose `displayID` matches in `SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)`, retrying for up to 3 s because the new display can take a moment to show up. Then:
  - `SCContentFilter(display:excludingWindows: [])`
  - `SCStreamConfiguration`:
    - `width/height` = the tablet's pixels
    - `minimumFrameInterval = CMTime(value: 1, timescale: fps)`
    - `pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange`
    - `showsCursor = true`, `queueDepth = 5`, `scalesToFit = true`
    - `colorSpaceName = CGColorSpace.sRGB`
  - Only frames whose `SCStreamFrameInfo.status` is `.complete` carry new pixels. Skip `.idle` and the others.
  - Hand the `CVPixelBuffer` and PTS to the encoder on a serial queue.
- `Encoder.swift`: VideoToolbox H.264.
  - `VTCompressionSessionCreate` with the encoder specification `kVTVideoEncoderSpecification_EnableLowLatencyRateControl: true` and `kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: true`.
  - Properties:
    - `RealTime = true`, `AllowFrameReordering = false`
    - `ProfileLevel = kVTProfileLevel_H264_High_AutoLevel`
    - `AverageBitRate = mbps*1_000_000`, `ExpectedFrameRate = fps`
    - `MaxKeyFrameInterval = fps*30`, `MaxKeyFrameIntervalDuration = 30`
  - Force a keyframe with the frame properties `kVTEncodeFrameOptionKey_ForceKeyFrame: true` when one is requested or after frames were skipped.
  - In the output callback, convert AVCC (4-byte lengths) to Annex-B. On keyframes (no `kCMSampleAttachmentKey_NotSync`), first write SPS and PPS from `CMVideoFormatDescriptionGetH264ParameterSetAtIndex`.
- `Server.swift`: Network.framework.
  - `NWListener(using: .tcp, on: port)`. Set `NWProtocolTCP.Options.noDelay = true` on the parameters, and `listener.service = NWListener.Service(name: Host.current().localizedName, type: "_sidetab._tcp")`.
  - One active `ClientSession` at a time; a new connection replaces the old one.
  - Framing follows protocol.md: read 5-byte headers, then the payload.
  - Backpressure: track the bytes queued with `send(content:completion:)` minus the bytes completed. When a new captured frame arrives and **more than 2 frames, or more than 1.5 MB, are unacknowledged**, skip encoding that frame, count it as skipped, and force the next encoded frame to be a keyframe.
- `Session.swift`: the per-client pipeline.
  1. Handle HELLO: create the VirtualDisplay and position it.
  2. Send CONFIG and start capture and the encoder.
  3. Send PING every second, emit stats every second, and handle input.
  4. On teardown, stop capture, invalidate the encoder and remove the display. Teardown must be idempotent.
- `Input.swift`: CGEvent injection into the virtual display.
  - A normalized (x,y) maps to a global point: `bounds = CGDisplayBounds(displayID)`, then `bounds.minX + x*bounds.width`, and the same for y.
  - POINTER down/move/up map to `leftMouseDown`/`leftMouseDragged`/`leftMouseUp`, posted to `.cghidEventTap`.
  - The first move after an up, which shouldn't happen, maps to `mouseMoved`.
  - SCROLL maps to `CGEvent(scrollWheelEvent2Source:nil, units:.pixel, wheelCount:2, wheel1: Int32(dy), wheel2: Int32(dx), wheel3:0)`. Scale it by bounds.height/videoHeight, since the deltas are in video pixels.
  - RIGHT_CLICK maps to `rightMouseDown` + `rightMouseUp`.
  - Posting events needs Accessibility permission (`AXIsProcessTrusted()`), which is reported in the `permissions` event. If it isn't granted, ignore input silently. Video still works.
- Screen recording permission: `CGPreflightScreenCaptureAccess()`. If it's false at startup, call `CGRequestScreenCaptureAccess()` once.

## Desktop app (`app/`, Rust, Rune)

A single small window, about 440×560, titled "Sidetab". It's built with Rune (`anomalyco/rune`, pinned to dev rev `ab1a2a6e3a92039e46d1c965fe9959026a90f5ad`) and follows Rune's README "Add it" section, including the full `[patch.crates-io]` list at that same rev. Start from Rune's `examples/hello` and `examples/settings`. Rune's source is checked out read-only at `~/dev/ref/rune` (on rev ab1a2a6). Read it there and do not modify it.

What the window shows, top to bottom:
1. **Status card**: a big state line: "Waiting for tablet", "Connected over USB" or "Connected over Wi-Fi", plus the device name and resolution. Live stats come from `stats`: fps, Mbps and latency (rtt). There's a "Disconnect" button when connected.
2. **Tablet over USB**: what the adb watcher has found. The states are "No tablet plugged in", "Tablet found: <model>" and "USB debugging not authorized: accept the prompt on the tablet". There's an "Install / update tablet app" button when an apk is bundled, and an "Open on tablet" button.
3. **Display settings**:
   - Sharpness / size, a segmented control: "More space" (scale 1.0), "Balanced" (1.25), "Larger text" (1.5, the default) and "Largest" (2.0).
   - Position, segmented: Remember (auto) / Left / Right.
   - Frame rate, segmented: 30 / 60.
   - Quality, segmented: Wi-Fi saver 10 / Balanced 20 / Max 40 Mbps.
   - Each change sends `configure` right away and is saved.
4. **Permissions**: shown only when something is missing. Screen Recording opens `x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture`. Accessibility, for touch, opens `x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility`.
5. **Footer**: the Wi-Fi hint "On Wi-Fi, open Sidetab on the tablet: it finds this Mac automatically", and the last engine error, if any.

Behaviour:
- **Engine path.** Look in order at:
  1. `$SIDETAB_ENGINE`
  2. `<exe dir>/sidetab-engine`, which is the app bundle's `Contents/MacOS`
  3. `<repo>/engine/.build/release/sidetab-engine`, found by walking up from the exe dir to a folder that contains `engine/Package.swift`
- **Engine process.** Spawn it with `--control-stdio`. Read stdout lines on a thread and stderr into a ring of the last 200 lines. If it exits unexpectedly, restart it after 1 s, at most 5 times a minute. On app exit, send `quit` and wait up to 2 s, then kill it.
- **adb watcher thread**, every 2 s. Find adb in order at `$ADB`, `/opt/homebrew/bin/adb`, `~/Library/Android/sdk/platform-tools/adb`, then `PATH`. Then:
  - Run `adb devices -l` and parse the states device / unauthorized / offline.
  - For each device in state `device` that wasn't set up before: run `adb -s SERIAL reverse tcp:7878 tcp:7878`.
  - Check whether the app is installed with `adb -s SERIAL shell pm list packages com.andresmarpz.sidetab`.
  - If it's missing and the apk exists at `<exe dir>/../Resources/sidetab.apk` or `<repo>/dist/sidetab.apk`, install it with `adb -s SERIAL install -r <apk>`.
  - Then, if no client is connected, launch it with `adb -s SERIAL shell am start -n com.andresmarpz.sidetab/.MainActivity`.
  - Do this once per attach. The setup reruns only after the device goes away and comes back.
  - Also rerun `reverse` if the engine restarted.
- **Settings** live in `~/Library/Application Support/Sidetab/settings.json` (serde) and are sent with `configure` whenever the engine (re)starts.
- **Headless check**, following the Rune convention: `cargo run -- --snap out.png` renders the UI to a PNG without spawning the engine or adb. Use fake state that shows the connected look, so the UI can be checked without a tablet.

## Tablet app (`android/`, Kotlin)

- Application id and namespace `com.andresmarpz.sidetab`, minSdk 26, targetSdk/compileSdk 35.
- Toolchain: AGP 8.7.3, Kotlin 2.0.21 (the `org.jetbrains.kotlin.android` plugin), the Gradle wrapper at 8.11.1, JDK 17.
- **No AndroidX and no Compose**: plain `android.app.Activity` and framework classes only, so the build is small and fast. The only dependency is the Kotlin stdlib.
- The Gradle Kotlin DSL is used (`settings.gradle.kts`, `build.gradle.kts`, `app/build.gradle.kts`).
- Permissions: `INTERNET`, `ACCESS_NETWORK_STATE`, `ACCESS_WIFI_STATE`, `CHANGE_WIFI_MULTICAST_STATE`. Also `NEARBY_WIFI_DEVICES` with `usesPermissionFlags="neverForLocation"`. NSD doesn't need it on most versions, but it's harmless.

Classes:
- `MainActivity`:
  - Window and manifest: `screenOrientation="sensorLandscape"`, `configChanges` covering orientation|screenSize|smallestScreenSize|screenLayout|keyboardHidden|density, and `FLAG_KEEP_SCREEN_ON`. It's fully immersive: hide system bars with `WindowInsetsController` (API 30+), or the legacy flags below 30, with `BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE`. Use the short-edges cutout mode.
  - The root is a `FrameLayout`, black, with:
    - a `SurfaceView` that fills the screen;
    - a centered status overlay with a big title and a smaller subtitle: "Looking for your Mac…", "Connecting to <host>…", "Connected" (fades out) and "Disconnected: <reason>";
    - a small stats text in the top-left corner, hidden by default and toggled by a three-finger tap: fps, Mbps, rtt, decode queue.
  - Lifecycle: start the connection manager when the surface is created and stop it when the surface is destroyed or on `onStop`.
- `ConnectionManager` runs on a background thread with a loop:
  1. Try `127.0.0.1:7878` with a 400 ms connect timeout. This is USB through adb reverse.
  2. If that fails, use the hosts NSD has discovered: `NsdManager.discoverServices("_sidetab._tcp", PROTOCOL_DNS_SD)`, resolving each one. Prefer the last host that worked, saved in SharedPreferences. Try each with a 1500 ms timeout.
  3. Sleep 1 s and retry. Take a `WifiManager.MulticastLock` while discovering.
  - Once connected: set `tcpNoDelay`, send HELLO with the real display size from `display.getRealMetrics`, landscape-normalized so width ≥ height, plus densityDpi. Then run a reader thread (frames go to the decoder) and a writer (a queue of outgoing messages), and send a PING every second. Answer the host's PING `0x88` with PONG `0x07`.
  - On any IO error: tear down, show "Disconnected", and go back to the loop.
- `VideoDecoder`: MediaCodec `video/avc`.
  - Wait for the first keyframe. Split the Annex-B NALs, take SPS (type 7) and PPS (type 8), and `configure` with `csd-0`/`csd-1` (each with its start code), width/height from CONFIG, and the output Surface.
  - Set `KEY_LOW_LATENCY = 1` on API 30+, `KEY_PRIORITY = 0` and `KEY_OPERATING_RATE = fps`.
  - Then queue each FRAME whole, its Annex-B bytes in one input buffer, with presentationTimeUs = pts. Use `dequeueInputBuffer(10_000)`. If no buffer comes, drop the frame and send KEYFRAME_REQUEST.
  - An output thread loops on `dequeueOutputBuffer(info, 10_000)` and calls `releaseOutputBuffer(index, true)` right away to render it.
  - If CONFIG arrives with a new size, or the codec throws, release it and start over from "wait for keyframe".
  - The SurfaceView keeps the video's aspect ratio: letterbox inside the screen with `setFixedSize(widthPx,heightPx)` and layout params. Normally the sizes match exactly.
- `TouchInput`: turns MotionEvents on the SurfaceView into POINTER / RIGHT_CLICK / SCROLL as protocol.md describes. Coordinates are normalized against the SurfaceView's on-screen size.
- Back press: the first press shows "Press back again to close" and the second within 2 s finishes.

## Build and run

- `scripts/build-android.sh`: sets JAVA_HOME (`/opt/homebrew/opt/openjdk@17`) and ANDROID_HOME (`~/Library/Android/sdk`), runs `./gradlew assembleDebug` and copies the apk to `dist/sidetab.apk`. The debug signing key is fine.
- `scripts/build-mac.sh`:
  1. Builds the engine (`swift build -c release`) and the app (`cargo build --release`).
  2. Assembles `dist/Sidetab.app`: `Contents/MacOS/{sidetab,sidetab-engine}`, `Contents/Resources/sidetab.apk` if it was built, and an `Info.plist` with CFBundleIdentifier `com.andresmarpz.sidetab`, `LSMinimumSystemVersion` 14.0 and `NSHighResolutionCapable`.
  3. Runs `codesign --force --deep -s - dist/Sidetab.app`.
