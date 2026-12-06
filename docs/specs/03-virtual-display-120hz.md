# Spec 03: 120 Hz virtual display and capture

Status: **run D done (2026-12-06, `research/results/stage1a-device.md`).** macOS
accepts 1200x800 @ 120 Hz. Display and capture at 120 save 7–9 ms of typing input glass
(regions on: 51.0/59.6 → 42.3/53.1 ms), but motion at 120 fps overloads the tablet: hybrid
drag goes 56.7 → 73.9 ms, regions drag 40.6 → 48.2 ms p50. Capture must drop to 60 fps
during motion. Debug knobs: `SIDETAB_DISPLAY_HZ`, `SIDETAB_CAPTURE_FPS`. Was: gated on
tablet run D. Implement it behind the setting; flip the default after the
acceptance in §7. Depends on spec 01 for the main gain: with regions, capture and region
updates run at 120 Hz while H.264 video stays at its rung rate. Basis: architecture review
budget, first row.

## 1. Why

The Mac composites the virtual display at its refresh rate. A UI change waits on average half a
frame for the composite, then up to one frame for SCK delivery (`capLag`). At 60 Hz this stage
is ~8.3 ms p50; at 120 Hz it is ~4.2 ms.

Today, the display's refresh equals `streamFps` (`VirtualDisplay(fps: streamFps)`), and
`streamFps` is capped by what the tablet can *decode* (hybrid rung `maxFps` 60). The
compositor rate is therefore tied to the decoder, which spec 01 makes unnecessary for UI.

## 2. Model: three rates

| Name | Meaning | Value |
|---|---|---|
| `displayHz` | `CGVirtualDisplayMode.refreshRate` and the SCK capture rate | 120 when §3 allows it, else `streamFps` |
| `streamFps` | H.264 frame rate (encoder `ExpectedFrameRate`, CONFIG `fps`) | unchanged: `min(settings.fps, rung/mode maxFps)` |
| region rate | REGION updates | up to `displayHz`, gated by ACK pacing (spec 01) |

## 3. Enable condition

The host uses `displayHz = 120` iff all of these hold:

- `settings.highRefresh == true` (new setting, **default false** until run D passes, then
  true);
- `hello.maxFps >= 120`;
- `settings.fps >= 60`. A user who picked 30 fps wants low power, so keep the display at
  `streamFps`.
- **either** regions are active (spec 01), **or** the classic/hybrid path's own `streamFps` is
  already 120. On the hybrid path without regions, 120 Hz capture only produces frames the
  60 fps decoders can't take, so it is not used there.

Otherwise `displayHz = streamFps`, which is exactly today's behaviour.

## 4. Host changes

| File | Change |
|---|---|
| `Session.swift` | New `private(set) var displayHz: Int`, computed in `startPipeline` after the plan/mode selection. Pass `displayHz` (not `streamFps`) to `VirtualDisplay(fps:)` and `Capture(fps:)`. Encoders keep `streamFps`. |
| `Session.swift` | **Video pacer** for the region path. `handleScaledFrame` (called from `handleRegionFrame` with V) refuses to submit when `now - lastScaledSubmitUs < 0.9 / streamFps`, returning false. Spec 01 then calls `regionGPU.invalidate(blocks: V)`, so V is retried on the next capture. No reference drift, at most one capture period of extra delay for video regions. |
| `Session.swift` | Telemetry `hello` line adds `"displayHz":…`. Log line: `streaming … video \(streamFps) fps, display \(displayHz) Hz`. |
| `VirtualDisplay.swift` | Nothing in creation (`refreshRate: Double(fps)` already). Add `refreshRate` to `DisplayModeInfo` from `CGDisplayModeGetRefreshRate(mode)`. |
| `Session.swift` (`startPipeline`, after `waitForActive`) | Verify: if `display.currentMode()?.refreshRate` is not within 1 Hz of `displayHz`, log `virtual display refused 120 Hz (got X)`. Rebuild once with `displayHz = streamFps` (`highRefreshRefused = true` for the session), so there is no retry loop. |
| `Capture.swift` | Nothing: `minimumFrameInterval = 10/(fps*11)` gives 1/132 s at 120. Keep it. |
| `Control.swift`, `main.swift` | `configure.highRefresh: Bool`; `--high-refresh` / `--no-high-refresh`. |
| `app/src/settings.rs`, `app/src/view.rs` | Persisted `high_refresh: bool` (default per §3), Advanced toggle "120 Hz display (when supported)". Add a migration test. |
| `docs/protocol.md` | Document the `configure` field and the `displayHz` telemetry. The wire protocol is unchanged: CONFIG `fps` stays the video rate, and the tablet's panel-mode choice is already 120 Hz for a 60 fps stream (`MainActivity.pickDisplayMode`). |

**Cursor.** No change. The cursor tracker (`Cursor.swift`) already polls on its own timer, at
an interval well under one 120 Hz frame, independent of `streamFps`.

**MotionPolicy / classic paths.** They are unaffected, because §3 never raises `displayHz`
above `streamFps` for them unless `streamFps` itself is 120.

## 5. Edge cases

1. **macOS rejects 120 Hz for a virtual display.** `apply(settings)` fails, or the mode reports
   60. Fall back per §4, once per session. Run D determines which happens on the M5/macOS
   version in use.
2. **The display reports 120 but SCK delivers ~60.** Visible in flight (capture interval
   p50). Accept the session but log `capture at X fps on a 120 Hz display`. The §7 acceptance
   fails, so the default stays false.
3. **ProMotion / VRR interplay.** The virtual display's mode is fixed rate. Nothing to do; note
   it in the log.
4. **Wi-Fi.** Region bytes per second roughly double for continuous changes (drag), so the
   spec 01 budget per update stays the same but per-second load rises. ACK pacing
   (`maxUnackedSingle`) bounds it. If Wi-Fi drag acceptance fails, gate §3 on
   `transport == usb` and document it.
5. **Power.** WindowServer composites the virtual display at 120 Hz only while content
   changes; idle cost is unchanged. Record Mac CPU (`top -l` samples of WindowServer and
   sidetab-engine) in the bench notes for drag at 60 vs 120.
6. **Mode changes and reconfigures.** `pollDisplayMode` and the pipeline rebuild recompute
   `displayHz`.

## 6. Run D (approved; runs when the orchestrator releases the tablet and the Mac display)

1. `sidetab-engine` with `--high-refresh` (or a debug build that hardcodes 120 for the virtual
   display) on the current branch. With the hybrid path (no regions yet), stream at 60 so the
   tablet side is unchanged.
2. Check:
   - `system_profiler SPDisplaysDataType | grep -A3 Sidetab` lists 120 Hz;
   - the engine log line from §4 (`currentMode().refreshRate`);
   - flight `cap` line: capture interval p50 ≈ 8.3 ms with the bench `drag` workload running;
   - `capLag` p50 (flight summary).
3. `sidetab-bench -w drag -d 30` and `-w typing -d 30`, 60 vs 120 back to back. Record glass
   p50/p95. Expected: −3 to −4 ms p50 on frames that are sent, even though video fps stays 60
   (the newest composite is fresher).
4. Results go to `research/results/run-d-120hz.md`, and the go/no-go goes to this spec's
   status line.

## 7. Acceptance (production, with spec 01 regions on; USB; tablet panel 120 Hz)

- `highRefresh` true vs false, back to back:
  - `-w typing -d 30`: glass p50 ≤ the 60 Hz p50 − 3 ms; ≥ 95% of frames `rep r`.
  - `-w drag -d 30`: region updates ≥ 100/s while dragging a text window (flight summary,
    `rep r` rate); glass p95 ≤ the 60 Hz p95.
  - `-w youtube -d 40`: video fps ≥ 60 Hz-run − 1. The pacer holds video at `streamFps`, and
    no frame is double-sent.
  - Capture interval p50 8.0–8.7 ms during drag.
- The fallback path is exercised once (forced with a debug env var
  `SIDETAB_FORCE_DISPLAY_HZ=144`, which macOS should refuse or round): the session falls back
  to 60 Hz and keeps streaming.

## 8. Tests

- **Swift:** a pure `func displayHz(settingsHighRefresh:, helloMaxFps:, settingsFps:,
  regionsActive:, streamFps:) -> Int` with a table test covering every row of §3. Run it
  through `--check-region-vectors`: add a `displayHz[]` section to
  `docs/test-vectors/regions-v1.json`.
- **Swift:** a video pacer unit test (pure helper `shouldSubmitVideo(nowUs:, lastUs:,
  streamFps:)`).
- **Rust app:** settings migration test.
