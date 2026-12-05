# Changelog

All notable changes to Sidetab are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Wire protocol v2: P-256 pairing with a numeric comparison code, AES-256-GCM encrypted
  frames, trust lists, and standby connections to several computers per tablet
  ([docs/pairing.md](docs/pairing.md)). The engine and desktop app implement it; the tablet
  integration is in progress.
- Windows host work: an initial `windows/` crate and the design for an Indirect Display Driver,
  DXGI Desktop Duplication and Media Foundation host ([docs/windows.md](docs/windows.md)).
- Repository hygiene for the public release: README, license, contribution and security guides,
  issue and pull-request templates, CI and release workflows, and an architecture refresh.

### Changed

- Project metadata, build instructions and public documentation now describe the current
  tiled-stream and lossless-still implementation.

## [0.1.0] - 2026-12-05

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

[Unreleased]: https://github.com/andresmarpz/sidetab/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/andresmarpz/sidetab/releases/tag/v0.1.0
