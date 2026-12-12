# Changelog

## [0.2.0] - 2026-12-12

The first downloadable release includes the Mac app for Apple silicon and a signed
Android APK. **Update both devices together.** Older builds cannot connect.

- Pair over USB, scan a QR code or compare six digits. Protocol v3 encrypts the
  display stream and input. See [pairing](docs/pairing.md).
- Set up your tablet in the new desktop app, adjust the display from Home and
  check the connection from the menu bar.
- Send changed regions losslessly and adapt video quality during motion.
  Wi-Fi now accounts for quiet periods when estimating available bandwidth.
- Build the experimental [Windows host](docs/windows.md) from source.

## 0.1.0 - 2026-12-05

The first working build, developed and tested on macOS 27.2.1 (Apple silicon) with a TCL TAB A1
Plus (2400×1600, Android).

### Added

- **macOS virtual display.** A real extended display created with the private
  `CGVirtualDisplay` API, arranged and positioned like a physical monitor. System Settings
  display-size changes are followed live.
- **Capture and encode.** ScreenCaptureKit capture at the tablet's stream size, VideoToolbox
  low-latency H.264 with no B-frames, keyframes on request, and a higher-quality idle keyframe
  so static text stays crisp.
- **Tiled native resolution.** 2×2 (or other) independent H.264 streams bypass the decoder's
  1920×1088 limit, so a 2400×1600 panel runs at its real resolution. Dirty rectangles skip
  unchanged tiles, and tile sets are presented together to avoid tearing.
- **Lossless stills.** Settled 64 px blocks are sent as PNG and composited above the video;
  `DIRTY` regions clear the overlay when the video catches up. Budgeted separately for USB and
  Wi-Fi.
- **USB and Wi-Fi transport.** Port forwarding through `adb reverse` over USB, and Bonjour/mDNS
  discovery over Wi-Fi, with automatic reconnection.
- **Touch input.** Tap, drag, long-press right click, two-finger scroll, and pointer release on
  disconnect.
- **macOS control panel.** Rune-based window with connection status, live fps/Mbps/RTT, display
  size and position, frame rate, quality, advanced options, permission prompts and USB device
  handling.
- **Android app.** Landscape, immersive client with decoder capability probing, one decoder per
  tile, synchronized presentation, still overlay, touch input, battery-optimization prompt and a
  three-finger statistics overlay.
- **Build and test tooling.** `scripts/build-mac.sh`, `scripts/build-android.sh`, a headless
  wire-protocol probe (`tools/probe.py`) and a fake host for tablet testing
  (`tools/fakehost.py`).
- **Protocol documentation.** [docs/protocol.md](docs/protocol.md) for the wire and control
  protocols, and [docs/architecture.md](docs/architecture.md) for the implementation.

### Security

- The 0.1.0 protocol is unencrypted and unauthenticated. Use USB or a trusted network. Pairing
  and encryption are specified for v2 but are not part of this release. See
  [SECURITY.md](SECURITY.md).

[0.2.0]: https://github.com/andresmarpz/sidetab/releases/tag/v0.2.0
