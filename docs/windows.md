# Windows host

The Windows host gives a Windows 10 or 11 PC the same features as the Mac:
- a real extended display the user can arrange in Settings → Display;
- the pointer crossing edges;
- USB and Wi-Fi;
- native 2400×1600 tiled streams;
- lossless stills;
- pairing.

It speaks the same wire protocol (`protocol.md` + `pairing.md`, v3) and the same control protocol, so the tablet app and the Rune desktop app work with it unchanged.

```
┌──────────────────────── Windows PC ────────────────────────┐
│ sidetab.exe (Rust + Rune, the same app/ crate)             │
│   ├─ adb watcher (adb.exe), settings in %APPDATA%\Sidetab  │
│   └─ spawns ─► sidetab-engine.exe (Rust, windows/)          │
│        ├─ virtual monitor: Virtual Display Driver (IDD)    │
│        ├─ capture: DXGI Desktop Duplication + dirty rects  │
│        ├─ encode: Media Foundation H.264 (hardware MFT)    │
│        ├─ TCP server + mDNS (_sidetab._tcp)                │
│        └─ input: SendInput (absolute, virtual desktop)     │
└────────────────────────────────────────────────────────────┘
```

## Layout

`windows/` is its own Cargo workspace with a binary crate `sidetab-engine`. It builds:
- natively with `cargo build --release` on Windows;
- from macOS with `cargo xwin build --release --target x86_64-pc-windows-msvc`, for compile checks.

Target `x86_64-pc-windows-msvc` first. `aarch64-pc-windows-msvc` is a stretch goal.

Crates: `windows` (windows-rs, the Win32 / DXGI / D3D11 / Media Foundation features needed), `p256`, `aes-gcm`, `hkdf`, `sha2`, `rand`, `serde`/`serde_json`, `mdns-sd`, `png`, `base64`. Avoid an async runtime; use threads and channels, like the Mac engine's queues.

## Virtual display

Windows can only add a real monitor through an **Indirect Display Driver** (IDD). The driver must be signed, so we do not ship our own. We use the open-source, signed **Virtual Display Driver** (github.com/VirtualDrivers/Virtual-Display-Driver, MIT):

- **Install.** The user installs it once, from the project's signed release installer or through `winget`.
  - The desktop app detects a missing driver: the engine emits `{"event":"driver","installed":false,"url":"…"}`.
  - The app then shows "Install the display driver" with a button that opens the release page. Sidetab never installs drivers silently.
- **Control.** The implementer must read the driver's current docs and source and use its supported control surface: its settings XML (resolutions, refresh rates, monitor count) and/or its named-pipe commands, to:
  - add exactly one monitor with the tablet's resolution set, refresh 60 (120 if offered);
  - make it active when a client activates;
  - remove or disable it when the client deactivates or disconnects.
- **Required behaviour:**
  - Every connection reuses the same monitor identity, so Windows remembers its position.
  - Scaling: Windows applies per-monitor DPI scaling, not HiDPI backing stores. The `scale` presets map to the monitor's DPI scaling: 1.0 → 100%, 1.25 → 125%, 1.5 → 150%, 2.0 → 200%, set with the display-config API (`DisplayConfigSetDeviceInfo` with the DPI-scale request) or the driver's own mechanism.
    - The stream stays at the panel's native pixels (2400×1600 tiled), so text stays exact.
  - Position `left`/`right`/`auto`: use `SetDisplayConfig` / `ChangeDisplaySettingsEx` to place it next to the leftmost or rightmost monitor, top-aligned with the primary. `auto` leaves it where Windows remembers.
  - On engine exit, crash or SIGTERM equivalent (`SetConsoleCtrlHandler`, job object), the virtual monitor must go away. A watchdog that is the engine's own child process, or the driver's own idle timeout if it has one, is acceptable. Document which.

## Capture

- Use DXGI **Desktop Duplication** (`IDXGIOutput1::DuplicateOutput`, or `DuplicateOutput1` with `DXGI_FORMAT_B8G8R8A8_UNORM`) on the virtual monitor's output.
- `GetFrameDirtyRects` and `GetFrameMoveRects` give the dirty regions. Treat a move rect's destination as dirty. They feed tiles and DIRTY exactly like ScreenCaptureKit's dirty rects on the Mac.
- The **pointer is not in the duplicated image.** Read `DXGI_OUTDUPL_FRAME_INFO.PointerPosition` and `GetFramePointerShape`, and composite the cursor yourself (monochrome, color and masked-color shapes) into the frame you encode **and** into stills.
  - Dirty the cursor's old and new rects when it moves or changes shape.
- Handle `DXGI_ERROR_ACCESS_LOST` (mode changes, UAC secure desktop, lock screen) by recreating duplication.
  - During the secure desktop, send nothing new: the tablet keeps the last picture.
- Wake: `AcquireNextFrame` with a timeout. The screen only produces frames when something changes, like on the Mac.
- Duplication runs on its **own D3D11 device**. `AcquireNextFrame` holds its device's lock while it waits, so sharing the device with the VideoProcessor / MFTs stalls every encode. Frames reach the encode device through a small ring of shared textures.
- Pace captured frames to the CONFIG fps (DWM can deliver more frames than the virtual monitor's refresh rate).

## Encode

- Media Foundation H.264 **hardware** encoder MFT (`MFTEnumEx` with `MFT_ENUM_FLAG_HARDWARE`; NVIDIA, AMD and Intel all provide one). Fall back to the software `CLSID_CMSH264EncoderMFT` and log it.
- Settings:
  - Low latency on (`CODECAPI_AVLowLatencyMode`).
  - No B-frames (`CODECAPI_AVEncMPVDefaultBPictureCount = 0`).
  - High profile.
  - CBR or peak-constrained VBR at the configured bitrate (split across tiles as on the Mac).
  - GOP = keyframes only on demand. Force IDR with `CODECAPI_AVEncVideoForceKeyFrame`.
  - Quality floor through `CODECAPI_AVEncVideoMaxQP` where supported.
- **Input:**
  - Convert BGRA → NV12 on the GPU with the D3D11 Video Processor, and feed DXGI surfaces (`MFCreateDXGISurfaceBuffer` + `IMFDXGIDeviceManager`).
  - Copy to CPU only for the fallback path and for stills.
- Output: Annex-B with SPS/PPS on every IDR. Check whether the MFT emits Annex-B (most do) or needs converting.
- Tiles: the same 2×2 cut as the Mac (separate encoder per tile). The tablet's decoder needs it at 2400×1600.

## Input

`SendInput` with `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK`. Map normalized tablet coordinates to the virtual monitor's rectangle in virtual-desktop coordinates, using the same edge clamping as the Mac.
- Scroll: `MOUSEEVENTF_WHEEL` / `MOUSEEVENTF_HWHEEL`. Convert pixel deltas to wheel deltas (120 per notch, accumulate fractions).
- Right-click: down plus up.
- Release any held button on disconnect.

## Network, pairing, stills

Same as the Mac engine. For the network:
- TCP 7878 with `TCP_NODELAY`.
- mDNS via `mdns-sd`.
- Allow the engine through Windows Firewall: on first run, the app shows how, or the installer adds a rule for private networks only.

USB uses `adb reverse` exactly as on the Mac.

Data dir: `%APPDATA%\Sidetab`. Identity and trust files are as in `pairing.md`.

## Desktop app on Windows

The Rune app (`app/`) builds for Windows:
- `#[cfg]`-gated paths (`%APPDATA%`, `adb.exe` discovery: `%LOCALAPPDATA%\Android\Sdk\platform-tools`, `ANDROID_HOME`, `PATH`);
- `sidetab-engine.exe` next to the app;
- no macOS permission rows; instead, the driver row.

## Packaging

`scripts/build-windows.ps1` produces `dist/Sidetab-windows-x64.zip` containing `sidetab.exe`, `sidetab-engine.exe`, `sidetab.apk` and a README that links to the driver installer. An MSI is a later step.

`scripts/install-windows.ps1` installs per user. When no `adb.exe` is where the app looks, it downloads Google's platform-tools into `%LOCALAPPDATA%\Android\Sdk\platform-tools` and adds that folder to the user PATH (no admin). Pass `-NoAdb` to skip; Wi-Fi tablets don't need adb.

## Testing without the user's PC

- `cargo xwin build` from macOS for compile checks.
- A GitHub Actions `windows-latest` job runs `cargo build`, `cargo test`, and a loopback test. It starts the engine with a **fake capture source** (`--fake-source`), pushes a known animated BGRA image through the real encoder path (the software MFT on CI), and runs `tools/probe.py` against it, including the handshake, pairing, tiles and stills.
- Behind `--fake-source`, the virtual-display and capture modules are traits, so CI can test everything except the driver and DXGI.
- Real hardware testing happens later on the user's PC. Keep a checklist in `windows/TESTING.md`.
