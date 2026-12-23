# Windows host

The Windows host builds the same Blood engine as the macOS host. It gives a Windows 10 or
11 PC the same features:
- a real extended display the user can arrange in Settings → Display;
- the pointer crossing edges;
- USB and Wi-Fi;
- native 2400×1600 tiled streams;
- lossless stills and lossless regions;
- pairing and encryption.

It speaks the same wire protocol (`protocol.md` + `pairing.md`, v3) and the same control
protocol, so the tablet app and the desktop app work with it unchanged.

```text
┌──────────────────────── Windows PC ────────────────────────┐
│ sidetab.exe (Blood panel)                                  │
│   ├─ adb watcher (adb.exe), settings in %APPDATA%\Sidetab  │
│   └─ spawns ─► sidetab-engine.exe (Blood engine)            │
│        ├─ virtual monitor: Virtual Display Driver (IDD)    │
│        ├─ capture: DXGI Desktop Duplication + dirty rects  │
│        ├─ encode: direct NVENC or Media Foundation H.264   │
│        ├─ TCP server + mDNS (_sidetab._tcp)                │
│        └─ input: SendInput (absolute, virtual desktop)     │
└────────────────────────────────────────────────────────────┘
```

## Layout

The engine is in `engine/`:
- `engine/*.blood` holds the server, pairing, sessions and streaming, shared with macOS.
- `engine/native/win/*.cpp` holds the Windows bindings behind `engine/native/platform.h`:
  display, capture, encoder (Media Foundation and NVENC), regions, input, crypto and system.
- `engine/native/win/selftest*.cpp` holds the native self-tests for those bindings.

The desktop panel is the `panel` Blood package in `app/`: `app/*.blood` holds its state, views
and platform services, and `app/native/panel_win.c` the notification-area icon/menu, Run-key
login item, AppUserModelID and window focus/minimize/max-size bindings.

Build for Windows from macOS or Linux with xwin, clang and lld:

```sh
./scripts/build-windows.sh
```

`scripts/build-windows.sh` sources `scripts/windows-sdk.sh`, builds `engine.main` and
`panel.main` for `x86_64-pc-windows-msvc`, fetches the Visual C++ runtime, and writes
`dist/Sidetab-windows-x64.zip`. It contains `sidetab.exe`, `sidetab-engine.exe`, the CRT DLLs,
the install scripts, `README.txt` and `sidetab.apk` when built.

Target `x86_64-pc-windows-msvc` only. Windows aarch64 is not built.

## Virtual display

Windows can only add a real monitor through an **Indirect Display Driver** (IDD). The driver
must be signed, so Sidetab does not ship one. It uses the open-source, signed **Virtual
Display Driver** (github.com/VirtualDrivers/Virtual-Display-Driver, MIT).

- **Install.** The user installs it once, from the project's signed release installer or
  `winget install VirtualDrivers.Virtual-Display-Driver`.
  - The engine detects the driver and emits `{"event":"driver","installed":false,"url":"…"}`.
  - The panel shows "Install the display driver" and opens the release page. Sidetab never
    installs drivers silently.
- **Driver interface.** The bindings follow the driver at commit `dc71c439285e` (release
  `26.12.3`) and its Virtual Driver Control app:
  - UMDF binary `C:\Windows\System32\drivers\UMDF\MttVDD.dll`.
  - Hardware ID `Root\MttVDD`; default EDID name `VDD by MTT`.
  - Config folder from `HKLM\SOFTWARE\MikeTheTech\VirtualDisplayDriver` value `VDDPATH`,
    defaulting to `C:\VirtualDisplayDriver`.
  - Config XML `<confpath>\vdd_settings.xml` holds `<monitors><count>`, `<global>
    <g_refresh_rate>` and `<resolutions><resolution>`.
  - Named pipe `\\.\pipe\MTTVirtualDisplayPipe` accepts UTF-16LE commands. The engine only
    sends `PING` and reads `PONG` with `CallNamedPipeW` for liveness. The driver disconnects
    after the reply, so the write and read must use one `CallNamedPipeW` call.
  - The engine never sends `RELOAD_DRIVER`: upstream passes the Win32 pipe handle to the UMDF
    context wrapper, and the control app blocks it too.
- **Attach and detach without UAC.** The engine keeps the single configured VDD monitor and
  attaches or detaches its display path with the unprivileged CCD API
  (`QueryDisplayConfig` / `SetDisplayConfig`). The monitor identity `(adapterId, targetId)`
  stays the same, so Windows remembers its position. A named mutex
  `Local\SidetabVddActive` marks a live engine. At startup the engine detaches a path left
  attached by a dead engine.
- **Crash cleanup.** `sidetab-engine.exe` spawns a hidden child with `--watchdog-detach`
  while a monitor is active. The child waits on the parent process, then detaches the display
  path when the parent exits or is force-killed.
- **Mode.** When `2400×1600` is missing from `vdd_settings.xml`, the engine appends it if the
  folder is writable and logs that the driver must be restarted once. It then applies the best
  available mode.
- **Scale.** The `scale` presets map to per-monitor DPI scaling: 1.0 → 100%, 1.25 → 125%,
  1.5 → 150%, 2.0 → 200%. The engine uses the standard CCD DPI requests with types `-3`
  (get) and `-4` (set). The stream stays at the panel's native pixels, so text stays exact.
- **Position.** `left` and `right` move the virtual monitor beside the leftmost or rightmost
  monitor, top-aligned with the primary. `auto` keeps the position Windows remembers.
- **Single monitor.** Detach refuses to remove VDD when it is the only active display, so a
  headless PC does not go black.

## Capture

- DXGI **Desktop Duplication** (`IDXGIOutput1::DuplicateOutput`) runs on its own D3D11 device.
  `AcquireNextFrame` holds that device's lock while it waits, so the video processor and
  encoders use other devices. Frames reach the encode device through a small ring of shared
  textures.
- `GetFrameDirtyRects` and `GetFrameMoveRects` feed tiles and DIRTY. A move rect's destination
  is dirty.
- Capture reads the pointer separately with `DXGI_OUTDUPL_FRAME_INFO.PointerPosition` and
  `GetFramePointerShape`. It composites monochrome, color and masked-color cursors on the GPU
  into the encoded frame and into stills, and dirties the old and new cursor rectangles.
- `DXGI_ERROR_ACCESS_LOST` (mode changes, lock screen, UAC secure desktop) recreates
  duplication. During the secure desktop no new frame is sent.
- `AcquireNextFrame` waits with a timeout. Captured frames are paced to the CONFIG fps.
- The perf line has `cap.present` (desktop present to acquired) and `cap.interval` (between
  presents). The log says when the capture GPU query gives up after 100 ms.
- The capture path detects a software display adapter and disables lossless regions there.
  Set `SIDETAB_REGIONS_WARP=1` to allow WARP for tests. `SIDETAB_CAPTURE_VARIANT` selects a
  capture benchmark variant for the native self-test.

## Scheduling and power

- Capture, encode and stream threads raise their thread priority. `SIDETAB_THREAD_ROLE=mmcss`
  joins the MMCSS "Capture" task instead, for comparison.
- While a session streams, a power request keeps the display and the system awake
  (`powercfg /requests` shows it).

## Encode

- The direct NVENC path loads `nvEncodeAPI64.dll` from System32 on NVIDIA adapters. Each tile
  keeps a private D3D11 device and registers a `DXGI_FORMAT_B8G8R8A8_UNORM` texture, so the
  tile is copied straight to NVENC without a BGRA→NV12 pass. It uses NVENC API v11.1, preset
  P1, ultra-low-latency tuning and CBR with a one-frame VBV. See
  [windows-nvenc.md](windows-nvenc.md).
- Otherwise Media Foundation H.264 hardware MFTs (`MFTEnumEx` with
  `MFT_ENUM_FLAG_HARDWARE`, NVIDIA/AMD/Intel) encode through a D3D11 Video Processor. The
  engine falls back to the software `CMSH264EncoderMFT` and logs which backend it chose.
- Settings: low latency on, no B-frames, High profile, CBR or peak-constrained VBR at the
  configured bitrate split across tiles, keyframes only on demand plus a 10 s refresh,
  `CODECAPI_AVEncVideoMaxQP` where supported, `CODECAPI_AVEncCommonQualityVsSpeed = 0` for
  hardware MFTs, and Annex-B output with SPS/PPS on every IDR.
- The engine sets `NVIDIA Prefer Maximum Performance` in the NVIDIA driver profile at startup
  and removes it with `--remove-gpu-profile` (used by the uninstaller) or when uninstalling.
  `engine/native/win/nvapi.cpp` contains the driver settings calls.

## Input

`SendInput` with `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` maps normalized tablet
coordinates to the virtual monitor rectangle. Scroll uses `MOUSEEVENTF_WHEEL` and
`MOUSEEVENTF_HWHEEL`, accumulating fractional wheel notches. Right-click sends down and up.
A held button is released on disconnect. The engine loop injects input, so touches do not wait
behind frame work.

## Network, pairing, stills and regions

- TCP 7878 with `TCP_NODELAY`, listening on IPv4 and IPv6.
- `send` returns while data still waits in the kernel. The `[perf]` line shows the largest unsent
  value of the last second (`net.unsent`, from `SIO_TCP_INFO`) beside the engine's own backlog.
- mDNS advertises `_sidetab._tcp` with the host id, name, OS and protocol version.
- Allow `sidetab-engine.exe` through Windows Firewall for Private networks only. Windows may
  show the prompt on first bind; check the active network profile is Private.
- USB uses `adb reverse tcp:7878 tcp:7878` exactly as on macOS.
- The data directory is `%APPDATA%\Sidetab`. Identity and trust files match `pairing.md`.
- Lossless regions default off on Windows. The setting still saves `true` or `false`, and the
  user can turn them on. Capture disables them on software display adapters.

## Packaging

- `scripts/build-windows.sh` (or `scripts/build-windows.ps1` with bash) produces
  `dist/Sidetab-windows-x64.zip`.
- `scripts/install-windows.ps1` installs per user in
  `%LOCALAPPDATA%\Programs\Sidetab`, creates a Start menu shortcut and an Apps entry, and
  downloads Android platform-tools if `adb.exe` is missing. `scripts/uninstall-windows.ps1`
  removes it and calls `--remove-gpu-profile`. Neither script touches the display driver or
  firewall rules.
- The panel embeds its icon and version resource from `app/windows/sidetab.rc`.

## Testing

### Automated

- `blood check`, `blood test --release`, and the Windows target check:
  `source scripts/windows-sdk.sh; BLOOD_TARGET=x86_64-pc-windows-msvc blood check`.
- `.github/workflows/blood.yml` runs the Windows native self-test on `windows-latest`, builds
  `sidetab-engine.exe`, and runs `tools/stream_check.py` (classic, hybrid, stills, tiled,
  keyframe, regions, regions with copy, two-core affinity) and `tools/interop_v3.py`.
- `.github/workflows/windows.yml` cross-builds the Windows app, renders every panel scene and
  popover under WARP with `tools/panel_snapshots.py` (through
  `tools/windows_panel_e2e.py --snaps`), runs the fake-source `tools/panel_check.py`
  end-to-end and text-centre check, checks the maximized window clamps to the 600×960 pt
  maximum, captures a desktop screenshot, and compares the Windows snapshots per region
  against macOS in the `macos-parity` job with `tools/panel_parity.py`.
- The native self-test compiles `engine/native/win/selftest*.cpp` and runs capture, encoder,
  system and region checks. On a machine without a hardware adapter, set
  `SIDETAB_REGIONS_WARP=1` to allow WARP for the region checks.
- `tools/bench/real_capture.py` runs the real-capture benchmark on a Windows PC with the
  driver installed. It starts `dist/build-windows/sidetab-engine.exe`, runs
  `tools/bench/workload.ps1` on the virtual monitor, and prints the probe results and engine
  stats.

### Manual real-PC checklist

Use a Windows 10/11 PC with a GPU, the Virtual Display Driver and an Android tablet.

1. **Build and driver detection**
   - Build `dist/Sidetab-windows-x64.zip` with `scripts/build-windows.sh`.
   - Before installing the driver, run
     `sidetab-engine.exe --control-stdio --data-dir %TEMP%\sidetab-nodrv`.
   - Check stdout emits `identity`, `trusted`, `driver` with `"installed":false` and the
     release URL, then `ready` with port 7878. `driver` repeats every 5 s.
   - Send `{"cmd":"quit"}` and check exit code 0.
2. **Driver and resolution**
   - Install the Virtual Display Driver and add the tablet's native resolution (for example
     `2400×1600 @ 60`) to `vdd_settings.xml`, then restart the driver once.
   - Start the engine and check `driver` reports `"installed":true`.
   - Allow `sidetab-engine.exe` on Private networks only.
3. **Loopback probe**
   - Run `tools/stream_check.py --engine dist\build-windows\sidetab-engine.exe --port 7950
     --label classic -- --seconds 10`.
   - Check exit 0, CONFIG protocol 3, tiles `2x2`, stills, dirty rects and a keyframe request.
   - Inspect the PNG for a sharp test pattern, no tile seam and no color error.
4. **USB**
   - Enable USB debugging and plug in the tablet. Check `adb reverse tcp:7878 tcp:7878`.
   - Pair over USB with one click in the panel (`usbPairRequest`); nothing pairs silently.
   - Check the monitor appears at the native resolution and the log names the NVENC or
     Media Foundation backend.
   - Drag a window across the edge. Reconnect and check `known=true`.
5. **Wi-Fi, QR and trust changes**
   - On the same Private network, check the tablet discovers `_sidetab._tcp` with
     `os=windows`.
   - Test reject and accept code pairing, QR pairing with `pairQR` (single use, 120 s by
     default), rename (`{"cmd":"rename","name":"…"}`) and forget
     (`{"cmd":"forget","id":"…"}` sends BYE `unpaired`).
6. **Display arrangement and scale**
   - With `auto`, move the monitor in Settings → Display, disconnect and reconnect: Windows
     restores the remembered position.
   - Test `left` and `right`, top-aligned with the primary.
   - Test scale presets 1.0, 1.25, 1.5 and 2.0. Check Settings → Display shows the percentage
     and the stream stays at native pixels.
   - Change the scale in Settings manually and check the engine emits a `scale` event within a
     second.
7. **Tiled stream and performance**
   - At 2400×1600 @ 60 fps, scroll across tile seams: no tearing.
   - Mostly static content should send partial tiles.
   - Check CPU stays modest at 50–80 Mbps.
8. **Lossless stills and regions**
   - Stop moving for more than 200 ms: sharp colored text and icons become lossless.
   - Scroll or move a window: stale still pixels clear with `DIRTY`.
   - Toggle `lossless` and `regions` with `configure`; check the logs explain a disabled path.
9. **Cursor**
   - Move arrow, I-beam (light and dark background), resize and colored cursors across the
     virtual monitor. Check no double cursor, trail or stale cursor.
   - Move the pointer back to the primary monitor and check the cursor leaves the stream and
     stills.
10. **Touch and input**
    - Tap corners and center, including a virtual monitor placed left of the primary (negative
      X), drag, long-press right-click, and two-finger vertical and horizontal scroll.
    - Unplug USB during a drag: the left button is released.
11. **Lock screen, UAC, sleep**
    - Lock the PC: the tablet keeps the last frame and resumes within about a second after
      unlock. The log names `DXGI_ERROR_ACCESS_LOST`.
    - Trigger UAC: the tablet holds during the secure desktop and resumes after.
    - Sleep and wake: the stream recovers or reconnects cleanly.
12. **Standby and switching**
    - Connect in standby (`active:false`): the display detaches while TCP stays open.
    - Activate again: the display reattaches and the picture returns in about 1.5 s.
13. **Exit and crash cleanup**
    - Unplug or quit (`quit`, Ctrl+C, stdin EOF): the virtual monitor detaches and the
      process exits 0.
    - Force-kill the parent engine process by PID (not by image name): the hidden watchdog
      child detaches the display within about 1 s and exits.
14. **Install and uninstall**
    - Run `scripts/install-windows.ps1 -Build -Launch` and check Start menu, Apps entry and
      `%APPDATA%\Sidetab`.
    - Uninstall; check the shortcut, registry key and install folder are gone. The data
      directory stays unless `-RemoveData` is passed.

### Known hardware risks

- If `vdd_settings.xml` lacks the native resolution and the folder is not user-writable, the
  engine logs the error and uses the closest available mode.
- Verify the CCD DPI scale requests (`-3`/`-4`) on the target Windows build for all four
  presets.
- Hardware MFTs are asynchronous and vary by vendor. Check low latency, forced IDR on
  keyframe request, and fallback if a driver rejects the D3D11 manager or `MaxQP`.
- NVIDIA drivers may reject `MaxQP` on the Media Foundation MFT. The engine ignores that
  failure.
- On a PC whose active adapter is Public, Windows firewall pre-checks Public. Set the home
  network to Private before allowing the engine.
