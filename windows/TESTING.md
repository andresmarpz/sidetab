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
  - Used for driver liveness detection (`PING` -> `PONG`, read with `CallNamedPipeW`: the driver disconnects right after replying, so a separate write-then-read loses the reply and sees 0 bytes).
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

- [x] Build on Windows:
  ```powershell
  cd windows
  cargo build --release
  cargo test --release -- --nocapture
  ```
  Confirm all unit tests and Rust loopback e2e tests pass (software MFT). *(Verified: 22/22 unit tests + 4/4 loopback e2e tests pass.)*
- [x] **Before installing VDD**, run:
  ```powershell
  .\target\release\sidetab-engine.exe --control-stdio --data-dir "$env:TEMP\sidetab-nodrv"
  ```
  - [x] Confirm stdout emits `{"event":"identity",...}`, `{"event":"trusted","clients":[]}`, `{"event":"driver","installed":false,"url":"https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest"}`, `{"event":"ready","port":7878,...}`.
  - [x] Confirm `driver` repeats every 5 seconds while missing. *(Observed repeat at 5.03 s.)*
  - [x] Send `{"cmd":"quit"}` on stdin; confirm clean exit code `0`.

### 2. Driver Install & Resolution Setup

- [ ] Install **Virtual Display Driver** from https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/latest (recommended: `VirtualDriverControl-2.0.1-x64.exe` from release `26.12.3` → Dashboard → **Download & install**; note `winget install VirtualDrivers.Virtual-Display-Driver` ships older portable zip `25.7.23` and still requires UAC inside the tool to install the UMDF driver).
- [ ] In Virtual Driver Control (or `C:\VirtualDisplayDriver\vdd_settings.xml`), confirm:
  - [ ] Monitor count = `1`
  - [ ] Tablet native resolution (e.g., `2400×1600 @ 60`, plus `120` if supported) is listed in `vdd_settings.xml` (default `26.12.3` XML only includes 1080p/1440p/2160p; restart the driver once if you added it manually).
  - [ ] `<HardwareCursor>true</HardwareCursor>` (default).
- [ ] Re-run `sidetab-engine.exe --control-stdio --data-dir "$env:APPDATA\Sidetab"`:
  - [ ] Confirm stdout emits `{"event":"driver","installed":true,...}`.
  - [ ] Allow `sidetab-engine.exe` through Windows Defender Firewall for **Private** networks only (keep Public unchecked). *(Note: if your PC's Ethernet/Wi-Fi profile is set to Public, switch it to Private in Settings → Network & internet first, otherwise Windows Firewall pre-checks Public instead of Private.)*

### 3. Loopback Probe Test (`--fake-source` with real Media Foundation encoder)

- [x] Start engine with `--fake-source`:
  ```powershell
  .\windows\target\release\sidetab-engine.exe --fake-source --no-bonjour --port 7879 --data-dir "$env:TEMP\st-eng"
  ```
- [x] Run `tools/probe.py` against it (tiled `2400×1600` + stills + keyframe request):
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
  - Recorded before pairing v3 (wire protocol 2), on the real PC:
      - [x] Exit code `0`, `CONFIG` has `"protocol": 2`, `tilesX: 2`, `tilesY: 2`, `partial > 0` (`103`), `stills > 0` (`41`), `dirty > 0` (`97`), `KEYFRAME_REQUEST` satisfied `< 500 ms` (`11.0 ms`). Chosen MFT: `NVIDIA H.264 Encoder MFT` (`d3d=false` on fake-source, `encodeMs` 6.1–8.4 ms).
      - [x] Inspect `%TEMP%\probe-win.png`: sharp test pattern, no tile seam misalignment, no garbled colors.
    - [x] Re-run `probe.py` with the same `--data-dir` and `--pair none`:
      - [x] Confirm `HANDSHAKE ... known=True local_trust=True`, skips pairing, streams immediately.
    - [x] Additional headless v2 protocol checks via `probe.py` (against `--fake-source` over LAN IP + loopback):
      - [x] Wi-Fi pairing `--pair reject` & `--pair accept` with 6-digit code match (`transport: "wifi"`, `auto: false`), `rename`, `forget`, `--standby`, `--activate-after`, `--deactivate-after`, `--two-clients` takeover, `--tamper` fatal close, and live mDNS `_sidetab._tcp` broadcast (`os=windows`, `proto=2`, `id`, `name`).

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
- [ ] **Crash / force-kill test**: while streaming, find the parent engine PID (the process *without* `--watchdog-detach`) and run:
  ```powershell
  taskkill /F /PID <engine-pid>
  ```
  *(Note: `taskkill /F /IM sidetab-engine.exe` kills BOTH the engine and its `--watchdog-detach` child simultaneously because both share the same executable name, so test crash cleanup with `/PID`.)*
  - [ ] Confirm the hidden `--watchdog-detach` child process detects the crash and **detaches the virtual monitor automatically** within ~1 s, returning all windows to your physical display, and then exits (no lingering `sidetab-engine.exe` in Task Manager).

### 15. Packaging Script & Desktop App

- [x] Build desktop app (`app/`), verify headless `--snap` scenes (`driver-missing`, `permissions`, `connected-usb`, `pairing-request` — confirms driver row present and no macOS permission rows), and launch `sidetab.exe` briefly (spawns `sidetab-engine.exe`, creates `%APPDATA%\Sidetab`, shuts down cleanly on window close).
- [x] Run `powershell -ExecutionPolicy Bypass -File scripts\build-windows.ps1`:
  - [x] Confirm `dist\Sidetab-windows-x64.zip` is created containing `sidetab.exe`, `sidetab-engine.exe`, `README.txt` (and `sidetab.apk` if present in `dist\`).

### 16. Install on Windows

A per-user install with no administrator rights. Run it again to update:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Build -Launch
```

- Stops a running Sidetab (closes the window; the engine exits with it), then copies `sidetab.exe`, `sidetab-engine.exe` and `sidetab.apk` (if built into `dist\`) to `%LOCALAPPDATA%\Programs\Sidetab\`.
- Creates `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Sidetab.lnk`. Type "Sidetab" in Start or Search to open it. The icon is embedded in `sidetab.exe` (`app/windows/sidetab.ico`; regenerate it with `scripts/make-windows-icon.py` after changing `brand/app-icon.svg`).
- Registers Settings → Apps → Installed apps → Sidetab (`HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\Sidetab`), which runs `uninstall.ps1` from the install folder. Uninstall keeps `%APPDATA%\Sidetab` (identity, paired tablets) unless given `-RemoveData`.
- Without `-Build` it installs the current release builds. `-From <folder>` installs an unzipped `Sidetab-windows-x64.zip`, which now carries `install-windows.ps1`.
- Never touches the Virtual Display Driver or firewall rules.

Firewall note: the existing "Sidetab" rules (TCP 7878, UDP 5353, Private) are bound to `windows\target\release\sidetab-engine.exe`, not to ports only, so they don't cover the installed engine. On first launch Windows added its own Private allow rules ("sidetab-engine.exe", TCP and UDP, any port) for `%LOCALAPPDATA%\Programs\Sidetab\sidetab-engine.exe`. Wi-Fi goes through those. USB uses `adb reverse` over loopback either way.

Verified 2026-12-06 on DESKTOP-RP3EE5L:
- [x] Install, uninstall and install again: after the uninstall, no shortcut, registry key or folder is left.
- [x] Launched from the Start menu shortcut: `sidetab.exe` and `sidetab-engine.exe --control-stdio --data-dir %APPDATA%\Sidetab` both run from the install folder, with no console window.
- [x] The engine reports `{"event":"driver","installed":true}` (the window shows no driver notice) and listens on TCP 7878. `_sidetab._tcp` answers an mDNS query with `DESKTOP-RP3EE5L`, port 7878, `os=windows`, `proto=2`.

---

## Real-PC Bringup Findings (2026-12-05)

Tested on **Windows 11 (NT 10.0.26200)**, **NVIDIA GeForce RTX 2070 SUPER** (driver `32.0.16.1088`), primary monitor `3840×2160 @ 150% DPI` (non-elevated session with UAC on Secure Desktop).

### Real Hardware Verification (without VDD)
- **DXGI Desktop Duplication + D3D11 VideoProcessor + NVIDIA H.264 Encoder MFT (`d3d=true`)** verified directly against `\\.\DISPLAY1` and synthetic 2400×1600 GPU textures (2×2 tiles of 1200×800 @ 60 fps, 12.5 Mbps/tile):
  - Chosen MFT: **`NVIDIA H.264 Encoder MFT`** (`d3d=true`), High profile, `yuv420p`, `ffmpeg`/`ffprobe` decoded 30/30 frames with zero errors.
  - `CODECAPI_AVEncVideoMaxQP` is unsupported on NVIDIA MFT (`0x80070057`) and gracefully ignored.
  - Per-tile encode latency (4 parallel tile threads, 60 frames): **avg 3.53–3.63 ms**, **p50 3.53 ms**, **p95 3.57–3.67 ms** (sequential 4-tile: p50 **1.52 ms**, avg **2.03 ms**).
  - Forced IDRs (`CODECAPI_AVEncVideoForceKeyFrame`) fired on the exact requested frames.
  - GPU color accuracy after explicit BT.709 color-space configuration: max RGB channel delta **<= 2/255** (down from 45/255 green clipping before the fix).
  - `capture_still(2400×1600)` readback from 3840×2160 GPU texture + resize: ~170 ms.
- **CCD DPI readback (`DisplayConfigGetDeviceInfo(-3)`)** verified read-only on Windows 11 Build 26200 (`min_rel=-2, cur_rel=0, max_rel=6 => 150%`, matching the real monitor).
- **Loopback `--fake-source` + `probe.py` (2400×1600 2×2 tiled)**: `NVIDIA H.264 Encoder MFT` (`d3d=false`), `encodeMs` **6.1–8.4 ms**, `KEYFRAME_REQUEST` satisfied in **11.0 ms**, fps **23–31** (capped by `FakeCapture`'s 30 fps generator + idle pauses), 929/950 still blocks settled.
- **Firewall**: On first bind, Windows Defender Firewall shows a Windows Security Alert matching the active network adapter's profile. On this PC `Ethernet` is categorized as `Public`, so Windows pre-checks `Public` instead of `Private`. Switch home LAN adapters to **Private** and allow `sidetab-engine.exe` on Private only.

### User Steps Still Needed (Physically at PC)
1. **Install Virtual Display Driver `26.12.3` (requires UAC click on Secure Desktop)**:
   - Download `VirtualDriverControl-2.0.1-x64.exe` from `https://github.com/VirtualDrivers/Virtual-Display-Driver/releases/tag/26.12.3` and run it → click **Yes** on UAC → click **Download & install** on the Dashboard (or run an elevated PowerShell to install `MttVDD.inf` from `VirtualDisplayDriver-x64.Driver.Only.zip`).
   - Add `2400×1600 @ 60` (and `120` if desired) in Virtual Driver Control (default `vdd_settings.xml` only ships 1080p/1440p/2160p) and restart the driver once.
2. **Verify real-VDD path (checklist sections 2, 6, 7, 14)** once VDD is installed:
   - Run `sidetab-engine.exe --control-stdio --data-dir "$env:TEMP\st-vdd"` and connect `tools\probe.py` at `2400×1600` (`2×2` tiles) to verify CCD attach/detach, Settings → Display at `2400×1600`, DPI presets `100/125/150/200%`, `left`/`right`/`auto` placement, and `taskkill /F /PID <engine-pid>` watchdog detach.
3. **Verify physical tablet tests (checklist sections 4, 5, 8–13)** over USB (`adb`) and Wi-Fi (including switching Ethernet/Wi-Fi profile to Private for firewall allow).

---

## Real-Capture Performance (2026-12-06)

Measured with `tools/bench/real_capture.py` on the same PC (RTX 2070 SUPER, VDD 26.12.3 at 2400x1600@60, primary 3840x2160@144): engine + `probe.py` over loopback (2400x1600, 2x2 tiles, stills), while `tools/bench/workload.ps1` animates the VDD monitor.

```powershell
python tools/bench/real_capture.py --mode scroll --seconds 15 --label after   # whole screen scrolls at 60 Hz
python tools/bench/real_capture.py --mode drag   --seconds 15 --label after   # 900x650 window dragged around
```

The engine logs one `[perf]` line per second while streaming (stderr): `stage=p50/p95/max(n)` in ms for `cap.acquire`, `cap.copy`, `cap.cursor`, `cap.sync`, `slot`, `pace.late`, per tile `tN.vp` / `tN.wait_in` / `tN.mft` / `tN.total`, `set.encode`, `set.e2e`, `send.write`, `still.read` (see `src/perf.rs`).

| | before (f1ae577) | after |
|---|---|---|
| scroll: fps | 11 | 60 |
| scroll: set.encode p50/p95 | 175 / 258 ms | 6.8 / 7.9 ms |
| scroll: per-tile VP p50 | 17 ms | 0.0 ms |
| scroll: per-tile MFT p50 | 50-67 ms | 3.6-4.4 ms |
| drag: fps out | 19 | 61 (source ~120/s, paced) |
| drag: set.encode p50/p95 | 105 / 160 ms | 5.7-7.4 / 10 ms |
| drag: tile sets full/partial | 277 / 0 | 366 / 454 |
| idle KEYFRAME_REQUEST | 313 ms | 12 ms |

Root causes found:
1. **Shared D3D11 device lock.** `AcquireNextFrame` holds the (multithread-protected) device lock while it waits, and the VideoProcessor and all four MFTs used that device. Capture now has its own device; frames go to the encode device through a ring of shared textures.
2. **NVENC preset.** `CODECAPI_AVEncCommonQualityVsSpeed = 0` (fastest) about halves per-tile encode time on full-screen motion.
3. **Dirty rects never read** (null-buffer size probe), so every set was full and stills never settled on a moving desktop.
4. **No pacing.** DWM delivers ~120 frames/s to a 60 Hz VDD next to a 144 Hz primary. Frames are now admitted by a token bucket at the CONFIG fps, on frame arrival.
5. **Stills read back on the capture thread** (~5 ms stalls). They now use a third device on the still thread.

Also: the engine detaches a VDD path left attached by a dead engine at startup (named mutex `Local\SidetabVddActive` guards a live one), and the pipe `PING` gets its `PONG` via `CallNamedPipeW` (the driver disconnects right after replying, which discarded the reply for a write-then-read client).

