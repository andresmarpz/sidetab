# Spec 02: front-buffered present (negotiated, reversible)

Status: **ready for implementation behind the negotiated switch, default OFF** (2026-12-06).
Branch: `front-buffer` off `regions`. Basis: architecture review §2.3.

What run B and Neon's round 4 established on the TCL (Adreno 613):

- Front buffer works: `EGL_SINGLE_BUFFER` is granted (config 0x3085), one gralloc buffer, and
  the SurfaceView stays a DEVICE layer. Queue mode's swap → present is 15.7–17.9 ms.
- Neon reverted it because (1) a partial redraw (one tile) in single-buffer mode on the
  `RGBX_8888_UBWC` buffer **duplicated typing text into tile 2** in `screencap`; (2) a
  full-frame `glFinish` cost 12.4 ms; (3) tearing cannot be checked over adb; (4) SF stops
  logging per-frame fences (`dumpsys SurfaceFlinger --latency` shows `frame=1`).
- Upload/draw cost (present-lab `mode=upload`): fullscreen textured draw 4.5/5.0 ms p50/p95
  including a ~3.5 ms sync floor; synced `glTexSubImage2D` 2400×1600 8.7 ms.

How this design answers each: (1) all composition is offscreen and the front buffer only
gets whole damaged rects, *and* a `full` copy mode exists as a fallback; the duplication test
in §8.1 decides between them on the device; (2) never `glFinish`: completion is a fence on a
waiter thread (§5.3); (3) run C (filming) stays a later gate for the default; (4) the bench
uses PRESENTED's GPU-done time for front frames (§7).

## 1. Why

Today, the compositor's `eglSwapBuffers` queues a buffer that SurfaceFlinger latches at its
next deadline. At 120 Hz with SF duration 12.33 ms and `latch_unsignaled=1`, swap → present
fence measured **12–16 ms p50**: the largest single stage after decode.

The device exports:

- `EGL_KHR_mutable_render_buffer`
- `EGL_ANDROID_front_buffer_auto_refresh`
- `EGL_ANDROID_get_frame_timestamps`

With a shared (front) buffer that HWC scans out directly, a draw becomes visible when the GPU
finishes it and the scan line passes. Expected: ~12 ms off p50.

**Tearing rule (orchestrator):** tearing is acceptable only if it is invisible in practice.
This design never draws partial composition into the scan-out buffer:

- All composition happens off screen.
- The front buffer only receives a copy of whole damaged rects, one textured quad each,
  finishing in well under a scan-out period. The bound is measured in §8.
- A torn copy can only mix the previous and the next exact picture inside the damaged rect,
  for at most one refresh.

## 2. Negotiation

### HELLO (tablet → host), new optional key

```json
"present":["front"]
```

The tablet sends it iff all of these hold:

- the device probe (§4.1) passed;
- `Build.VERSION.SDK_INT >= 29` (needed for `EGL15` fences);
- the debug extra `--ez front false` is absent;
- the pref `frontDisabled` is false.

### CONFIG (host → tablet), new optional key

```json
"present":"front"
```

The host sends it iff all of these hold:

- HELLO lists `"front"`;
- `settings.frontBuffer == true`;
- the session runs regions (spec 01) or hybrid.

A missing key means `"queue"` (today's behaviour). A tablet that receives `"front"` without
offering it closes the connection, like any other CONFIG violation.

### Reversible

- Control `configure` gets `"frontBuffer": bool`, **default false**. It becomes true only after
  run B and §8 pass; that default change is its own commit.
- A change rebuilds the pipeline, so a new CONFIG is sent. On a CONFIG without `"front"`, the
  tablet switches the surface back to `EGL_BACK_BUFFER` at the next swap.
- Desktop app (`app/src/settings.rs`, `app/src/view.rs`): persisted `front_buffer: bool`
  (default false), Advanced toggle "Low-latency present". Add a migration test: a missing key
  means false.
- Engine option `--front-buffer` forces it on for bench runs.

### Telemetry

- PRESENTED `0x09` flags **bit 7 = front**: the frame was shown by a front-buffer copy.
  `presentHoldUs` keeps its meaning (up to the copy's GPU completion, §5.3).
- Session `hello` telemetry line: add `"present":"front"|"queue"`.

Document both in `docs/protocol.md`.

## 3. Files

| File | Change |
|---|---|
| `android/.../FrontBuffer.kt` (new) | Device probe (§4.1) and surface switch helpers. |
| `android/.../CanvasCompositor.kt` | Offscreen canvas FBO, the copy pass, the mode switch, GPU-fence timing (§5). |
| `android/.../Protocol.kt` | HELLO `present`; CONFIG `present` parse into `VideoConfig.frontBuffer: Boolean`. |
| `android/.../ConnectionManager.kt` | Pass the HELLO flag; validate CONFIG; hand `frontBuffer` to the compositor. |
| `android/.../MainActivity.kt` | Debug extra `--ez front false`. Overlay shows `front`/`queue` and the render buffer actually in use. |
| `engine/Sources/sidetab-engine/Session.swift`, `Control.swift`, `main.swift` | Setting, option, CONFIG key, telemetry. |
| `app/src/settings.rs`, `app/src/view.rs` | Setting and toggle. |
| `tools/flight/flight`, `tools/flight/SPEC.md` | PRESENTED bit 7; `front` column in `frames`; summary splits glass by front/queue. |
| `tools/bench/Sources/sidetab-bench/main.swift` | Glass for front frames (§7). |
| `tools/probe.py` | Offer `present` with `--front`; validate CONFIG. |

Windows engine: no change needed. It never sends `present`, so tablets keep queueing. A later
port is a one-line CONFIG key plus the setting.

## 4. Tablet: device probe

### 4.1 `FrontBuffer.probe(): Boolean`

Runs once per app process on a background thread at startup, and caches its result in prefs
keyed by `Build.FINGERPRINT`.

1. `eglGetDisplay`, `eglInitialize`.
2. Check that the extension string contains both `EGL_KHR_mutable_render_buffer` and
   `EGL_ANDROID_front_buffer_auto_refresh`.
3. `eglChooseConfig` with the production attributes (RGB888, alpha 0, ES2, `EGL_WINDOW_BIT or
   0x1000` (`EGL_MUTABLE_RENDER_BUFFER_BIT_KHR`)) must return ≥ 1 config.
4. Terminate nothing that the app shares. The probe uses its own `eglGetDisplay` reference,
   which is fine on Android (refcounted).

If HELLO is built before the probe finishes, `present` is omitted for that connection.

### 4.2 What the probe cannot know

Whether HWC keeps the layer DEVICE-composited in shared-buffer mode. If SF falls back to
CLIENT (GPU) composition, front writes still appear, but only after SF recomposites at its own
vsync. That is no worse than today plus auto-refresh power, but not the expected gain. Run B
measures it with `dumpsys SurfaceFlinger` (§8).

## 5. Tablet: CanvasCompositor

### 5.1 EGL setup

In `initEgl`:

- When the probe passed, choose the config with `EGL_SURFACE_TYPE = EGL_WINDOW_BIT or 0x1000`.
  Otherwise use the current attributes.
- Choosing the mutable config is harmless in queue mode, so one config serves both modes, and
  switching never recreates the context.

```kotlin
fun setFront(on: Boolean)   // render thread only; takes effect at the next eglSwapBuffers
```

`setFront` calls:

- `eglSurfaceAttrib(EGL_RENDER_BUFFER, if (on) EGL_SINGLE_BUFFER else EGL_BACK_BUFFER)`;
- `eglSurfaceAttrib(0x314C /* EGL_FRONT_BUFFER_AUTO_REFRESH_ANDROID */, if (on) EGL_TRUE else EGL_FALSE)`.

On failure it logs, stays in queue mode and records `frontFailed`.

After the first swap following `setFront(true)`, query `EGL_RENDER_BUFFER` with
`eglQuerySurface`:

- `EGL_SINGLE_BUFFER` → `frontActive = true`;
- anything else → log `front requested but render buffer = 0x…`, `frontActive = false`, and
  call `setFront(false)` (fallback).

`frontActive` drives PRESENTED bit 7 and the overlay.

**Surface lifecycle.** On `surfaceDestroyed`/`surfaceChanged` (the compositor already recreates
the EGL surface), re-apply `setFront(config.frontBuffer)` after recreation.

### 5.2 Offscreen composition

When `frontActive` (and, for simplicity, also when merely requested):

- Allocate `canvasFbo`: a `GL_TEXTURE_2D` RGBA8 (`GL_RGB` is acceptable) of the canvas size,
  attached to a framebuffer object. On allocation failure, fall back to queue mode.
- `drawBase()` and `drawStill()` render into `canvasFbo` instead of the default framebuffer.
  The shaders, mask and fades are unchanged.
- A **damage accumulator** `damage: BlockMask`-like bitset on the 64 px grid (38×25 on the TCL)
  collects:
  - every rect applied by a REGION or STILL (`applyStill`/region apply);
  - every block whose mask value changed (`clearBlock`, `settleBlock*`, `advanceFades`);
  - for a video frame applied in this draw, every block whose mask is < 255 after this draw
    (where video shows through). With an all-video screen this is the whole canvas.
- Then the **copy pass**:
  - bind the default framebuffer (the front buffer);
  - viewport is the full surface; enable `GL_SCISSOR_TEST`;
  - merge the damage into rects (row runs, same algorithm as `BlockMask.mergedRects` on the
    Mac);
  - for each rect, set `glScissor` (rect in surface coordinates, y flipped as GL needs) and
    draw one full-surface textured quad sampling `canvasFbo`, using the existing passthrough
    program, or a trivial `texture2D` one if none fits;
  - then `glFlush()` and `eglSwapBuffers()` (in single-buffer mode this is a flush, it does not
    queue).
- Clear `damage` after the copy.

**Copy modes.** `frontCopy = "damage"` (default) copies the merged damage rects as above.
`frontCopy = "full"` copies the whole canvas every draw (one quad, no scissor). `full`
exists because Neon's duplication appeared with partial writes into the UBWC scan-out
buffer; if §8.1 shows duplication in `damage` mode and not in `full` mode, `full` becomes
the front default. Selected by the debug extra `--es frontcopy full|damage` and a pref
`frontCopy`; reported in the overlay and in the HELLO-time log line. The host does not know
or care.

**Buffer format.** The app cannot see the gralloc format, so it logs the `SurfaceHolder`
format and the EGL config id when front becomes active. The §8.1 script records the SF layer's buffer
format (`dumpsys SurfaceFlinger | grep -A20 SurfaceView`) next to each result, so a later
attempt to avoid UBWC (e.g. `holder.setFormat(PixelFormat.RGBA_8888)` or a CPU-usage flag)
can be compared. Do not change the format in this stage unless §8.1 fails in both modes.

**Why not draw directly into the front buffer.** `drawBase` covers the whole screen with the
blurrier video picture before `drawStill` puts exact pixels back. Drawn into the scan-out
buffer, the scan line could catch that intermediate state: a visible flash of blur. The FBO
avoids it.

**Cost.** One extra full-canvas pass when video covers the screen: 2400×1600 RGBA, measured in
run B (`mode=upload`, full-screen draw). Expected ≤ 1 ms on Adreno. Region-only draws copy a
few blocks.

**Queue mode with the FBO.** When front is not requested, keep today's direct rendering. No FBO
is allocated, so there is no change in cost.

### 5.3 Present time, ACK and PRESENTED in front mode

Today `presentUs` is taken right after `eglSwapBuffers` returns. In front mode the picture is
visible once the GPU finishes the copy:

- After the copy, create `EGL15.eglCreateSync(display, EGL15.EGL_SYNC_FENCE, …)`.
- Hand it to a **fence waiter thread** (one per compositor, `THREAD_PRIORITY_DISPLAY`), which
  calls `EGL15.eglClientWaitSync(display, sync, EGL15.EGL_SYNC_FLUSH_COMMANDS_BIT, 50_000_000)`.
  It then takes `gpuDoneUs = System.nanoTime()/1000`, destroys the sync, and runs the frame's
  callbacks with `presentUs = gpuDoneUs`.
- ACKs move to the waiter, so host pacing sees the real completion. The ACK still goes out
  through the same sender; make the sender thread-safe if it isn't already (check
  `HybridStream.sendAck`).

**Timeouts.** If a wait times out (50 ms), use the time of the timeout, log it once, and count
it. More than 10 timeouts per 60 s → `setFront(false)` and log `front disabled: GPU fence
timeouts`.

`StageStats`: keep `SWAP` (the flush). Add `FRONT_GPU` = gpuDone − swapStart.

### 5.4 Scheduling

- Front mode removes SF's deadline from the path, so draw as soon as there is work. That is
  today's behaviour (`requestRedraw` on arrival), so no change.
- **Do not** call `eglPresentationTimeANDROID` in front mode. It applies to queued buffers only.
- Burst control: if a draw starts less than 2 ms after the previous copy, coalesce. The
  existing `waiting` logic already folds submissions; add a 2 ms minimum interval between
  copies with a one-shot `postDelayed` redraw. This prevents spending the GPU on frames that
  can't be seen at 120 Hz.

### 5.5 Optional stage 2b: scan-line avoidance (only if §8 tearing review fails)

The panel is natively portrait 1600×2400, scanned along its native rows. In the landscape
canvas, the scan line moves along **x** (the device rotation is ROT_90; confirm the direction
in run B by drawing a vertical bar sweep and filming with a phone at 240 fps when the user is
back, which is run C).

Given the last vsync time `tV` from Choreographer and `period`, the scan position at time t is
`frac = ((t - tV) mod period) / period`, mapped to `x = frac * canvasW` (or `(1 - frac)`,
depending on direction).

For a large copy (> 25% of the canvas) whose x-span would intersect the scan line during the
expected copy time, split it into two copies: first the part the beam has already passed, then
the rest. Only implement this if the tearing review says it's needed.

## 6. Host

- `Settings.frontBuffer: Bool = false`. Parse `configure.frontBuffer`. `--front-buffer`.
- `sendConfig()`: `config["present"] = "front"` when `hello.present.contains("front") &&
  settings.frontBuffer`.
- Hello parsing: `present: [String]` (missing → []).
- Telemetry `hello` line: `"present":…`.

No other host change: the host does not care how the tablet presents.

## 7. Bench and flight

- `sidetab-bench` computes glass from SF present fences sampled over adb
  (`dumpsys SurfaceFlinger --latency`). In shared-buffer mode with auto-refresh, SF latches the
  same buffer every vsync, so those rows do not map to frames.
- For frames whose PRESENTED has bit 7, glass = Mac display time → `gpuDoneUs` (through the
  existing clock mapping) **+ half a refresh period** (the average scan-out wait to the middle
  of the panel; label it `glass*` in output).
- `--no-sf` behaviour is unchanged.
- The bench prints a note that front-mode glass is estimated until run C films it.
- `flight summary`: split the stage table by present mode when both appear.

## 8. Acceptance

### 8.1 Duplication test (Neon's scenario, on the device, `tools/frontdup_test.py`)

A deterministic on-device self-test plus a host script. It needs the tablet, so it runs when
the orchestrator hands it back; the implementation lands now.

**Tablet:** `MainActivity` debug extra `--es selftest frontdup` (also accepts
`--es frontcopy …` and `--ez front true|false`). It does not connect to any host. It builds
a `CanvasCompositor` on its SurfaceView in the regions configuration (canvas = the display
size the app would use, 2×2 tile geometry for reference only) and feeds it synthetic
REGIONs through the normal `submitRegion` path with the `raw` codec:
1. step 0: a refresh REGION of a uniform background `#202428`;
2. steps 1–12 ("typing"): each a 64×64 block in the **top-left quadrant** (tile 0), moving
   right one block per step along row 2 then row 3, containing a glyph pattern: background
   with three solid bars in `#E8E8E8` at fixed offsets that depend on the step number
   (`bars(step)` defined identically in the app and the script);
3. step 13: one block in the bottom-right quadrant (tile 3), to prove non-tile-0 writes work.

After each step's GPU fence (front) or swap (queue) plus 100 ms, it logs
`FRONTDUP step=<n> ready front=<bool> copy=<mode> buffer=0x<renderBuffer>` with tag
`SidetabSelfTest`, then holds the picture for 1.5 s before the next step (the script takes
its screencap inside that window). At the end it logs `FRONTDUP done` and finishes the
activity.

**Picture definition (Kotlin `FrontDupFrames` and `tools/frontdup_test.py` mirror this):**

- The canvas is the display size in landscape. Blocks are 64×64 on that grid.
- Step 0: one refresh REGION covering the whole canvas, every pixel `#202428`.
- `bars(step)` inside a block, for steps 1..12: `k = (step - 1) mod 4`, `x0 = 4 + 3*k`; three
  bars at `(x0 + 18*i, 12, 6, 40)` for `i = 0, 1, 2`, colour `#E8E8E8`; every other pixel in
  the block keeps `#202428`.
- Step of a typed block: `k = step - 1`; block column `k mod 6`, block row `2 + k / 6` (rows 2
  and 3, columns 0..5, all inside tile 0 of the 2×2 reference grid).
- Step 13: the last full 64×64 block of the canvas, at
  `x = ((canvasW - 64) / 64) * 64`, `y = ((canvasH - 64) / 64) * 64` (tile 3), with
  `bars(13)`.

**Host script** `tools/frontdup_test.py --serial <s> [--modes queue,damage,full]`:

- for each mode: `adb shell am start -n com.andresmarpz.sidetab/.MainActivity --es selftest
  frontdup …`, follow `adb logcat -s SidetabSelfTest`, and on each `ready` line run
  `adb exec-out screencap -p` and keep the PNG in a temp dir;
- rotate/scale the screencap to canvas orientation if needed (it may be portrait 1600×2400);
- build the expected canvas from the same `bars(step)` definition and compare: every 64×64
  block outside the blocks written so far must equal the background (max channel diff ≤ 2
  over ≥ 99.9% of its pixels); written blocks must match their glyphs (MAE ≤ 1%);
- report per mode: PASS, or FAIL with the first step and the blocks where unexpected glyph
  pixels appeared ("duplication") or expected ones are missing;
- also save `dumpsys SurfaceFlinger` output once per mode (layer composition type and
  buffer format) beside the report;
- never installs, uninstalls or clears anything.

Acceptance for this stage: the script runs end to end in `queue` mode (sanity; must PASS)
and reports both front modes. Turning front on by default requires PASS in the chosen copy
mode plus §8.2–8.3.

### 8.2 Run B (done)

Run B uses the separate package `com.andresmarpz.sidetab.presentlab`; uninstall only that
package afterwards.

- `mode=single` logs `render buffer = SINGLE_BUFFER`.
- While it runs, `adb shell dumpsys SurfaceFlinger` lists the presentlab SurfaceView layer with
  composition type **DEVICE** (not CLIENT), in the HWC layer table.
- `signal->gpuDone` p50 in single ≤ 3 ms; in double, record it (expected 12–16).
- `mode=upload`: full-screen 2400×1600 textured draw p95 ≤ 1.5 ms. This bounds the copy pass
  and the tear window.

Results: render buffer SINGLE granted, layer DEVICE (Neon round 4). The 1.5 ms fullscreen
draw bound was not met as measured (4.5 ms p50 including the ~3.5 ms sync floor of the
measurement); the `FRONT_GPU` stage in production (§5.3) is the real bound.

### 8.3 Production (USB, 120 Hz, back to back front on/off via `frontBuffer`)

- `sidetab-bench -w typing -d 30 --crispness` (with spec 01 regions on): `glass*` p50 ≤ the
  queue-mode glass p50 − 8 ms, and crispness unchanged (MAE within ±0.01%).
- `-w drag -d 30`, `-w scroll -d 20`, `-w youtube -d 40`: fps ≥ queue − 1; `glass*` p95 ≤ queue
  p95.
- The tablet's `FRONT_GPU` stage p95 ≤ 2 ms in `youtube` (full-canvas copies).
- **Tearing review:**
  - Now, without the user: record the tablet screen with `adb shell screenrecord` during
    `youtube` and `drag`. This only proves composition correctness, since screenrecord forces
    CLIENT composition: no blur flashes, no stale blocks.
  - Later, with the user: film run C at 240 fps, front on, and step through `drag` and
    `youtube`. Any visible tear line → implement §5.5 or keep the default false.
- `--ez front false` and `frontBuffer:false` each restore queue mode, verified by the overlay
  showing `queue` and PRESENTED bit 7 being clear.

## 9. Tests

- **Host script self-check:** `python3 tools/frontdup_test.py --self-check` compares two
  synthetic images (one clean, one with a duplicated glyph) without a device and must report
  PASS/FAIL correctly.
- **JVM:**
  - `ProtocolFrontTest`: HELLO includes `present` only when the probe passed and SDK ≥ 29; a
    CONFIG with `present:"front"` that wasn't offered is rejected; a missing key means queue.
  - `CanvasCompositorTest`: a pure damage-accumulator helper (extract it as `FrontDamage`).
    Region rects, mask changes and video-with-unsettled-blocks produce the expected merged
    rects, and a draw with no change produces none.
- **Swift:** settings parse and `--front-buffer` (unit or `--check-*` style).
- **Rust app:** settings migration.
- **Probe:** `python3 tools/probe.py --front` validates the CONFIG key.
