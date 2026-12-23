# Spec 03: 120 Hz virtual display with adaptive capture rate

Status: **reworked after run D (2026-12-06), ready for implementation.** Branch:
`adaptive-capture` off `regions`. Stays behind the `highRefresh` setting (default false)
until benched.

Run D (`research/results/stage1a-device.md`): macOS accepts a 1200×800 @ 120 Hz virtual
display. Display and capture at 120 save 7–9 ms of typing input glass (regions on: 51.0/59.6
→ 42.3/53.1 ms). Motion at 120 fps overloads the tablet: regions drag p50 40.6 → 48.2 ms
with 1147 tabletBehind skips; hybrid drag 56.7 → 73.9 ms. So: 120 while updates are small,
60 while things move.

## 1. Why

The Mac composites the virtual display at its refresh rate. A UI change waits on average half
a frame for the composite, then up to one frame for SCK delivery. At 60 Hz this is ~8 ms p50,
at 120 Hz ~4 ms, plus the region path is fast enough for small updates at 120/s. Large or
continuous updates (drag, video, scroll) cost the tablet a decode + upload each; at 120/s the
tablet falls behind and latency grows.

## 2. Rates

| Name | Meaning | Value |
|---|---|---|
| `displayHz` | `CGVirtualDisplayMode.refreshRate` and the SCK capture rate | 120 when §3 holds, else `streamFps` |
| process rate | captures the region path actually processes | `displayHz` in **fast** mode, 60 in **slow** mode (§4) |
| `streamFps` | H.264 rate (encoder, CONFIG `fps`) | unchanged |

The display and SCK stay at 120 the whole session. Switching the virtual display's mode or
reconfiguring SCK (`updateConfiguration`) is asynchronous and can drop frames, so the rate
change is done in software: in slow mode the session skips captures to at most 60/s. A
skipped capture commits nothing, so the next processed one still diffs against the reference
and carries the change (spec 01 §4.3 correctness rule).

## 3. Enable condition

`displayHz = 120` iff all hold:

- `settings.highRefresh == true` (new, **default false**);
- regions are active (spec 01). Without regions, 120 Hz capture only feeds frames the 60 fps
  decoders cannot take (run D), so it is never used there;
- `hello.maxFps >= 120`;
- `settings.fps >= 60`;
- `highRefreshRefused` is false for this session (§5.3).

Otherwise `displayHz = streamFps` (today's behaviour). The `SIDETAB_DISPLAY_HZ` and
`SIDETAB_CAPTURE_FPS` env knobs keep overriding both for experiments; when either is set the
governor (§4) is off (always process), so run D stays reproducible.

Pure function for tests:
`func displayHz(highRefresh: Bool, regionsActive: Bool, helloMaxFps: Int, settingsFps: Int,
refused: Bool, streamFps: Int) -> Int`.

## 4. Rate governor (pure; Python reference + vectors)

The definitions live in `core/rate_governor.blood`; the snippets below are the original design sketches.

```swift
struct RateGovernorConfig {
    var slowHz = 60
    var exitUs: Int64 = 250_000     // quiet time before going back to fast
    var marginUs: Int64 = 2_000     // slow-mode spacing = 1e6/slowHz − marginUs
    var captureIntervalUs: Int64 = 8_333  // 1e6/displayHz, the deferral guard
    var motionBlocks: Int           // 7% of the canvas's blocks (66 of 950 on the TCL)
}
enum RateMode { case fast, slow }
enum Admit: Equatable { case process; case deferUntil(Int64) }
final class RateGovernor {
    init(config: RateGovernorConfig)
    private(set) var mode: RateMode          // starts fast
    /// Called for every capture with its display time and arrival time.
    func admit(frameUs: Int64, nowUs: Int64) -> Admit
    /// Called after a capture was processed (including ones with no change).
    /// Returns the new mode when it changed.
    func didProcess(frameUs: Int64, motion: Bool) -> RateMode?
    func reset()                             // fast, no history
}
```

Semantics:

- `admit`: fast → `.process`. Slow → `.process` if `frameUs − lastProcessedUs >=
  1e6/slowHz − marginUs`, else `.deferUntil(max(lastProcessedUs + 1e6/slowHz − marginUs,
  nowUs + captureIntervalUs + marginUs))`.
- Deferral is a trailing-frame guard, not a delay. The deadline falls after the next capture is
  expected to arrive, so on a steady stream the stored capture is replaced and dropped, and the
  next one is admitted itself. Only the last capture before the screen goes quiet is processed
  late. Pacing the stream comes from `admit` returning `.process` every spacing interval, not
  from holding frames.
- `didProcess`: `lastProcessedUs = frameUs`. If `motion`: `lastMotionUs = frameUs`; fast →
  slow (return `.slow`). Else if slow and `frameUs − lastMotionUs >= exitUs` → fast (return
  `.fast`).
- Entering slow is immediate (protects the tablet on the first motion frame); leaving needs
  250 ms of quiet, which bounds flapping to ≤ 4 round trips per second.

**Motion** for a processed capture (computed in `handleRegionFrame`):

- `hotNew` or `sticky` non-empty, or
- `decision.video` non-empty, or
- `changed.count >= motionBlocks`, or
- the REGION carries copies (spec 04, if merged; leave a hook if not).

Typing (2–26 cold blocks), caret blink and small UI changes are not motion.

`tools/region_planner.py` gets a `RateGovernor` class with these exact semantics, and
`tools/gen_region_vectors.py` emits `rate[]` cases (script of `admit`/`didProcess`/`fire` calls
with expected results) and `displayHz[]` cases (every row of §3). Cover: typing stays fast; a
drag enters slow on its first frame and admits ≥ 14 ms apart; exit after exactly 250 ms of quiet
(249,999 stays slow); defer deadline; a motion frame during the exit wait restarts it; a steady
120 Hz stream processes every other capture with no delay, and the trailing capture is processed
once.

## 5. Host changes

### 5.1 Session

- `displayHz` computed per §3 in `startPipeline` (replace today's debug-only assignment);
  pass it to `VirtualDisplay(fps:)` and `startCapture` (capture fps = `displayHz`, or the env
  override).
- `rateGovernor: RateGovernor?`, non-nil iff `displayHz > 60` and no env override. Reset on
  pipeline start, refresh and reconfigure.
- `handleRegionFrame`: after updating `lastBuffer`/`lastPTS`/… and **before** the skip
  checks, `admit(frameUs:nowUs:)` with the frame's display time and `hostUptimeMicros()`:
  - `.process`: clear `deferredRegionFrame` (an older frame would only repeat work), continue.
  - `.deferUntil(t)`: store the frame as `deferredRegionFrame`, arm a one-shot
    `DispatchSourceTimer` on the session queue for `t` (re-arm if already armed), count
    `decimated += 1`, return. When it fires: if `deferredRegionFrame` is still the newest
    frame and nothing was processed since, process it (bypassing `admit`). A newer frame
    replaces the stored one and is admitted itself. This guarantees the last change before
    the screen goes quiet is always processed, without delaying the frames on a steady stream.
  - Call `didProcess(frameUs, motion)` on every path after admission except the skip path
    (`tabletBehind`/`pendingSets`/backlog skips are not processed; the next capture is
    admitted again). The "no change" early return counts as processed with `motion = false`.
- **Video pacer:** when regions run and `displayHz > streamFps`, `handleScaledFrame` refuses
  (returns false) when `now − lastScaledSubmitUs < 0.75 × 1e6/streamFps` (12.5 ms at 60; it
  must stay below the governor's 14.67 ms slow spacing, or it refuses admitted frames); spec 01 then calls
  `regionGPU.invalidate(blocks: V)` so V is re-sent with the next processed capture. Pure
  helper `shouldSubmitVideo(nowUs:lastUs:streamFps:)`.
- After `waitForActive`, verify the mode: if `currentMode()?.refreshRate` is not within 1 Hz
  of `displayHz`, log `virtual display refused \(displayHz) Hz (got X)`, set
  `highRefreshRefused = true` and rebuild once with `displayHz = streamFps`.
- Log line: `display \(displayHz) Hz, capture \(captureFps) fps, video \(streamFps) fps,
  adaptive \(rateGovernor != nil)`.

### 5.2 Telemetry

- `hello` line: `"displayHz"` (exists), `"adaptive":true|false`.
- New line on each mode change: `{"t":"rate","tsUs":…,"mode":"slow"|"fast",
  "why":"hot"|"video"|"area"|"copy"|"quiet"}` (first reason that applied).
- `region` line: `"rate":120|60` (the mode when it was produced).
- Decimated captures emit no `skip` line (they are not lost frames); a `decimated` counter
  goes in the existing periodic stats line if there is one, otherwise in each `rate` line.
- `tools/flight/flight summary`: rate switches/min, time share in fast/slow, and the capture
  interval split by mode. Update `tools/flight/SPEC.md`.

### 5.3 Settings and control

- `core/control.blood`, `core/settings.blood`: `configure.highRefresh: Bool` (default false)
  and `--high-refresh` / `--no-high-refresh`. A change rebuilds the pipeline.
- `app/settings.blood`, panel Advanced page: persisted `high_refresh: bool`, default false,
  sent in every `configure`; migration test (missing key → false), toggle
  "120 Hz for small updates (experimental)".
- `docs/protocol.md`: the `configure` field and the telemetry lines.

No wire protocol change: CONFIG `fps` stays the video rate; the tablet already runs the panel
at 120 Hz.

## 6. Edge cases

1. **macOS refuses 120 Hz**: fallback per §5.1, once per session.
2. **SCK delivers ~60 at a 120 Hz display**: visible as capture interval p50 ≈ 16.7 ms in
   fast mode; log `capture at X fps on a 120 Hz display` after 2 s of typing-rate frames.
3. **Video playing beside typing**: sticky/video blocks make every frame motion, so the
   session stays at 60. Accepted for this stage (typing next to a video is no worse than
   today).
4. **Wi-Fi**: fast mode only ever sends small updates, so bytes/s stay low. No transport
   gate unless the Wi-Fi bench says otherwise.
5. **Settle and refresh** run from timers, not captures; the governor does not gate them.
6. **Power**: WindowServer composites at 120 Hz only while content changes. Record Mac CPU
   (WindowServer + sidetab-engine) for drag and typing, 60 vs adaptive.

## 7. Acceptance (bench after the tablet is handed back; USB; panel 120 Hz; regions on; `highRefresh` true vs false, back to back)

- `-w typing -d 30 --crispness`: **input glass p50 ≤ off − 6 ms** (target −7), p95 ≤ off;
  ≥ 95% `rep r`; zero `rate` switches to slow; capture interval p50 ≤ 9 ms.
- `-w drag -d 30`, `-w video -d 30`, `-w fullvideo -d 30`, `-w youtube -d 40`,
  `-w scroll -d 20`: glass p50 and p95 ≤ off + 1 ms; fps ≥ off − 1; tabletBehind skips ≤
  1.2 × off; ≤ 2 rate switches per run segment of continuous motion.
- Fallback exercised once with `SIDETAB_FORCE_DISPLAY_HZ=144` (debug env, forces §3's value):
  the session logs the refusal or rounding and keeps streaming at the granted rate.
- Wi-Fi `typing` and `drag`: same rules as USB, informative only.

## 8. Tests

- Vectors: `rate[]` and `displayHz[]` in `regions-v1.json`, generated from the Python
  reference, run by `core/rate_governor_tests.blood`.
- `core/rate_governor.blood`: `should_submit_video` cases, and the rate governor vectors.
- `app/settings_tests.blood`: settings migration test for `high_refresh`.
- `blood test --release`.
