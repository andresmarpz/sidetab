# Display performance: regression analysis

These notes explain the December 7 experiments on USB and 5 GHz Wi-Fi with a 120 Hz panel.
See the [research log](../research-log.md) for the measurements behind each decision.

| Experiment | Decision |
| --- | --- |
| R1: copy unchanged regions during scrolling | Off by default. Scrolling rarely reused blocks. |
| R2: adaptive 120 Hz capture | Off by default. Drag latency rose. |
| R3: front-buffer presentation | Off by default. GPU composition delayed acknowledgements. |
| R4: Wi-Fi budget | Keep the link meter and pacing corrections. |
| R5: pace updates while video plays | Reverted. The frame rate missed the target. |

## R5. Full-screen video caps at ~52 uFPS (settle REGIONs take pacing slots)

### Root cause (confirmed)

- `startRegionSettleTimer` (`Session.swift:2722-2735`) fires `regionSettleTick` every 25 ms on the session queue,
  with no condition on whether video is playing.
- `regionSettleTick` (`Session.swift:2748-2847`) sends a REGION whenever `planner.settleDue(now)` is
  non-empty and the pipe is not full (`tabletBehind(.region) || pendingSets.count >= 3`, line 2783).
- `RegionPlanner.settleDue` (`RegionPlanner.swift:145-151`) returns every video-owned block unchanged for
  `settleUs`. That is 100 ms on USB and 200 ms on Wi-Fi (`Session.swift:1248`). In `fullvideo`
  (`FullAreaAnimView`, `tools/bench/Sources/sidetab-bench/Workloads.swift:322`), the dark stripes'
  hue drifts by less than 1 RGB step per frame. Many 64 px blocks are therefore bit-identical for 100 ms or more, go
  due, get settled (p50 26 blocks, **81 B**), and change again a moment later. youtube does the same
  with dark and letterboxed areas (p50 2 blocks). The trace recorded 534 settles in 19.4 s (27/s) and 386 in 29.4 s.
- Each settle REGION is appended to `unackedSets` in `flushRegion` (`Session.swift:2890-2899`, kind
  `.region`) and occupies one of `maxUnackedSingle = 3` slots (`Session.swift:462`, `tabletBehind`
  at 3465-3472). On the tablet, `submitRegion` (`CanvasCompositor.kt:372`) leads to a separate
  `drawAndSwap`, so a settle costs a real present and its ack arrives a full present later. The next 60 Hz
  capture finds 3 unacked sets and is skipped (`Session.swift:2332`): 234 / 207 `tabletBehind`
  skips, which caps output at 52.1 / 51.3 uFPS against 59 with regions off. That is about 0.44 lost captures per settle.
- This is not checkerboard. `exclusive` already keeps each capture on one path (0 dual-emit captures), and
  settled blocks are static by definition.
- A secondary cost belongs to R1: `RegionCopyDetect.detect` runs on these video frames and adds 4–6 ms to
  `cap→enc`. That costs latency, not uFPS.

### Rejected proposal: pace settles while video is playing

Settle exists to make video-owned pixels crisp once they **stop**. While video is still flowing, a
settle every 25 ms buys almost nothing (the blocks churn back to video) and costs a capture each time.
Batch them instead:

- `Session.swift`: add `private var lastRegionVideoUs: Int64 = 0` and `private var lastSettleSentUs: Int64 = 0`.
  Reset both in the same place `regionPlanner` is (re)built (`~1240`) and in `stopRegionSettleTimer`'s
  callers' teardown.
- In `processRegionFrame`, right after `videoSubmitted = handleScaledFrame(...)` (`Session.swift:2614`):
  `if videoSubmitted { lastRegionVideoUs = Int64(encStartUs) }`.
- New pure helper in `LinkBudget.swift`, under `enum LinkBudget`:

```swift
    static let videoActiveUs: Int64 = 100_000
    static let midVideoSettleIntervalUs: Int64 = 250_000

    /// Whether a settle may go now (`docs/specs/06-night-fixes.md` R5). While region video went out in
    /// the last `videoActiveUs`, settles are batched to one per `intervalUs`: each one costs the tablet a
    /// present and one of the three pacing slots, so a settle every 25 ms skips a capture each time.
    static func settleAllowed(nowUs: Int64, lastVideoUs: Int64, lastSettleUs: Int64,
                              activeUs: Int64 = videoActiveUs, intervalUs: Int64 = midVideoSettleIntervalUs) -> Bool {
        guard lastVideoUs > 0, nowUs - lastVideoUs < activeUs else { return true }
        return nowUs - lastSettleUs >= intervalUs
    }
```

- In `regionSettleTick`, after the `needsRegionRefresh` block and the existing `tabletBehind` and `pendingSets` gate
  (line 2783), add
  `guard LinkBudget.settleAllowed(nowUs: nowUs, lastVideoUs: lastRegionVideoUs, lastSettleUs: lastSettleSentUs) else { return }`.
  After `appendRegionSet(... why: "settle")`, set `lastSettleSentUs = nowUs`.
- Debug knob, matching `SIDETAB_REGION_COPY`: `SIDETAB_SETTLE_MIDVIDEO_MS` (read once at init; 0
  means the old behaviour, so the helper returns true). This allows comparing 250 and 500 ms without a rebuild.
- The refresh path (`needsRegionRefresh`) and USB/Wi-Fi chunk sizing are unchanged. The batch is
  bigger, but still ≤ 1 MB on USB, and the bucket and halve-once on Wi-Fi. The blocks are mostly 81 B.

### Edge cases

- Video stops: `lastRegionVideoUs` ages past 100 ms, and settle resumes every tick. Every block
  goes crisp within `settleUs + videoActiveUs + 25 ms` ≈ 225 ms on USB and 325 ms plus Wi-Fi chunking (425 ms measured) on Wi-Fi.
- Typing beside playing video (`video` workload: chat plus panel). Typed blocks that `exclusive` pulled into
  video now go crisp within ≤ 600 ms instead of ≤ 100 ms. This is the trade. At 250 ms it is ≤ 350 ms with
  about 1 uFPS less. Keep 500 ms unless chat text looks blurry in `video` mid-screencaps.
- A video-owned spinner (`stickyMin` path): it is lossless already, so not affected.
- Progressive refresh on Wi-Fi sends video through `progressiveRefresh`, which does not set `lastRegionVideoUs`. Its settle runs at full rate, which is intended (§5.3 convergence).
- Pipeline restart / `pipelineGeneration` change: both stamps reset to 0, so nothing is gated.

Considered and rejected:

- (a) Excluding settles from `tabletBehind`. Each settle is a real present on the tablet (`drawAndSwap`), so
  the SurfaceView queue would fill and glass would rise.
- (b) Per-block settle backoff in `RegionPlanner`. This cuts blocks per settle but not settle **messages**:
  with ~950 blocks out of phase, some block is due on most ticks. Worth a follow-up to save bytes, but not the uFPS fix.

### Tests

Swift-only check in `RegionVectorCheck.swift` (`checkSettlePacing`, called in `run`):

```swift
        let cases: [(Int64, Int64, Int64, Bool)] = [   // now, lastVideo, lastSettle, expect
            (1_000_000, 0, 0, true),                    // never any video
            (1_000_000, 850_000, 0, true),              // video stopped 150 ms ago
            (1_000_000, 950_000, 800_000, false),       // video active, settled 200 ms ago
            (1_000_000, 950_000, 750_000, true),        // video active, 250 ms since the last settle
            (1_000_000, 901_000, 999_000, false),       // just inside the 100 ms window
        ]
```

Commands, from the repo root:

```
cd engine && swift build -c release && cd ..
engine/.build/release/sidetab-engine --check-region-vectors docs/test-vectors/regions-v1.json
python3 tools/gen_region_vectors.py --check
```

### Bench and acceptance (USB 120 Hz panel, back to back against `night-0607`)

- `fullvideo -d 20`: **≥ 58 uFPS** (now 52.1), `tabletBehind` skips ≤ 60 (now 234), settle REGIONs ≤ 50
  (now 534). Checkerboard 0/25 bar mismatches, 0 dual-emit captures.
- `youtube -d 30`: ≥ 57 uFPS (now 51.3), maxBL ≤ 64 KB.
- `video -d 20`: ≥ 57.7 uFPS (unchanged or better). The mid screencap chat column has 0 blocks off by > 16.
- Video stop: after `fullvideo` ends, every block is lossless (idle screencap `badBlocks>16` pill-only)
  within **1 s**. Flight shows the last settle ≤ 300 ms after the last video set.
- Wi-Fi `youtube` and `fullvideo`: uFPS ≥ the Stage 7 numbers (46.5 / 50.7), 0 backlog skips.
- `typing` and `typing-spinner`: unchanged (no video, so no gating).

## R1. COPY (spec 04) slows scroll, hscroll and drag, and never fires

### (a) Root causes, ranked by ms contribution

#### A1. Detection runs on captures whose changed blocks are video-owned (the whole latency cost on scroll/hscroll/video). CONFIRMED.
- `Session.swift:2401` calls `RegionCopyDetect.detect` whenever `changed >= 16` blocks. Nothing
  checks ownership first. The ownership filter runs only *inside* each verification
  (`RegionCopyDetect.swift:63`, `regionOwned` at `:223-253`), after the GPU work is done.
- Once a scroll has gone video (`99.7% s0`), every changed block is sticky video-owned
  (`RegionPlanner.observe`, `RegionPlanner.swift:74-80`; `stickyMin: 16`, `Session.swift:1257`),
  and blocks only become region-owned again after a settle (100 ms quiet). So for the rest
  of the gesture every frame pays:
  - `probeHashes`: one synchronous command buffer (`RegionGPU.swift` `probeHashes`, `waitUntilCompleted`);
  - `referenceMatches` over the bbox of the changed blocks (a full-canvas dispatch on a scroll);
  - up to 3 `shiftMismatch` full-bbox dispatches, each with its own `waitUntilCompleted` (`maxVerifies = 3`, `RegionCopyDetect.swift:9`).
  Then `regionOwned` drops every segment and the frame goes video anyway.
- This matches the numbers:
  - scroll `cap->enc` 3.4 → 8.9 ms p50 (+5.5);
  - hscroll 2.0 → 6.5 ms (+4.5);
  - fullvideo/youtube `cap->encStart` 8.8–8.9 ms.
  The glass deltas (+3.9/+11.8, +3.4/+11.4) follow from this cost plus the extra skips (17 → 54).
- The diff itself is NOT the cost: `changedBlocks` is literally `changedSegments(surface).blocks(...)`
  (`RegionGPU.swift:233-235`), the same kernel and the same sync wait.

#### A2. `lastWasStrong` skips probing after the previous shift fails (kills COPY after one speed change). CONFIRMED.
- Where: `RegionCopyDetect.swift:84-109`.
  - If `previous.ratio >= 0.8` and `verify(previous.shift)` fails, no probes run, and the frame
    has no copy.
  - With no copy, a full-page change goes video (over budget or over `hotBlocksMax`).
  - From then on A1 applies: every block is sticky video and the ownership filter blocks every
    later copy until a 100 ms settle.
- Spec 04 §5.4 step 2.1 only meant "skip the probes when the reused shift is accepted". That
  case already returns early at `:85-91`, so the gate adds nothing except this bug.
- the `clean-3`: copy on frame 1 (shift (0,32)), then 0 copies for 154 frames. Any dropped or
  coalesced capture (and 54 skips happened) doubles the per-capture shift, which fails this gate.

#### A3. Matched set has holes at unchanged rows → `copyRects` > 64 → nil (why drag/winmove never copy). CONFIRMED.
- `RegionCopyDetect.swift:62`: `matched = segments.subtracting(mismatched)` uses only *changed*
  segments.
  - On flat-background text, the blank rows between lines (and blank columns) are unchanged
    after a shift, so they are not in `segments`.
  - Every text line becomes its own run in every block column.
  - `copyRects` (`RegionCopy.swift:197-215`) bridges no gaps (`gapRows: 0`) and returns nil
    above `RegionWire.maxCopies` (64).
  - the drag: 601 of 908 detects verified a probe candidate (`verifies=1`), and then
    `copyRects` refused it.
- Why the self-check passes: `RegionCopyCheck.pageBackground` (`RegionCopyCheck.swift:236-245`)
  is `base | ((x/8 + y) % 5)`. Every background row differs from its neighbours, so every row
  changes on a shift and the matched set has no holes. Real pages are flat.
- Cost: drag p50 +6.6 ms. Detection costs `detectUs` 1.73/4.19 ms on 908 frames, plus
  fine-rect packing (`packUs`) on frames that still send ~118 KB.

#### A4. Bench `scroll`/`hscroll` scroll by fractional pixels (a bench artifact, not a product bug). CONFIRMED.
- `tools/bench/Sources/sidetab-bench/Workloads.swift:635` sets `view.scrollOffset = CGFloat(t * 360.0)`,
  and `:670` sets `CGFloat(t * 140.0)`.
- Both are fractional points, so the glyph anti-aliasing changes every frame and no exact
  per-pixel shift exists.
- Real NSScrollView, Safari and Chrome scrolling lands on device pixels. Without this fix the
  bench can never show a copy on scroll/hscroll, even with A1–A3 fixed.

#### Other observations
- `Session.swift:2636-2640`: with copy negotiated, video blocks stay video-owned even when the
  video submit fails. This is correct per §4.5 but lengthens sticky ownership. It is noise
  next to A1.
- Fine rects (`RegionCopyDetect.rects`, `:120-149`) cut `compBytes` 125 → 118 KB on drag. They
  are not a cost.
- Android apply: `applyCopies` only runs when a REGION carries copies (0 in this run), so it is not
  a cost. Segment-grid overlap checking in `parseRegion` is O(rects × rows). Not measured as a
  problem; leave it.

## R2. Adaptive capture (spec 03) at 120 Hz: spurious `slow` on typing, drag/video regression

### (a) Root causes

#### R2-A. Typing goes `slow` (the diagnosis confirmed, with one correction)

- `RegionPlanner.observe` (`engine/Sources/sidetab-engine/RegionPlanner.swift:58-91`) shifts an
  8-bit per-block history once per call. A block is hot when it changed in `>= hotMin` (5) of
  the last 8 calls (`RegionPlanner.swift:80`).
- `observe` is called only for **non-empty** captures. `processRegionFrame`
  (`Session.swift:2368-2371`) returns early on an empty diff, before `planner.observe`
  (`Session.swift:2433`). So the window is "the last 8 captures that changed anything",
  not the last 8 captures. In a typing run the only thing that changes is the text line, so
  the caret/glyph block changes in nearly every non-empty capture. About 5 keystrokes in the same
  64 px block (≈4–5 characters at 2×) make it hot, whatever the rate.
- `regionMotion` (`Session.swift:2658-2671`, hot test at 2664) returns `(true, "hot")` for **any** non-empty
  `hotNew`, even one block that then goes lossless. `finishRegionFrame` → `RateGovernor.didProcess`
  (`Session.swift:2673-2680`, `RateGovernor.swift:78-93`) enters slow immediately. Typing keeps
  it slow for the burst, because each keystroke is "hot" again within the 250 ms `exitUs`.
- At 60 Hz this classification is harmless: `rateGovernor` is nil (`Session.swift:1100-1108`),
  and hot blocks that compress well stay lossless. Only the governor turns it into a cost.
- Spec 03 §4 (`docs/specs/03-virtual-display-120hz.md:87-94`) says "typing (2–26 cold blocks)
  is not motion". That assumed typing blocks stay cold, which the per-non-empty-capture history
  breaks.

#### R2-B. Drag/video: slow mode never decimates. It delays every capture by ~6.3 ms (corrects the "GPU contention" as the main cause)

- `RateGovernor.admit` (`RateGovernor.swift:70-74`) defers a capture that comes sooner than
  `spacing = 1e6/60 − 2000 = 14,667 µs` after `lastProcessedUs`, to `lastProcessedUs + spacing`.
- `didProcess` sets `lastProcessedUs = frameUs`, the **capture's display time**
  (`RateGovernor.swift:79`). The deferred frame is processed by the timer with its own
  `frameUs` (`Session.swift:2708-2713` `fireDeferredRegionFrame` → `processRegionFrame(pending.frame, frameUs: pending.frameUs)`).
- On a steady 120 Hz capture grid (8,333 µs), the next capture always arrives **after** the
  deferral deadline (16,667 > 14,667). So the stored frame is never replaced; the timer always
  fires and processes it, and `lastProcessedUs` moves only one capture interval. Result:
  **every capture is processed (≈120/s, minus mailbox coalescing), each delayed to
  `previous capture + 14.67 ms`, i.e. ~6.3 ms late.** Python check with the reference
  `tools/region_planner.py` `RateGovernor` and a 120 Hz grid, capture lag 1–4 ms: 24/24 captures
  processed, every one 6,333 µs late (lag 7 ms: all processed, 0 extra delay, no decimation either).
- Matches the flight data: `cap->enc` p95 0.09 → 8.30 ms (the deferral); uFPS 44 → 59 (more
  frames reach the tablet than at 60 Hz, where SCK hands over ~44 distinct drag frames/s); the
  tablet cannot absorb that, so `unackedSets` sits at `maxUnackedSingle` = 3
  (`Session.swift:462`, `tabletBehind` at `Session.swift:3465-3472`) → 188 `tabletBehind`
  skips, a 3-deep queue and +5.4/+12.5 ms glass. The video pacer (`RateGovernor.shouldSubmitVideo`,
  12.5 ms, `Session.swift:1832-1836`) only thins H.264 to ≈60/s and then picks frames that were
  already deferred, so `video` regresses the same way.
- The vectors missed it: `rate_vectors` "drag … admits 14 ms apart"
  (`tools/gen_region_vectors.py:947-978`) calls `admit` but never simulates the timer firing,
  so a deferred frame is never processed.
- Secondary (not fixable in the governor): 120 Hz WindowServer composition raises Metal time
  (`diffUs` typing 1.50 → 5.01 ms, drag `packUs` 1.33 → 5.41 ms). Part of drag's `packUs` is
  the doubled diff/pack work of processing ~2× the captures, which R2-B removes. The rest stays
  and is why typing gains only −4.2 ms instead of −6. Also open: typing `disp->scan` +8.4 ms with
  the governor mostly in fast mode. The flight `cap` lines (`dispUs`, `cbUs`) will show whether
  SCK's callback lag grows at 120 Hz. The size of that effect is unknown.
- Pre-existing, noted only: a capture skipped by `tabletBehind` is not retried. Its change
  waits for the next capture or for the settle tick, which reads `lastBuffer`.

## R4. Wi-Fi link budget (spec 05)

### R4(a): DONE (`a10d9cc`)

Root cause: the skip branch in `processRegionFrame` (`Session.swift:2332-2340` at `c2b4559`) returned before `skipScaled`, which was the only caller of `RungGovernor.onSkip` (`Session.swift:3048`).

### R4(b): LinkMeter climbs to the 300 Mb/s ceiling on Wi-Fi

#### Root cause (confirmed)

`LinkMeter` (`LinkBudget.swift:19-105`) has three evidence paths. On a healthy Wi-Fi stream all three are silent,
so only the idle growth acts:

1. **Samples need `waited == true`** (`LinkBudget.swift:51-58`). `Server.send/sendFrame/sendTiles`
   (`Server.swift:190, 230, 276`) set `waited = _pendingBytes > 0` before `addBacklog`. `NWConnection`'s
   `.contentProcessed` fires when the **kernel** accepts the bytes. The macOS TCP send buffer
   autotunes to hundreds of KB or more, and the session paces itself first (`tabletBehind` with
   `maxUnackedSingle = 3`, `Session.swift:462`), so the app backlog is almost always 0 when a send starts.
   No waited completions means no window gets `minBusyUs` of busy time, and `sampleBps` stays nil.
   The trace showed `sampleMbps: null` all run.
2. **Bloat needs median − min RTT > 40 ms** (`LinkBudget.swift:61-82`). Because the stream is
   app-limited, the kernel queue never fills: RTT is about 4 ms over the minimum, so there is never a cut.
3. **Idle growth treats "no sample" as "idle"** (`LinkBudget.swift:97-103`). Two seconds after the last sample
   (here, two seconds after `init`), every 25 ms tick multiplies `bps` by `1 + 0.10·dt`. From 5 MB/s
   (40 Mb/s) to the 37.5 MB/s ceiling is `ln(7.5)/ln(1.1)` ≈ 21 s, which matches the "~20 s". The stream is
   **app-limited, not idle**: we send 3.8 Mb/s because the tablet paces us, not because the link is free.
   This is the BBR app-limited problem. Growth with no demand behind it is not evidence.

What this breaks downstream (Stage 7): `backlogLimit = L·0.040` ≈ 1.46 MB, so the backlog
skip is effectively off. `videoTargetBps` sits at the settings cap. `regionRate R = 0.85·L − V` is
about 270 Mb/s, so the bucket never throttles REGIONs. The rung "link" target is always rung 0.
Wi-Fi survived only because of chunked settle and `exclusive`.

#### Corrected algorithm (app-limited aware)

Keep the waited-sample EWMA and the bloat cut. Replace idle growth with growth bounded by delivered goodput:

- `onSendDone`: as today, and also `windowAllBytes += bytes` for **every** completion, waited or not.
- On each window close in `tick` (every `windowUs` = 250 ms): push `windowAllBytes` into a ring of the
  last `goodputWindows = 40` windows (10 s), then reset it. `goodput1s(k)` is the sum of windows k−3…k
  × 1e6 / (4·windowUs); with fewer than 4 windows, use the ones present over their span.
  `peakGoodput` is the max of `goodput1s` over the ring.
- `cap = max(initialBps, goodputGain · peakGoodput)` with `goodputGain = 1.5`.
- After the sample step, if **this window gave no sample** (it was app-limited):
  - if `bps > cap`: `bps = cap`. An estimate that demand never tested decays to what we have shown.
  - else, if `now − lastSampleUs ≥ 2 s`: `bps = min(cap, bps·(1 + idleGrowthPerSec·dt))`. This is growth, but only
    up to 1.5× the goodput we have actually achieved, so it probes upward only while demand keeps up.
- A window that **did** give a waited sample uses the EWMA as today and is not capped. A waited sample is
  real evidence of the link, and it can be above the cap.
- Bloat: unchanged, still applied on top.
- `ceilingBps`: 37_500_000 → **18_750_000** (150 Mb/s). The raw 5 GHz probe measured 89 Mb/s
  (research log), so 300 was never reachable.
- Telemetry: add `"goodputMbps"` (the last `goodput1s`) and `"capMbps"` to the `link` line
  (`emitLinkLine`, `Session.swift:2037-2047`), and document them in `tools/flight/SPEC.md`.

With 3.8 Mb/s of demand this holds L at 40 Mb/s (the initial). That gives `backlogLimit` = 200 KB (was 1.46 MB),
`R` ≈ 30 Mb/s and `videoTarget` = min(settings, 20 Mb/s). Those are sane budgets. On a saturating workload the
kernel buffer fills, waited samples appear, and they set L from the link.

#### Edge cases

- Meter just created (empty ring): `cap = initialBps`, so no jump either way. Keep the
  `init(nowUs:)` fix (`78156f1`).
- A long quiet period (typing): goodput near 0, so `cap = initialBps`. L returns to 40 Mb/s within one window
  and does not fall below it without a sample or bloat.
- Bloat cut below the cap: unchanged. Growth back is bounded by the cap and needs 2 s without a sample.
- `waited` samples are unchanged. Do not count unwaited bytes in `windowBytes` or `windowBusyUs`.
- USB: the meter is off (`linkBudgetActive` false on loopback). No change.

#### Tests

- Python reference first: `tools/link_budget.py` `LinkMeter` gets the same change (`window_all_bytes`,
  ring, `cap`, `goodputGain` and `goodputWindows` in `DEFAULT_LINK_METER_CONFIG`, ceiling 18_750_000).
- `tools/gen_region_vectors.py` `link_meter_vectors()`:
  - Replace "idle growth after 2 s" with "app-limited: no growth above the initial with no demand"
    (ticks 1–4 s, no sends, expect 5_000_000 throughout).
  - Add "app-limited growth bounded by 1.5× goodput": unwaited sends of 2 MB per 250 ms window
    (8 MB/s goodput), then ticks to 6 s. Expect bps to grow from 5 MB/s, never above 12 MB/s, and reach 12 MB/s.
  - Add "an inflated estimate falls to the cap": a waited sample sets about 13.5 MB/s, then 3 s
    of unwaited 100 KB/window sends. Expect bps = max(initial, 1.5·0.4 MB/s) = 5 MB/s from the first
    app-limited window close.
  - Add "the ceiling is 150 Mb/s".
  - Keep the instant/busy/short/bloat/floor cases. Their numbers must not change.
- Swift: `LinkBudget.swift` `LinkMeterConfig` gets `goodputGain = 1.5` and `goodputWindows = 40`;
  `RegionVectorCheck.checkLinkMeter` reads them (optional keys, defaulting to those values).
- Commands, from the repo root:

```
python3 tools/gen_region_vectors.py            # regenerate docs/test-vectors/regions-v1.json
python3 tools/gen_region_vectors.py --check
cd engine && swift build -c release && cd ..
engine/.build/release/sidetab-engine --check-region-vectors docs/test-vectors/regions-v1.json
cd android && ./gradlew testDebugUnitTest   # the JSON is shared; must stay green
```

#### Bench and acceptance (Wi-Fi 5 GHz)

- `youtube -d 30` and `typing -d 20`: every `link` line has `linkMbps ≤ max(40, 1.5 × peak goodputMbps over the last 10 s)`.
  It never reaches 150. youtube stays ≥ 46 uFPS with maxBL ≤ 64 KB and 0 backlog skips.
- `drag -d 20` and `scroll -d 20` (these push 15–45 Mb/s): `linkMbps` is between 0.67× and 1.5× of `goodputMbps`
  on ≥ 80% of lines. When `sampleMbps` is non-null, it is within 30% of the bench's measured goodput (spec 05 §9).
- Throttled (AirDrop Everyone): L falls (bloat or samples) and `backlogLimit` drops below 200 KB within 2 s.
- USB: there is no `link` line (the meter is off).

### R4(c): DONE (`aadf699`)

#### (a) Root cause: confirmed, with a correction on the line

The in-session switch paths are correct:
- `applyFront(false)` (:726-733) and `fallBackToQueue` (:757-766) call `FrontBuffer.apply(..., false)`, then `requestRedraw()`.
- That sets `EGL_RENDER_BUFFER=BACK`, which takes effect at the next swap, and sets `FRONT_BUFFER_AUTO_REFRESH=false` (`FrontBuffer.kt:126-150`).

The leak is in **`release()` (`CanvasCompositor.kt:460-494`)**. It calls `deleteGl()` (:483) and `eglDestroySurface` (:485) while the window is still in shared-buffer + auto-refresh mode. It never turns either off, and never swaps so the driver could leave shared-buffer mode.
- the front → queue switch went through a reconnect. The CONFIG change makes `MainActivity:817` call `compositor?.release()` and build a new compositor on the same SurfaceView `Surface`.
- `eglDestroySurface` does not reset `native_window_set_auto_refresh` or `native_window_set_shared_buffer_mode` on the `ANativeWindow`/BLAST queue. So the new queue-mode compositor inherits auto-refresh at 120 Hz.
- Its setup (:1528-1637) never sets the attributes back to off, because `frontWanted` is false and `applyFront` is never called.

A second hole: a crash or kill while in front mode leaves the same state for the next compositor on that surface. That too is fixed by resetting in setup.

The shipped fix differs from the draft in one way: `release()` does **not** swap after `apply(false)`, because swapping an undefined back buffer could flash. Auto-refresh is turned off immediately by the attribute call, and `setUp()` of the next compositor resets the render buffer, which applies at its first swap.

## R3. Front buffer (spec 02): FRONT_GPU 11.8–21 ms, glass worse than queue

### (a) Root cause: confirmed and sharpened

1. **The offscreen composition is never scissored.** `drawAndSwap` (`CanvasCompositor.kt:571`) does three things every frame in front mode:
   - It calls `drawBase(canvasFbo)` at :612. That is `drawBase` :1111-1131: a full `glClear` of 2400×1600, then a full-canvas base draw. On the scaled rung with `catmull`, the base draw is two more passes: `prepareUpscale` :1172-1191 draws the scaled frame 1:1 into `fbo`, then a full-canvas 5-tap `drawCatmullRegion`.
   - It calls `drawStill()` at :613 (:1208-1227). This is one more full-canvas quad, blended, that samples the still and mask textures.
   - Only after that does `copyCanvas(full=false)` at :614/:1379-1399 scissor to the merged damage.

   On the Adreno 613 one full-screen textured pass costs ~4.5 ms (hard facts), and there are 3–4 of them, so ~12 ms. That matches FRONT_GPU 11.84/12.03 on typing, where damage is 1–2 blocks. Damage was already only what changed, because `FrontDamage` is fed from `applyRegion`, the copies, the stills, the settle/clear/fade paths, and `addUnsettled` at :607. The `canvasFbo` texture keeps its contents between frames, so the full re-render buys nothing.

2. **Why it shows up as latency rather than as hidden GPU load.** The same full redraw also happens in queue mode, but there it overlaps SurfaceFlinger's 12.3 ms queue. In front mode it is on the critical path twice:
   - `afterPresent` (region ACKs, PRESENTED) only runs when `FenceWaiter` returns (:641-646, :824-845). `FRONT_GPU` = swap start → fence (:843), so every ACK waits for the full redraw. That is why typing E2E went from 10.5 to 21.9 ms.
   - The host paces on those ACKs, so `tabletBehind` skips rise: 2→71 drag, 54→187 scroll, 207→424 youtube.
   - `deferDraw` (:657-674) adds up to 2 ms more per burst.

   Net effect: 11.84 GPU + 4.17 ≈ 16.0 ms, against 16.6 ms in queue mode. The present win is used up.

3. **Secondary, also a queue-mode waste.** `prepareUpscale` (Catmull pass A, ~1632×1088) re-runs on every draw, including still-only or region-only draws where `scaledPts` did not change. The cause is that `fboReady = false` is reset unconditionally at :1117.

4. **Not a cause.** `glFinish` is not used. `copyCanvas` only does `glFlush` (:1398). The fence wait runs on its own thread and is fine once the GPU work is small.

**Is the full draw needed at all?** No.
- The FBO has to stay. Drawing base + still straight into the front buffer would scan out a half-drawn picture: the video under the text for one refresh, which is exactly the tile-2 duplication the FBO fixed.
- What is not needed: re-rendering pixels outside the damage. The fix is to compute the merged damage rects once per frame, then scissor the clear, the base and the still into `canvasFbo` to those rects, then copy the same rects. The copy is already scissored. That is the whole fix.
- Blitting the damaged rects from `canvasFbo` is already what `copyCanvas` does.
- Uploading regions straight into the front buffer would skip the still/mask blend, and that blend is the crispness rule. Rejected.
