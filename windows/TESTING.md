# Sidetab Windows Engine — Manual Real-PC Test Checklist

This checklist verifies the Windows host engine (`windows/sidetab-engine.exe`) on a real Windows 10/11 PC with a GPU, the Virtual Display Driver, and a real Android tablet.

---

## Virtual Display Driver (VDD) Control Approach & Citations

The Windows engine integrates with **Virtual Display Driver** (`github.com/VirtualDrivers/Virtual-Display-Driver`, MIT).
Implementation details were derived directly from the upstream source at commit `dc71c439285e` (release `26.12.3`) and its companion app `VirtualDrivers/Virtual-Driver-Control`:

- **Driver installation & paths** (`Virtual Display Driver (HDR)/MttVDD/Driver.cpp`, `MttVDD.inf`, `Virtual-Driver-Control/src/main/services/driver-service.ts`):
  - UMDF binary: `C:\Windows\System32\drivers\UMDF\MttVDD.dll`
  - Hardware ID: `Root\MttVDD`, device description `Virtual Display Driver`, default EDID monitor name `VDD by MTT`
  - Config folder: `HKLM\SOFTWARE\MikeTheTech\VirtualDisplayDriver` value `VDDPATH`, defaulting to `C:\VirtualDisplayDriver` (`Driver.cpp:103, 2498-2526`)
  - Config XML: `<confpath>\vdd_settings.xml` (`<monitors><count>`, `<global><g_refresh_rate>`, `<resolutions><resolution>`)
- **Named pipe** (`Driver.cpp:52, 2180-2455`, `Virtual-Driver-Control/src/main/services/pipe-client.ts`):
  - Path: `\\.\pipe\MTTVirtualDisplayPipe`, SDDL `D:(A;;GA;;;WD)` (non-admin accessible), one-shot message pipe taking UTF-16LE commands (`PING`, `SETDISPLAYCOUNT`, etc.)
  - Used for driver liveness detection (`PING`).
  - `RELOAD_DRIVER` is **never** sent: upstream `ReloadDriver(HANDLE hPipe)` (`Driver.cpp:2171-2177`) passes the Win32 pipe handle to `WdfObjectGet_IndirectDeviceContextWrapper` (upstream issue #351; also blocked in `Virtual-Driver-Control`).
- **Activate / deactivate without UAC**:
  - Upstream `loadSettings()` clamps `<count>0</count>` to `1` (`Driver.cpp:2743-2746`), and PnP device disable/restart requires administrator elevation.
  - Therefore, Sidetab keeps the single VDD monitor configured in `vdd_settings.xml` and **attaches / detaches its display path via the unprivileged Windows CCD API (`QueryDisplayConfig` / `SetDisplayConfig`)**.
  - This preserves the exact `(adapterId, targetId)` monitor identity across sessions (so Windows remembers `position = "auto"`), moves windows back to physical displays immediately on detach, and requires zero UAC prompts.
- **Crash cleanup**:
  - VDD has no built-in idle timeout. While a virtual monitor is active, `sidetab-engine.exe` spawns a hidden child watchdog (`--watchdog-detach`) that waits on the parent process handle and detaches the VDD display path via `SetDisplayConfig` if the engine crashes or is force-killed (`taskkill /F`).

### Known Risks to Watch During Real-PC Testing

1. **First-time custom resolution (`2400×1600`)**: VDD only reads `vdd_settings.xml` when the UMDF device initializes. If `2400×1600` is not yet in `C:\VirtualDisplayDriver\vdd_settings.xml`, Sidetab appends it (if the folder is user-writable) and logs a message; you may need to restart the Virtual Display Driver once (via Virtual Driver Control or Device Manager → Disable/Enable) — or add `2400×1600 @ 60` in Virtual Driver Control — so Windows exposes that exact mode.
2. **ACLs on `C:\VirtualDisplayDriver`**: If installed by an elevated installer without user write permissions, non-elevated `sidetab-engine.exe` cannot edit `vdd_settings.xml` directly (it logs the error and uses the closest available mode).
3. **Undocumented CCD DPI scale codes (`-3` / `-4`)**: `DisplayConfigGetDeviceInfo(-3)` / `DisplayConfigSetDeviceInfo(-4)` are the standard de-facto Windows APIs for per-monitor scaling, but verify that 100%, 125%, 150%, and 200% apply cleanly on your Windows build.
4. **Hardware MFT quirks (NVENC / QSV / AMF)**: Hardware encoders on Windows are asynchronous MFTs (`MF_TRANSFORM_ASYNC`). Verify low latency, IDR forcing on `KEYFRAME_REQUEST`, and clean fallback if an adapter rejects D3D11 manager or `MaxQP`.
5. **Single-monitor / headless PC**: Detach intentionally refuses to detach if VDD is the *only* active display (so you don't black out a headless PC).

---

## Checklist

### 1. Build & Missing-Driver Detection

- [ ] Build on Windows:
  ```powershell
  cd windows
  cargo build --release
  cargo test --release -- --nocapture
  ```
  Confirm all unit tests and Rust loopback e2e tests pass (software MFT).
- [ ] **Before installing VDD**, run:
  ```powershell
  .\target\release\sidetab-engine.exe --control-stdio --data-dir "$env:TEMP\sidetab-nodrv"
  ```
  - [ ] Confirm stdout emits `{"event":"identity",...}`, `{"event":"trusted","clients":[]}`, `{"event":"driver","installed":false,"url":"https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest"}`, `{"event":"ready","port":7878,...}`.
  - [ ] Confirm `driver` repeats every 5 seconds while missing.
  - [ ] Send `{"cmd":"quit"}` on stdin; confirm clean exit code `0`.

### 2. Driver Install & Resolution Setup

- [ ] Install **Virtual Display Driver** from https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest (recommended: `VirtualDriverControl` portable `.exe` → Dashboard → **Download & install**, or `winget install VirtualDrivers.Virtual-Display-Driver`).
- [ ] In Virtual Driver Control (or `C:\VirtualDisplayDriver\vdd_settings.xml`), confirm:
  - [ ] Monitor count = `1`
  - [ ] Tablet native resolution (e.g., `2400×1600 @ 60`, plus `120` if supported) is listed in `vdd_settings.xml` (restart the driver once if you added it manually).
  - [ ] `<HardwareCursor>true</HardwareCursor>` (default).
- [ ] Re-run `sidetab-engine.exe --control-stdio --data-dir "$env:APPDATA\Sidetab"`:
  - [ ] Confirm stdout emits `{"event":"driver","installed":true,...}`.
  - [ ] Allow `sidetab-engine.exe` through Windows Defender Firewall for **Private** networks only (keep Public unchecked).

### 3. Loopback Probe Test (`--fake-source` with real Media Foundation encoder)

- [ ] Start engine with `--fake-source`:
  ```powershell
  .\windows\target\release\sidetab-engine.exe --fake-source --no-bonjour --port 7879 --data-dir "$env:TEMP\st-eng"
  ```
- [ ] Run `tools/probe.py` against it (tiled `2400×1600` + stills + keyframe request):
  ```powershell
  python tools\probe.py --host 127.0.0.1 --port 7879 --data-dir "$env:TEMP\st-probe" --pair auto `
    --size 2400x1600 --stills --seconds 5 `
    --modes '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]' `
    --keyframe-request-at 2 --png "$env:TEMP\probe-win.png"
  ```
  - [ ] Exit code `0`, `CONFIG` has `"protocol": 3`, `tilesX: 2`, `tilesY: 2`, `partial > 0`, `stills > 0`, `dirty > 0`, `KEYFRAME_REQUEST` satisfied `< 500 ms`.
  - [ ] Inspect `%TEMP%\probe-win.png`: sharp test pattern, no tile seam misalignment, no garbled colors.
- [ ] Re-run `probe.py` with the same `--data-dir` and `--pair none`:
  - [ ] Confirm `HANDSHAKE ... known=True local_trust=True`, skips pairing, streams immediately.

### 4. USB Connection with `adb` & Real Tablet

- [ ] Connect Android tablet over USB with USB debugging enabled.
- [ ] Run `adb reverse tcp:7878 tcp:7878` (or let `sidetab.exe` do it).
- [ ] Start Sidetab (or `sidetab-engine.exe --data-dir "$env:APPDATA\Sidetab"`).
- [ ] Confirm:
  - [ ] USB one-click pairing: the engine emits `usbPairRequest` with the tablet's id and name and **no code**; pressing **Pair** in the app emits `pairDone` (`"method":"usb"`) and updates `trusted.json`. Nothing pairs silently.
  - [ ] Virtual display attaches in Windows Settings → System → Display at `2400×1600` (native tablet resolution).
  - [ ] Check stderr log: confirms **hardware Media Foundation H.264 MFT** (NVIDIA / Intel / AMD) was selected with `d3d=true` (note if it fell back to `CMSH264EncoderMFT`).
  - [ ] Drag a window from the primary monitor onto the tablet screen — smooth motion, low latency, pointer crosses the edge cleanly.
  - [ ] Reconnect tablet: confirm `known=true` (no re-pairing).

### 5. Wi-Fi Discovery, Pairing, Forget & Rename

- [ ] Unplug USB; connect PC and tablet to the same local Wi-Fi network.
- [ ] Confirm tablet discovers the PC via mDNS (`_sidetab._tcp`, TXT `os=windows`, `proto=3`, host name).
- [ ] Test **Reject** first: tap Pair on tablet, verify identical 6-digit code (`XXX XXX`) on both screens, click **Don't pair** on PC → tablet shows declined and disconnects cleanly.
- [ ] Test **Accept**: tap Pair again, verify 6-digit codes match, accept on both devices → pairs and starts streaming over Wi-Fi (`transport: "wifi"`).
- [ ] Test **QR**: send `{"cmd":"pairQR"}`, scan the emitted URI from the tablet → `pairDone` with `"method":"qr"` and no code on screen. The token is single use and expires after 120 s (`--qr-ttl-seconds` shortens it).
- [ ] Test **Rename** (`{"cmd":"rename","name":"My Studio PC"}`): confirm mDNS name and next `HOST_HELLO` update.
- [ ] Test **Forget** (`{"cmd":"forget","id":"<tablet id>"}`): confirm tablet receives `BYE {"reason":"unpaired"}`, disconnects, and requires pairing again.

### 6. Arrangement in Windows Settings → Display

- [ ] With `position: "auto"` (default): drag the virtual monitor to a custom position (e.g., above or bottom-left of primary) in **Settings → System → Display**, click Apply.
- [ ] Disconnect tablet → confirm virtual monitor disappears from Settings → Display and open windows move back to the primary monitor.
- [ ] Reconnect tablet → confirm Windows restores the exact remembered position.
- [ ] Configure `position: "left"` → confirm virtual monitor snaps to the left of the leftmost monitor, top-aligned with primary (`y = 0`).
- [ ] Configure `position: "right"` → confirm virtual monitor snaps to the right of the rightmost monitor, top-aligned with primary.

### 7. DPI Scaling Presets

- [ ] Cycle scale presets via app/control (`configure` command): `1.0` (100%), `1.25` (125%), `1.5` (150%), `2.0` (200%).
  - [ ] Confirm Windows Settings → System → Display reflects each percentage on the virtual monitor.
  - [ ] Confirm the stream resolution stays at native `2400×1600` pixels (UI gets larger/smaller, text stays sharp).
- [ ] Change scale manually in **Settings → System → Display** (e.g. from 200% to 150%):
  - [ ] Confirm engine detects the change within ~1–2 s and emits `{"event":"scale","scale":1.5}` without bouncing back.

### 8. Tiled Stream & Performance

- [ ] Verify 2×2 tiled mode at `2400×1600 @ 60 fps`:
  - [ ] Open a browser / editor and scroll rapidly across the center horizontal and vertical seams — verify zero tearing between tiles.
  - [ ] Move a small cursor/animation in one corner — confirm low bitrate / partial tile updates (stats `mbps` drops when mostly static).
  - [ ] Check CPU usage in Task Manager at 50–80 Mbps — AES-256-GCM + HW MFT should stay well under ~10% total CPU.

### 9. Lossless Stills Pixel Check

- [ ] Open crisp colored UI elements (red/blue small text on dark background, colored SVG icons, 1px borders) on the virtual display.
- [ ] Stop moving for > 200 ms:
  - [ ] Confirm color fringing from 4:2:0 H.264 snaps to razor-sharp lossless RGB pixels.
- [ ] Scroll or move a window over that region:
  - [ ] Confirm stale still pixels clear immediately on frame presentation (`DIRTY 0x85`), with zero ghostly remnants.
- [ ] Toggle `lossless: false` via `configure`:
  - [ ] Confirm existing still overlay clears cleanly; toggling back to `true` re-settles quiet blocks.

### 10. Cursor Compositing

- [ ] Move the standard arrow cursor across the virtual display — visible, smooth, zero double cursor, zero trail/ghosting when moving over a static desktop.
- [ ] Hover over text input (I-beam monochrome cursor) on BOTH white and black backgrounds — verify visibility and XOR inversion work properly.
- [ ] Hover over window resize handles / colored cursors — verify shape updates cleanly.
- [ ] Move cursor back onto primary physical monitor — confirm cursor disappears cleanly from the virtual display (including from stills!).

### 11. Touch Input & Edge Cases

- [ ] Single tap clicks accurately at corners and center (including when virtual monitor is placed to the **left** of primary at negative X coordinates!).
- [ ] One-finger drag selects text / drags windows smoothly.
- [ ] Long press opens right-click context menu.
- [ ] Two-finger vertical and horizontal drag scrolls smoothly in natural direction (verify small slow drags don't get swallowed).
- [ ] Start a one-finger drag on the tablet and unplug USB mid-drag → confirm left mouse button is released cleanly (PC cursor is not stuck dragging!).

### 12. Sleep, Lock Screen & UAC Secure Desktop

- [ ] Press `Win + L` (Lock screen) while connected:
  - [ ] Confirm tablet holds the last frame (does not disconnect or crash; stderr logs `DXGI_ERROR_ACCESS_LOST`).
  - [ ] Unlock Windows → confirm streaming resumes automatically within ~1 s.
- [ ] Trigger a UAC prompt (e.g. open elevated Command Prompt):
  - [ ] Confirm tablet holds the last frame during the secure desktop and resumes cleanly after dismissing UAC.
- [ ] Put PC to Sleep and wake it up → confirm clean reconnect or clean recovery.

### 13. Standby / Multi-Host Switching

- [ ] Connect tablet in standby (`active: false`) or swipe away to another host:
  - [ ] Confirm virtual display detaches immediately while TCP connection stays alive (standby pings).
- [ ] Swipe back (`ACTIVATE true`):
  - [ ] Confirm virtual display re-attaches and picture appears within ~1.5 s.

### 14. Unplug, Exit & Crash Cleanup

- [ ] Unplug USB cable (or turn off tablet Wi-Fi) → virtual monitor detaches cleanly once TCP drop is detected.
- [ ] Clean exit (`Ctrl+C`, `{"cmd":"quit"}`, or closing stdin in `--control-stdio`) → virtual monitor detaches and process exits `0`.
- [ ] **Crash / force-kill test**: while streaming, run:
  ```powershell
  taskkill /F /IM sidetab-engine.exe
  ```
  - [ ] Confirm the hidden `--watchdog-detach` child process detects the crash and **detaches the virtual monitor automatically** within ~1 s, returning all windows to your physical display, and then exits (no lingering `sidetab-engine.exe` in Task Manager).

### 15. Packaging Script

- [ ] Run `powershell -ExecutionPolicy Bypass -File scripts\build-windows.ps1`:
  - [ ] Confirm `dist\Sidetab-windows-x64.zip` is created containing `sidetab.exe`, `sidetab-engine.exe`, `README.txt` (and `sidetab.apk` if present in `dist\`).
