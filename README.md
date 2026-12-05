# Sidetab

**Turn an Android tablet into a real extended display for your Mac.**

Sidetab doesn't mirror your screen and it isn't a remote desktop in a window. It creates a real
virtual monitor that macOS arranges like a physical display: windows move onto it, the Dock and
menu bar behave normally, and the pointer crosses the edge between screens without a hotkey.

Built for USB-C and 5 GHz Wi-Fi. Open source, no account, no subscription.

![Sidetab connected over USB](docs/images/connected-usb.png)

## What it does

- **A real extended display.** macOS sees a monitor you can arrange in System Settings →
  Displays. Drag windows onto the tablet and move the pointer across the edge like any other
  screen.
- **Native resolution, even past the decoder limit.** Many tablet decoders cap H.264 at
  1920×1088. Sidetab can split a 2400×1600 picture into independent tiles (for example, 2×2),
  decode each one separately, and present them together. You get the panel's real pixels
  instead of an upscaled 1080p image.
- **Pixel-exact stills.** When part of the screen stops changing, the Mac sends that region as a
  lossless PNG and the tablet draws it over the video. Text, icons and thin lines stay sharp;
  anything that moves falls back to video automatically.
- **Touch input.** Tap, drag, long-press for right click, and two-finger scroll. A three-finger
  tap shows live stream statistics.
- **USB or Wi-Fi.** Over USB, the Mac app sets up an `adb reverse` tunnel. Over Wi-Fi, the
  tablet finds the Mac with Bonjour/mDNS. No IP addresses to type.
- **A small desktop control panel.** Status, live fps/Mbps/latency, display size and position,
  frame rate, quality, and permission prompts, in one window.

## Status

Sidetab is usable today, but it is still early software. Expect rough edges.

| Component | State |
| --- | --- |
| macOS host (engine + control panel) | **Working.** Tested on macOS 27.2.1 with Apple silicon and a TCL TAB A1 Plus. |
| Android tablet app | **Working.** Android 8.0+ devices with a hardware H.264 decoder. |
| Windows host | **In progress.** The design is written down in [docs/windows.md](docs/windows.md); the `windows/` crate is being added. |
| Pairing, encryption, multiple computers | **In progress.** [docs/pairing.md](docs/pairing.md) specifies wire protocol v2: P-256 pairing, AES-GCM, standby connections to several computers, and a three-finger horizontal swipe to switch between them. The engine and desktop app implement it; the tablet app is being brought up to match. The 0.1.0 code speaks protocol v1 over plain TCP. |

The current version is **0.1.0**, built from source. There are no signed installers or tagged
releases yet. `main` includes the in-progress v2 work, so pairing and encryption may be present
but are not yet verified end to end.

## Requirements

### Mac

- macOS 14 or later, Apple silicon or Intel.
- Xcode Command Line Tools (`xcode-select --install`) for the Swift engine.
- Rust 1.99.1 (pinned by `app/rust-toolchain.toml`).

### Tablet

- Android 8.0 (API 26) or later.
- A hardware H.264 decoder. Software decoding works on some devices but is not a good
  experience at native resolution.
- A tablet with a 16:10 or similar landscape panel is ideal. The app is landscape-only.

### Development tools

- JDK 17 and the Android SDK (platform 35, build-tools 35) for the tablet app.
- `adb` from the Android platform tools.
- Python 3 if you want to use the test tools.

## Quick start

### 1. Build the tablet app

```sh
git clone https://github.com/andresmarpz/sidetab.git
cd sidetab
./scripts/build-android.sh
```

This writes `dist/sidetab.apk`. The script expects JDK 17 (it defaults to
`/opt/homebrew/opt/openjdk@17`) and the Android SDK (it defaults to
`~/Library/Android/sdk`). Override with `JAVA_HOME` and `ANDROID_HOME`.

### 2. Build the Mac app

```sh
./scripts/build-mac.sh
open dist/Sidetab.app
```

`build-mac.sh` builds the Swift engine and the Rust app, then assembles and ad-hoc signs
`dist/Sidetab.app`. If `dist/sidetab.apk` exists, it is bundled inside the app.

### 3. Connect over USB

1. On the tablet, open **Settings → About tablet** and tap **Build number** seven times.
2. Open **Developer options** and turn on **USB debugging**.
3. Connect the tablet with a USB-C **data** cable and accept the debugging prompt.
4. Check that `adb devices` lists the tablet as `device`.
5. Open Sidetab on the Mac. It forwards port 7878, installs or updates the tablet app, and
   opens it. If installation is blocked, run `adb install -r dist/sidetab.apk` once.

### 4. Or connect over Wi-Fi

1. Put the Mac and tablet on the same network. 5 GHz is strongly recommended.
2. Open Sidetab on the tablet. It looks for the Mac automatically.
3. If macOS asks whether to allow incoming connections for Sidetab, allow them.
4. Some networks block multicast/Bonjour. If discovery fails, use USB, or check the router's
   client-isolation and multicast settings.

### 5. Grant permissions on the Mac

The Mac app shows a **Permissions** section until both are granted:

- **Screen Recording** — required to capture the virtual display.
- **Accessibility** — required to move the pointer and send clicks from the tablet.

![The Permissions section](docs/images/permissions.png)

Use the **Open Settings…** buttons, grant each permission, then quit and reopen Sidetab.
Video works without Accessibility; touch input does not.

### 6. Keep Android from killing the app

On the tablet, open **Settings → Apps → Sidetab → Battery** and choose **Unrestricted** (some
devices call it **No restrictions**). Sidetab asks for this once on first launch. Without it,
Android may stop the stream when the screen is idle.

## How it works

```text
┌──────────────────────── Mac ────────────────────────┐        ┌──────── Tablet ────────┐
│ Sidetab.app (Rust + Rune UI)                        │        │ Sidetab (Kotlin)       │
│   ├─ status, settings, permissions                  │        │   ├─ USB or Bonjour    │
│   ├─ adb watcher: reverse, install, launch          │        │   ├─ MediaCodec H.264  │
│   └─ spawns ─► sidetab-engine (Swift)               │  TCP   │   │  one decoder/tile  │
│                 ├─ CGVirtualDisplay (private API)   │ ◄────► │   ├─ tiled presentation│
│                 ├─ ScreenCaptureKit                 │  7878  │   ├─ lossless overlay  │
│                 ├─ VideoToolbox H.264               │        │   └─ touch → pointer   │
│                 └─ CGEvent input injection          │        │                        │
└─────────────────────────────────────────────────────┘        └────────────────────────┘
```

The Mac engine creates a virtual display with `CGVirtualDisplay`, captures it with
ScreenCaptureKit, encodes H.264 with VideoToolbox, and sends it over TCP. The tablet decodes
each tile with MediaCodec and presents the tiles together. Touch events travel back and become
real macOS mouse events.

For the full design — including the wire protocol, tiling, stills, and the control protocol —
read [docs/architecture.md](docs/architecture.md).

## FAQ

**Why does Sidetab use a private API?**

macOS has no public API for creating a virtual monitor. `CGVirtualDisplay` is a private
CoreGraphics class used by Apple's own display features. Public capture APIs can read a display,
but they cannot add one. The trade-off: Sidetab cannot ship on the Mac App Store, is ad-hoc
signed, and could break in a future macOS update. If that happens, the engine is small and
self-contained, so it can be fixed.

**Why not Duet Display, Spacedesk or Sidecar?**

Those are reasonable products, and if one already does what you need, use it. Sidetab exists to
be an open-source option for an Android tablet that presents a real display at the panel's
native resolution, with no subscription and no account. Sidecar is iPad-only and wireless; Duet
and Spacedesk are commercial and closed-source. Sidetab is not trying to be a better remote
desktop — it is a small, hackable extended-display bridge.

**What is the latency?**

Over USB, the transport round trip is typically a few milliseconds; the app shows the engine's
measured RTT. Glass-to-glass latency is roughly one frame interval plus encode and decode time:
at 60 fps that starts around 16.7 ms, and the encoder and decoder add a few milliseconds each.
Wi-Fi depends on the network; 5 GHz and a clean channel matter far more than raw bandwidth.

**Does it work with an iPad?**

No. The tablet app is Android. A tablet with a hardware H.264 decoder is required.

**Can I connect more than one tablet?**

One tablet is active at a time today. The v2 design in [docs/pairing.md](docs/pairing.md) adds
standby connections and switching between several **computers** from one tablet; that work is
in progress.

**Is the connection encrypted?**

Not in the 0.1.0 code. It speaks protocol v1 over plain TCP on port 7878, or over the USB
`adb` tunnel. Pairing and AES-GCM encryption are specified in
[docs/pairing.md](docs/pairing.md) and are being implemented on `main`; until a release ships
them and the tablet app matches, assume the connection is unencrypted. Do not expose port 7878
to the internet or use Sidetab on a network you don't trust. See [SECURITY.md](SECURITY.md).

**Why H.264 and not HEVC or AV1?**

H.264 is the one codec almost every Android tablet decodes in hardware with low latency. HEVC
would save bandwidth on newer devices, and it may become an option later, but it would leave
older tablets behind.

**Is there audio, clipboard sync or file transfer?**

No. Sidetab only carries the display and touch input.

## Limitations

- macOS host only for now; the Windows host is in progress.
- Uses a private API, so no Mac App Store distribution and no notarized installer. The app is
  ad-hoc signed; on first launch macOS may require **System Settings → Privacy & Security →
  Open Anyway**, or `xattr -dr com.apple.quarantine dist/Sidetab.app` after downloading a build.
- No encryption or pairing in the 0.1.0 code; wire protocol v2 is in progress on `main`. See
  [SECURITY.md](SECURITY.md).
- One active tablet.
- No audio, clipboard, file transfer or Apple Pencil support.
- Wi-Fi discovery needs Bonjour/mDNS; guest networks and client isolation often block it.
- Some Android vendors aggressively kill background apps; the battery setting above is required.

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup,
test commands and pull-request guidelines. For security issues, follow [SECURITY.md](SECURITY.md).

The wire protocol is a contract: changes need to update [docs/protocol.md](docs/protocol.md) and
both the Mac and Android sides in the same pull request.

## License

[MIT](LICENSE) © 2026 andresmarpz.

Sidetab is not affiliated with Apple or Google. macOS, Sidecar and iPad are Apple products;
Android is a Google product. Other product names are used only to describe compatibility.
