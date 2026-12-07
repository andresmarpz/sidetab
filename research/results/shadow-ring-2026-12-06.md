# Shadow ring and crisp/blurry jitter (2026-12-06)

Evidence: `~/dev/sidetab-notes/bench/shadow-ring-2026-12-06/` (screencaps, user video), tablet
logcat (read-only), Mac flight logs `~/Library/Logs/Sidetab/flight/` (19:36–20:31, the last
regions session with telemetry). No input, installs, restarts or setting changes.

## Research-log entry (append to `regions:docs/research-log.md`, newest first)

### 2026-12-06: shadow ring = shadowless PNG stills; jitter = legacy settle + sticky latch
- Hypothesis: the ring of 64 px blocks around a window outline (tablet shows bare wallpaper
  where the Mac shows the 1 px rim and drop shadow, max diff 214) is a region bookkeeping bug.
- Method: block diff maps of Mac/tablet screencaps against every SCK capture path, taken
  read-only on display 863 (the Sidetab display); tablet logcat; flight-log replay.
- Numbers:
  - **The tablet is not on the regions path.** Logcat since 22:43 (before the 22:45 evidence)
    shows the legacy pipeline: `tiles 2x2` native decoders plus `StillOverlay` PNG stills
    (5–9 stills and ~470 DIRTY clears per 5 s). `StillOverlay` gets STILLs only when no
    `CanvasCompositor` exists, i.e. the CONFIG had no hybrid (so no regions).
  - PNG stills come from `Capture.captureStill` → `SCScreenshotManager.captureImage(contentFilter:)`.
    On macOS 26 that image has **no window shadows and no window rim**
    (`ignoreShadowsDisplay` is already false; setting it changes nothing). Versus
    `screencapture -D 3` and the SCStream: 146–148 of 950 blocks differ, max 215, exactly the
    ring. Versus the tablet: all 148 ring blocks identical; the only 3 other differing blocks
    are the Android edge pill. `captureSampleBuffer(contentFilter:)` with the same
    configuration matches the SCStream byte for byte in the ring and interior (0 diff), and
    `captureImage(in:)` (macOS 15.2+) matches `screencapture` (0 diff).
  - Ruled out: SCK stream lacks shadows (stream vs `screencapture`: 0 ring blocks); SCK
    recycling a retained buffer (432 frames, 3 surfaces, retained surface reused 0×, content
    unchanged); Metal diff tolerance (it compares the full 32-bit pixel).
  - Jitter, current session: the legacy design. A DIRTY clears a block to the H.264 tile (text
    ringing up to 124 in the early sample) and a PNG still re-settles it after 0.15–0.2 s quiet.
  - Jitter, regions session (flight logs, 9 files, ~1 h of real use): **every REGION was a
    settle** (`blocksS > 0`, 0 lossless non-settle REGIONs) and `s0` video ran at ~50 frames/s
    the whole time (e.g. 14,255 `s0` vs 6,136 `r` in 4.5 min). Cause: `exclusive` (ce14c5c) plus
    sticky ownership latches. A block that never stays quiet for `settleUs` after a big change
    stays video, and exclusive takes every other change with it. Planner sim
    (`tools/region_latch_sim.py --check`, 60 Hz, 10 s, app switch + 2-block spinner + typing every
    150 ms): video captures 600/600 → 1/600, typing lossless 0/67 → 66/67 with
    `stickyMin = 16`; window video (300 blocks) and full-screen video unchanged (600/600).
- Verdict: **KEPT** (pending device): still source → `captureSampleBuffer` (new
  `--check-still-image`, exact RGB through PNG with padded rows); planner `stickyMin = 16`
  (Python reference, Swift, vector case that fails on the old Swift: `planner[11] ... observe
  output`). **OPEN**: why this tablet runs without hybrid/regions. Either the sticky
  `hybridDisabled` pref (set once by any `CanvasCompositor.create` failure, never cleared;
  `MainActivity.kt:741`) or a decoder profile with no scaled rung ≥ 60 fps (`Protocol.kt:230`,
  `Session.swift:209`). Not readable without run-as (release build).
- Commit/branch: `shadow-ring-fix` (see `git log`).
- Why: the Mac's region path was never involved; the tablet pasted shadowless screenshots over
  correct video. Seen in regions mode only through the latch.
- Also found in the regions path (not fixed, no evidence they fired here): a region capture
  skipped for backpressure (`handleRegionFrame` top) or whose video submit fails
  (`gpu.invalidate`) is re-diffed only when SCK delivers another frame; `discardSetsFrom` drops
  queued REGION sets without a refresh; a second tablet REGION decode failure within the 0.4 s
  `keyframeRequestCooldown` gets no refresh.
