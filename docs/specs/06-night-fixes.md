# Spec 06: night-0607 regression fixes

Status: **briefs ready (2026-12-07 night).** Each section can be implemented on its own branch
off `night-0607-specs`. That branch is `night-0607` plus the four safe commits listed under
"Already committed". Evidence comes from Neon's on-device validation,
`~/dev/sidetab-notes/bench/night-0607-validation.md` (commit `c2b4559`, USB and 5 GHz Wi-Fi,
panel at 120 Hz). Line numbers in the root-cause notes are at `c2b4559`. Since then the four
commits have shifted `Session.swift` by about 10 lines, so search by function name.

**Every implementer:** Read docs/research-log.md first and append an entry when done.
Commit with `git -c user.name=andresmarpz -c user.email=andresmarpz@users.noreply.github.com commit`.
No push, no PR.

Product rule: crisp first, then lowest latency, then a steady 60 fps.

## Ranking (user-visible value per effort) and tomorrow's defaults

| # | Item | Root cause (short) | Fix size | Tonight (3.5 h device) | Default tomorrow |
|---|---|---|---|---|---|
| 1 | **R5** video caps ~52 uFPS | `regionSettleTick` sends a settle REGION every 25 ms mid-video (534 in 19 s). Each one takes 1 of 3 unacked slots and costs a tablet present, so captures skip as `tabletBehind`. | S, ~25 lines + check | **Yes**: ~20 min bench | On (250 ms mid-video settle interval) |
| 2 | **R1** COPY slows scroll/drag | (A1) detection runs before the ownership check, burning 4–6 ms of sync GPU on every video-owned capture; (A2) `lastWasStrong` stops probing after one speed change; (A3) the matched set leaves holes at unchanged rows, so `copyRects` exceeds 64 and returns nil; (A4) bench scroll is sub-pixel | Steps 1+2+4: S. Step 3: M | Steps 1, 2, 4 yes; step 3 if started first. ~30 min bench | **Off** (committed `0a602fd`, opt-in `SIDETAB_REGION_COPY=1`). Loses nothing measured: COPY fired 0 times |
| 3 | **R2** adaptive 120 Hz | Typing: any hot block counted as motion (**fixed**, `727520c`). Drag/video: slow mode defers each capture to `last + 14.67 ms`, but `lastProcessedUs` takes the deferred frame's own time. So on an 8.33 ms grid every capture is processed, each ~6.3 ms late, at ~59 fps, and the tablet falls behind | S–M (~40 Swift + ~30 Python + vectors) | **Yes**: ~20 min bench | `highRefresh` **off** unless tonight's bench meets §R2 acceptance. Off loses −4.2 ms typing input glass p50 |
| 4 | **R4** Wi-Fi meter/rung | (a) region skips never reached `onSkip` (**fixed**, `a10d9cc`); (b) `LinkMeter` only samples `waited` sends, the kernel buffer absorbs everything, and idle growth treats an app-limited stream as idle, reaching 300 Mb/s in ~21 s; (c) front-buffer auto-refresh leaked through `release()` (**fixed**, `aadf699`) | (b): M, ~60 Swift + Python + 4 vectors | (b) yes if started early; one Wi-Fi rebench, ~15 min | Link budget on (as now). (b) not merged means no regression against today, but `linkMbps` is meaningless |
| 5 | **R3** front buffer | `drawAndSwap` redraws the whole 2400×1600 canvas (3–4 full passes, ~12 ms) into `canvasFbo` every frame; only the copy is scissored. ACKs wait on that fence | M, ~80 lines, GL state risk | No (needs a debug APK and 4×2 runs, and the default needs run C with the user anyway) | **Off** (unchanged). Loses the SF-queue bypass (~8–12 ms typing, estimated), but the current front build is slower than queue, so nothing that works is lost |

Suggested device order tonight:
1. R5 (biggest uFPS win on every video workload).
2. R2 Change 1, with the 120 Hz typing/drag/video A/B. Flip `highRefresh` on only if it passes.
3. R1 steps 1+2+4, then step 3.
4. R4(b) on Wi-Fi, which also verifies R4(a) and R4(c).

R3 waits.

## Already committed on `night-0607-specs` (verify on device, no further code)

| Commit | Item | What | Tests | Device check for Neon |
|---|---|---|---|---|
| `0a602fd` | R1 default | COPY opt-in: negotiated only with `SIDETAB_REGION_COPY=1` (and no `--no-region-copy`). `docs/protocol.md` updated | `--check-region-copy` OK (the harness calls detect directly) | Flight CONFIG `regions` has no `copy:true` by default; `scroll`/`video` `cap->enc` back to COPY-off numbers |
| `aadf699` | R4(c) | `CanvasCompositor.release()` calls `FrontBuffer.apply(false)` before destroying the surface when front was on; `setUp()` resets auto-refresh/shared-buffer on a mutable config | `testDebugUnitTest`, `compileReleaseKotlin` (EGL has no JVM seam) | `frontBuffer` on → `front active` → off (reconnect) → `typing` bench matches present fences without restarting `MainActivity`; `dumpsys SurfaceFlinger` shows no auto-refresh on the layer |
| `727520c` | R2-A | `RateGovernor.isMotion`: a hot set is motion only at ≥ 16 blocks (`hotMotionMin`) | New `checkMotion` table in `--check-region-vectors` (the 4-block typing case fails on the old rule) | 120 Hz `typing`: 0 `rate` switches to slow |
| `a10d9cc` | R4(a) | Region-path skips feed `RungGovernor.onSkip` through `RungGovernor.skipFeeds`: `backlog` always, `tabletBehind` only when the oldest unacked set is ≥ 100 ms old, `pendingSets` never. `skipScaled` uses the same rule | New `checkRungSkipFeeds` (truth table + a skip burst steps the rung down) | Wi-Fi `youtube` clean link: ≤ 2 `rung` lines, none ratcheting to the last rung; throttled (AirDrop Everyone): a `rung` `why:"skips"`/`"backlog"` within 1 s, back to 0 within 5 s after |

Why R4(a) is not spec-literal: feeding every `tabletBehind` skip would push the rung down
while R5 is unfixed. Most of those skips are settle-slot skips plus the fixed ~8.5 ms decode,
which a smaller picture does not help. Stepping back up needs 3 s with zero skips, so the
rung would ratchet to 1200×800 and stay there, losing crispness for nothing.

Build and checks run for these commits: `cd engine && swift build -c release`,
`.build/release/sidetab-engine --check-region-vectors ../docs/test-vectors/regions-v1.json` (OK),
`--check-region-copy` (OK), `python3 tools/gen_region_vectors.py --check` (ok),
`cd android && ./gradlew testDebugUnitTest compileReleaseKotlin` (OK).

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
  with dark and letterboxed areas (p50 2 blocks). Neon counted 534 settles in 19.4 s (27/s) and 386 in 29.4 s.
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

### Fix: pace settles while video is playing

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
  means the old behaviour, so the helper returns true). This lets Neon A/B 250 and 500 ms without a rebuild.
- The refresh path (`needsRegionRefresh`) and USB/Wi-Fi chunk sizing are unchanged. The batch is
  bigger, but still ≤ 1 MB on USB, and the bucket and halve-once on Wi-Fi. The blocks are mostly 81 B.

### Edge cases

- Video stops: `lastRegionVideoUs` ages past 100 ms, and settle resumes every tick. Every block
  goes crisp within `settleUs + videoActiveUs + 25 ms` ≈ 225 ms on USB and 325 ms plus Wi-Fi chunking (425 ms measured) on Wi-Fi.
- Typing beside playing video (`video` workload: chat plus panel). Typed blocks that `exclusive` pulled into
  video now go crisp within ≤ 600 ms instead of ≤ 100 ms. This is the trade. At 250 ms it is ≤ 350 ms with
  about 1 uFPS less. Keep 500 ms unless Neon sees blurry chat text in `video` mid-screencaps.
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

### Bench and acceptance (Neon, USB 120 Hz panel, back to back against `night-0607`)

- `fullvideo -d 20`: **≥ 58 uFPS** (now 52.1), `tabletBehind` skips ≤ 60 (now 234), settle REGIONs ≤ 50
  (now 534). Checkerboard 0/25 bar mismatches, 0 dual-emit captures.
- `youtube -d 30`: ≥ 57 uFPS (now 51.3), maxBL ≤ 64 KB.
- `video -d 20`: ≥ 57.7 uFPS (unchanged or better). The mid screencap chat column has 0 blocks off by > 16.
- Video stop: after `fullvideo` ends, every block is lossless (idle screencap `badBlocks>16` pill-only)
  within **1 s**. Flight shows the last settle ≤ 300 ms after the last video set.
- Wi-Fi `youtube` and `fullvideo`: uFPS ≥ the Stage 7 numbers (46.5 / 50.7), 0 backlog skips.
- `typing` and `typing-spinner`: unchanged (no video, so no gating).

### Size, tonight, default

About 25 lines plus one test. **Tonight: yes.** This is the best value per effort of the three, because it
lifts every video workload on both transports. Default: on (250 ms, see the decision below). With
`SIDETAB_SETTLE_MIDVIDEO_MS=0`, the old behaviour comes back.

### Brief for the implementer

> Read docs/research-log.md first and append an entry when done.
> Branch `fix/r5-settle-pacing` off `night-0607-specs`. Implement "Fix" above: `LinkBudget.settleAllowed`
> (plus its two constants), the `lastRegionVideoUs` / `lastSettleSentUs` stamps in `Session.swift` (set
> after `handleScaledFrame` returns true in `processRegionFrame`, and after the settle `appendRegionSet`
> in `regionSettleTick`; reset where `regionPlanner` is rebuilt), the gate in `regionSettleTick` after the
> `tabletBehind` / `pendingSets` check, and the `SIDETAB_SETTLE_MIDVIDEO_MS` knob (0 = always allowed;
> default 250). Add `checkSettlePacing` to `RegionVectorCheck.swift`. Do not change `RegionPlanner`,
> `exclusive`, `stickyMin`, `settleUs` or the refresh path. Run the commands above. Commit with
> `git -c user.name=andresmarpz -c user.email=andresmarpz@users.noreply.github.com commit`. No push.


**Orchestrator decision on the interval (overrides 500 ms above):** default **250 ms**, because
crisp comes first. Text typed beside playing video goes crisp within ≤ ~350 ms, at a cost of
about 1 uFPS against 500 ms. `SIDETAB_SETTLE_MIDVIDEO_MS` defaults to 250. Neon A/B's 250 and 500
on `video` and `fullvideo`. If 250 misses ≥ 58 uFPS on `fullvideo` while 500 passes, report
both and keep 250 unless the mid screencaps at 500 show 0 blurry chat blocks.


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
- This matches Neon's numbers:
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
- Neon's `clean-3`: copy on frame 1 (shift (0,32)), then 0 copies for 154 frames. Any dropped or
  coalesced capture (and 54 skips happened) doubles the per-capture shift, which fails this gate.

#### A3. Matched set has holes at unchanged rows → `copyRects` > 64 → nil (why drag/winmove never copy). CONFIRMED.
- `RegionCopyDetect.swift:62`: `matched = segments.subtracting(mismatched)` uses only *changed*
  segments.
  - On flat-background text, the blank rows between lines (and blank columns) are unchanged
    after a shift, so they are not in `segments`.
  - Every text line becomes its own run in every block column.
  - `copyRects` (`RegionCopy.swift:197-215`) bridges no gaps (`gapRows: 0`) and returns nil
    above `RegionWire.maxCopies` (64).
  - Neon's drag: 601 of 908 detects verified a probe candidate (`verifies=1`), and then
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

#### Minor (no action tonight)
- `Session.swift:2636-2640`: with copy negotiated, video blocks stay video-owned even when the
  video submit fails. This is correct per §4.5 but lengthens sticky ownership. It is noise
  next to A1.
- Fine rects (`RegionCopyDetect.rects`, `:120-149`) cut `compBytes` 125 → 118 KB on drag. They
  are not a cost.
- Android apply: `applyCopies` only runs when a REGION carries copies (0 tonight), so it is not
  a cost. Segment-grid overlap checking in `parseRegion` is O(rects × rows). Not measured as a
  problem; leave it.

### (b) Implementation brief (DeepSeek)

Read docs/research-log.md first and append an entry when done.

Branch: `r1-copy-fixes` off `night-0607-specs`. Four commits, one per step. Engine only (Swift) plus
the bench. No Android or wire change. Do not touch `tools/region_copy.py` or the vectors:
`copyRects`, `fineRects` and `voteShifts` keep their semantics.

#### Step 1: ownership pre-check before any GPU work (A1)
File: `engine/Sources/sidetab-engine/RegionCopyDetect.swift`, `detect(...)`.
- Before line 84 (`if let previous`), count the *changed* segments whose block is
  region-owned: for each set segment `s` of `input`, take `y = s / blocksX`, `c = s % blocksX`
  and `block = (y / 64) * blocksX + c`, and count it if `!planner.isVideoOwned(block: block)`.
  - Do this in one pass with a `[Bool]` of video ownership built once, as `regionOwned` does.
    Hoist that array out of `regionOwned` and pass it in, so it is built once per detect, not
    once per verify.
- If `ownedCount < max(referenceMatchAccept, totalSegments / 2)`, return immediately:
  `Result(segments: input, changed: changed, copies: [], shift: nil, verifies: 0, detectUs: <elapsed>, applyUs: 0, applyFailed: false, ratio: 0)`.
  - Add `var skipped: Bool` to `Result` (true here, false elsewhere) for telemetry.
- This is exact, not a heuristic: `regionOwned` only ever keeps segments in region-owned
  destination blocks, so `matched.count <= ownedCount`, and acceptance needs
  `matched.count >= needed`. No GPU call when it cannot succeed.
- Session: no change needed. `Session.swift:2421` sets `lastShift = nil` because `shift` is nil.
- Telemetry (`Session.swift:2873`, `copyFields`): add `"detectSkip":true|false`.

#### Step 2: probe whenever the reused shift fails (A2)
File: `RegionCopyDetect.swift`.
- Delete `lastWasStrong` and the `if !lastWasStrong` wrapper (`:95-97` and the closing brace at
  `:109`). Always run the probe stage when the reused shift did not verify.
- `maxVerifies` (3) still bounds the cost, and the failed previous shift counts as one of them.
- Delete `trustedRatio` (`:12`). Keep `Previous.ratio` (telemetry/tests use it) or drop it if
  nothing reads it (`grep -n "ratio" engine/Sources/sidetab-engine/*.swift`).

#### Step 3: matched set includes unchanged segments that verify (A3)
File: `RegionCopyDetect.swift`, `verify(_:)` at `:59-82`.
- Build once, before `verify` is defined:
  `candidates = SegmentMask` with every segment (every row `y` in the block's rows, clamped to
  `canvasH`) of every block set in `changed`.
  - These are the changed blocks taken whole, so unchanged rows inside them are candidates too.
  - Add a helper `SegmentMask.init(blocks: BlockMask, blocksX:, height:, widthPx:)` or a
    `setBlock` loop; `setBlock(_:)` already exists (used in `RegionGPU.changedSegments`).
- In `verify`:
  `var matched = candidates.subtracting(mismatched)` (was `segments.subtracting(mismatched)`),
  then `regionOwned(...)` as today.
- Acceptance counts only changed segments:
  - `let explained = matched.intersection(segments).count`. Add `intersection` to `SegmentMask`
    if it is missing (word-wise AND).
  - `guard explained >= needed, let rects = copyRects(matched, ...)`.
  - `ratio = Double(explained) / Double(max(1, totalSegments))`.
- `segments.formSubtract(matched)` stays. Unchanged segments are not in `segments`, so this is
  the same as subtracting `explained`.
- Why it is correct:
  - `shiftMismatch` marks every pixel of `area` where `current[p] != reference[p - shift]` or
    `p - shift` is off-canvas. `area` is the bbox of `changed`, so it covers every candidate.
  - So every pixel of a matched unchanged segment satisfies `current[p] == reference[p] == reference[p - shift]`.
  - Copying it writes the same value the tablet already shows, provided the source is
    region-owned, and `regionOwned` already enforces that.
- Edge cases:
  - The last block row is partial (`canvasH % 64`): clamp rows to `< canvasH`.
  - The last block column is partial (`canvasW % 64`): `copyRects`/`mergeColumns` already handle
    `x + w == canvasW`. Do not change them.
  - A uniform area now matches any vertical shift and gets copied. That is harmless (§9.4) and
    makes rects *fewer*.
  - Off-canvas sources are already mismatched by the kernel.
  - If `copyRects` still returns nil (> 64 rects), keep failing for now. Log it in telemetry:
    add `"detectWhy"` with one of `"skip"`, `"noVote"`, `"verifyFail"`, `"tooManyRects"`,
    `"applyFail"`, `"ok"`.
    - Set it from the code path in `detect` (a new `Result.why: String`).
    - Emit it in `copyFields`, so Neon can tell whether a cap-to-64-largest follow-up is needed.

#### Step 4: bench scrolls by whole device pixels (A4)
File: `tools/bench/Sources/sidetab-bench/Workloads.swift`.
- `:635`: `let scale = win.backingScaleFactor; view.scrollOffset = (CGFloat(t * 360.0) * scale).rounded() / scale`.
- `:670`: the same with `140.0`. Read `win` from the enclosing scope; both cases create `win`
  just above.
- The COPY-off baseline must be re-run with the new bench binary. Old scroll numbers are not
  comparable.

#### Tests (`engine/Sources/sidetab-engine/RegionCopyCheck.swift`, cases added to `run()`)
Each case must fail on `night-0607` as it is and pass after the fix.
- **Case 7, flat-background text scroll (A3):**
  - Add `pageBackgroundFlat(width, height, light:)`: every pixel `base`, no `(x/8 + y) % 5` term.
  - Build a text page on it (a `textPage` variant with a `flat: Bool` parameter).
  - Scroll 8 frames by `scrollStep`.
  - Require: every frame carries a copy; `copyRects.count <= 64`; median bytes `<= frameTargetBytes`.
- **Case 8, speed change mid-gesture (A2):**
  - Offsets: `0, 32, 64, 96, 160, 192, 224` (frame 4 jumps 64, as a coalesced capture would).
  - Require: every frame carries a copy, including the one right after the jump.
- **Case 9, video-owned change skips detection (A1):**
  - `planner.commit(lossless: empty, video: fullMask)`, then scroll one frame.
  - Require: `stats.verifies == 0`, `stats.skipped == true`, 0 copies.
  - Expose `verifies` and `skipped` in `Harness.Stats` if they are missing; the harness calls
    `RegionCopyDetect.detect`, so it sees the result.
- Cases 1–6 must still pass unchanged (case 6 checks the ownership filter).

#### Build and test commands
```
cd engine && swift build -c release
cd engine && swift run -c release sidetab-engine --check-region-copy      # REGION COPY OK
cd engine && swift run -c release sidetab-engine --check-region-vectors   # unchanged, must pass
cd engine && swift run -c release sidetab-engine --check-region-gpu
cd tools/bench && swift build -c release
python3 tools/region_copy.py --self-test 2>/dev/null || true   # untouched; run if it has a self-test
```
No Android build is needed: no wire or tablet change.

#### Expected bench effect / acceptance for Neon (USB, 120 Hz panel)
Run back to back with the new bench binary: COPY on vs `SIDETAB_REGION_COPY=0` (or `=1` if
the default flips to opt-in, see (c)).
- **Step 1 alone:** `scroll`, `hscroll`, `video`, `fullvideo`, `youtube` with COPY on are within
  ±1 ms glass p50 and ±2 ms p95 of COPY off.
  - `cap->enc` p50 within 0.5 ms of off.
  - On a video-owned frame the `region` line shows `detectSkip:true` and `detectUs` < 50 µs.
- **Steps 1–4:**
  - `scroll`: ≥ 90% of captures carry a copy and are `rep r` (not `s0`); `compBytes` p50
    < 20 KB; glass p95 ≤ COPY-off p95. Expect glass p50 *below* off, because there is no video
    decode on the tablet.
  - `hscroll`: ≥ 80% of captures carry a copy.
  - `drag`: copies on ≥ 80% of frames; `compBytes` p50 ≤ 50 KB (was 118 KB); glass p50 ≤ off p50 + 1 ms.
  - `typing`: `detectUs` absent (under 16 blocks) and glass unchanged.
  - `--crispness` after scroll at rest: MAE ≤ 0.05% above the pill-only floor; `badBlocks>16`
    pill-only.

### (c) Size, tonight, default
- **Step 1** (the gate): S, about 30 min with a test. Realistic tonight. Zero risk: exact
  necessary condition, no wire change.
- **Steps 2+4:** S, about 20 min. Realistic tonight.
- **Step 3:** M, 1–1.5 h with case 7. Realistic tonight if started first, but it needs one bench
  pass (scroll/hscroll/drag, about 20 min of device time).
- **Default for tomorrow: COPY OFF** unless steps 1–4 land *and* Neon's acceptance passes
  tonight.
  - Lost if off: nothing measured. COPY fired 0 times on every real workload, so off is the
    status quo of what users got.
  - Lost potential: lossless scroll on Wi-Fi, and drag bandwidth about −60%.
  - Off also removes the A1 cost on video/youtube (`cap->encStart` −5 ms).
  - If only step 1 lands, ON costs about nothing, but it is still pointless, so keep it OFF.


### Already done
The default is opt-in (`0a602fd`). Neon's COPY-on runs need `SIDETAB_REGION_COPY=1`, so
swap "COPY on vs `SIDETAB_REGION_COPY=0`" above for "`SIDETAB_REGION_COPY=1` vs unset".
Flip the default back on only when steps 1–4 pass the acceptance above on USB **and** Wi-Fi.


## R2. Adaptive capture (spec 03) at 120 Hz: spurious `slow` on typing, drag/video regression

### (a) Root causes

#### R2-A. Typing goes `slow` (Neon's diagnosis confirmed, with one correction)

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

#### R2-B. Drag/video: slow mode never decimates. It delays every capture by ~6.3 ms (corrects Neon's "GPU contention" as the main cause)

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
- Matches Neon's flight data: `cap->enc` p95 0.09 → 8.30 ms (the deferral); uFPS 44 → 59 (more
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
  SCK's callback lag grows at 120 Hz. Measure it; don't fix it tonight.
- Pre-existing, noted only: a capture skipped by `tabletBehind` is not retried. Its change
  waits for the next capture or for the settle tick, which reads `lastBuffer`.

### (b) Implementation brief (DeepSeek), branch `adaptive-fix` off `night-0607-specs`

Read docs/research-log.md first and append an entry when done.

Scope: engine only (Swift) + Python reference + vectors. No wire change, no Android change.

#### Change 1: the governor drops a capture instead of delaying it (R2-B)

New semantics: a capture that comes too soon in slow mode is **dropped**, unless no newer
capture follows. Only the last capture before the screen goes quiet is processed late, so the
spec's guarantee still holds.

`engine/Sources/sidetab-engine/RateGovernor.swift`:
- `RateGovernorConfig`: add `var captureIntervalUs: Int64 = 8_333` (1e6 / displayHz).
- `admit(frameUs: Int64, nowUs: Int64) -> Admit`:
  - fast → `.process`;
  - slow and (`lastProcessedUs == nil` or `frameUs − last >= spacingUs`) → `.process`;
  - else → `.deferUntil(max(last + spacingUs, nowUs + config.captureIntervalUs + config.marginUs))`.
    The deadline falls after the next capture is expected to arrive, so on a steady stream the
    next capture replaces the stored one and is admitted itself, and the stored one is dropped.
- `didProcess` unchanged (`lastProcessedUs = frameUs` stays correct now that deferred frames
  are only the trailing ones).
- Update the `admit` doc comment and spec 03 §4 / §5.1 text (one paragraph: "deferral is a
  trailing-frame guard, not a delay").

`engine/Sources/sidetab-engine/Session.swift`:
- `startPipeline` (`~1103`): pass `captureIntervalUs: Int64(1_000_000 / displayHz)` into the config.
- `handleRegionFrame` (`~2313`): `governor.admit(frameUs: frameUs, nowUs: Int64(hostUptimeMicros()))`.
  On `.process`, set `deferredRegionFrame = nil` before `processRegionFrame` (keep the timer
  object; it fires, finds nil and returns). A frame stored earlier is older than the one being
  admitted, so processing it would only repeat work.
- `deferRegionFrame` / `fireDeferredRegionFrame`: unchanged otherwise.

`tools/region_planner.py` `RateGovernor`: same change (`capture_interval_us=8_333`,
`admit(frame_us, now_us=None)`, where `now_us=None` means `frame_us`). Keep integer math
identical to Swift.

`tools/gen_region_vectors.py` `rate_case`/`rate_vectors`:
- Pass `captureIntervalUs` in `config` and `nowUs` on every `admit` step. The Swift reader
  (`RegionVectorCheck.checkRate`, `RegionVectorCheck.swift:684-741`) reads them, with
  `nowUs` defaulting to `frameUs` and `captureIntervalUs` to 8,333.
- Fix the expected deadlines of the existing "drag" case. Python generates them; update its
  `check_drag` asserts to the new formula.
- New case **"120 Hz grid processes every other capture with no delay"**: a simulated stream
  (in the generator, as a step list): captures at `t0 + k*8333`, arrival `now = frame + 1500`.
  Admit each one. When it is deferred and the next capture is admitted before the deadline,
  the stored frame is dropped. When the step script says `{"op":"fire","nowUs":…}`, process the
  stored frame. Add a `fire` op to Python and Swift: it processes the stored frame if any;
  `expect` is the processed `frameUs` or null. Assert in Python: processed count = ceil(n/2),
  and every processed frame was processed at its arrival (no frame processed more than 0 µs
  after arrival, except the trailing one).
- New case **"trailing capture after motion is processed"**: the last capture is off-grid,
  no newer capture follows, `fire` at the deadline processes it, and the deadline is
  `<= arrival + 8333 + 2000`.
- Regenerate: `python3 tools/gen_region_vectors.py`, then `python3 tools/gen_region_vectors.py --check`.


#### Change 2 (R2-A): DONE in `727520c`
`RateGovernor.isMotion` / `hotMotionMin = 16` plus `checkMotion`. Do not redo it. Keep `hotMin` and the planner history unchanged; a time-based history is a separate experiment (log it as OPEN).

#### Edge cases
1. Steady 120 Hz drag: processed on the 60 Hz grid (frames 0, 16.7, 33.3 …), no added delay.
2. SCK delivers irregularly (e.g. 76/s while dragging): a capture ≥14.67 ms after the last
   processed one is processed at once, and the others are dropped unless they are trailing.
3. Last capture of a gesture is off-grid: processed ≤ 10.3 ms after arrival (once per gesture).
   Settle follows anyway.
4. Fast → slow on the first motion frame is unchanged. Slow → fast still needs 250 ms quiet.
5. Pipeline restart/refresh: `rateGovernor.reset()` and `cancelDeferredRegionFrame()` already
   run (`Session.swift:972, 1434, 1736`). Keep them.
6. Env overrides (`SIDETAB_DISPLAY_HZ`, `SIDETAB_CAPTURE_FPS`) still disable the governor.
7. A deferred frame must never be processed after a newer frame was processed (the existing
   `capUs > lastRegionProcessedCapUs` guard plus the new `deferredRegionFrame = nil`).
8. Typing that reflows a paragraph (≥16 blocks changing every keystroke) can still go slow.
   This is accepted; log the switch reason.

#### Build and test commands
```
cd engine && swift build -c release
swift run -c release sidetab-engine --check-region-vectors ../docs/test-vectors/regions-v1.json
swift run -c release sidetab-engine --check-region-copy
python3 tools/gen_region_vectors.py --check          # from the repo root
python3 -m pytest tools/flight/test_flight.py -q     # if flight.py touched (it should not be)
cd android && ./gradlew testDebugUnitTest            # vectors are shared; must stay green
```

#### Bench (Neon, USB, panel 120 Hz, regions on, `high_refresh` true vs false back to back, 20 s)
- `typing --crispness`: input glass p50 ≤ 45.5 ms (≤ off − 4), p95 ≤ off; **0** `rate` switches to
  slow; 100% `rep r`.
- `drag`: glass ≤ 43.7/53.6 ms (off + 1 / + 2; off was 42.7/51.6); `tabletBehind` skips ≤ 20
  (off 2); `cap->enc` p95 ≤ 1 ms; `region.rate` 60 for the motion; flight `rate` `decimated`
  counter ≈ half the captures during drag.
- `video`: glass ≤ off + 1 (off 40.2/48.7); uFPS ≥ off − 1.
- Expected: drag returns to ≈ the 60 Hz numbers (the governor now really runs at 60); residual
  WindowServer GPU contention may leave +1–2 ms on `packUs`. If drag p50 stays > off + 2 ms
  after this fix, the remaining cost is the 120 Hz composite, and the default stays off.
- Also record `cbUs − dispUs` from flight `cap` lines for typing at 60 vs 120 (the open
  `disp->scan` +8.4 ms question).

### (c) Size, tonight, default

- Fix size: S–M. ~40 lines Swift (governor + Session + check), ~30 lines Python + vector
  regeneration. ~1 h implementation, ~20 min device time (typing/drag/video × on/off).
- Tonight: **yes**. Change 2 alone (motion threshold) is a near one-liner. Change 1 is small but
  touches the vectors.
- Default for tomorrow: **`highRefresh` stays OFF** (as shipped) unless Neon's bench of this
  branch meets the drag and typing numbers above tonight. Then turn it on. With it off we lose
  the 120 Hz typing win: −4.2 ms input glass p50 (49.3 → 45.1). Crisp is unaffected either way.
  With it on and unfixed, drag/video lose +5–6 ms p50 and +12–14 ms p95, which breaks the
  latency rule for the common gesture.


## R4. Wi-Fi link budget (spec 05)

### R4(a): DONE (`a10d9cc`). See "Already committed"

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
   Neon saw `sampleMbps: null` all run.
2. **Bloat needs median − min RTT > 40 ms** (`LinkBudget.swift:61-82`). Because the stream is
   app-limited, the kernel queue never fills: RTT is about 4 ms over the minimum, so there is never a cut.
3. **Idle growth treats "no sample" as "idle"** (`LinkBudget.swift:97-103`). Two seconds after the last sample
   (here, two seconds after `init`), every 25 ms tick multiplies `bps` by `1 + 0.10·dt`. From 5 MB/s
   (40 Mb/s) to the 37.5 MB/s ceiling is `ln(7.5)/ln(1.1)` ≈ 21 s, which matches Neon's "~20 s". The stream is
   **app-limited, not idle**: we send 3.8 Mb/s because the tablet paces us, not because the link is free.
   This is the BBR app-limited problem. Growth with no demand behind it is not evidence.

What this breaks downstream (Neon Stage 7): `backlogLimit = L·0.040` ≈ 1.46 MB, so the backlog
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

#### Bench and acceptance (Neon, Wi-Fi 5 GHz)

- `youtube -d 30` and `typing -d 20`: every `link` line has `linkMbps ≤ max(40, 1.5 × peak goodputMbps over the last 10 s)`.
  It never reaches 150. youtube stays ≥ 46 uFPS with maxBL ≤ 64 KB and 0 backlog skips.
- `drag -d 20` and `scroll -d 20` (these push 15–45 Mb/s): `linkMbps` is between 0.67× and 1.5× of `goodputMbps`
  on ≥ 80% of lines. When `sampleMbps` is non-null, it is within 30% of the bench's measured goodput (spec 05 §9).
- Throttled (AirDrop Everyone): L falls (bloat or samples) and `backlogLimit` drops below 200 KB within 2 s.
- USB: there is no `link` line (the meter is off).

#### Size, tonight, default

About 60 lines of Swift, plus the Python mirror and 4 vector cases. **Tonight: yes** if DeepSeek starts
early: it is pure code and needs only one Wi-Fi re-bench (≈15 min). Default: on, since link budget is on by default.
If it is not merged, the meter stays pinned at the ceiling. That is no regression against `0d52673`, but L is
meaningless, so do not trust `rung:"link"` or `backlogLimit` on Wi-Fi.

#### Brief for the implementer

> Read docs/research-log.md first and append an entry when done.
> Branch `fix/r4b-linkmeter-applimited` off `night-0607-specs`. Change the Python reference `tools/link_budget.py`
> `LinkMeter` first, exactly as "Corrected algorithm" above, then `tools/gen_region_vectors.py`
> `link_meter_vectors()` (cases above), regenerate, then mirror the change in Swift `LinkBudget.swift`
> `LinkMeter`/`LinkMeterConfig` and `RegionVectorCheck.checkLinkMeter`. Add `goodputMbps` and `capMbps` to
> `Session.emitLinkLine` and `tools/flight/SPEC.md`. Do not touch `Server.swift`'s `waited`, the bloat
> rule, `RungGovernor` or the bucket. Run every command above. Commit with
> `git -c user.name=andresmarpz -c user.email=andresmarpz@users.noreply.github.com commit`. No push.

---


### R4(c): DONE (`aadf699`)

#### (a) Root cause: confirmed, with a correction on the line

The in-session switch paths are correct:
- `applyFront(false)` (:726-733) and `fallBackToQueue` (:757-766) call `FrontBuffer.apply(..., false)`, then `requestRedraw()`.
- That sets `EGL_RENDER_BUFFER=BACK`, which takes effect at the next swap, and sets `FRONT_BUFFER_AUTO_REFRESH=false` (`FrontBuffer.kt:126-150`).

The leak is in **`release()` (`CanvasCompositor.kt:460-494`)**. It calls `deleteGl()` (:483) and `eglDestroySurface` (:485) while the window is still in shared-buffer + auto-refresh mode. It never turns either off, and never swaps so the driver could leave shared-buffer mode.
- Neon's front → queue switch went through a reconnect. The CONFIG change makes `MainActivity:817` call `compositor?.release()` and build a new compositor on the same SurfaceView `Surface`.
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

### (b) Brief (DeepSeek)

Branch `r3-front-scissor` off `night-0607-specs`. **Read docs/research-log.md first and append an entry when done.** Read `docs/specs/02-front-buffer.md` §5.2–§5.4 and §8.

**Files and functions:** only `CanvasCompositor.kt` and `FrontDamage.kt`, plus tests.

1. **`drawAndSwap` (:571).** In front mode, take the damage once, after `advanceFades`, `addUnsettled` and `uploadMask` (:603-611) and before any draw:
   ```kotlin
   val frontRects: List<PixelRect>? = if (offscreen) {
       if (!frontActive || frontCopyMode == "full") listOf(PixelRect(0, 0, canvasW, canvasH))
       else damage.mergedRects()
   } else null
   ```
   - If `frontRects` is empty in front mode, do no offscreen draw and no copy.
     - Still call `eglSwapBuffers` and `afterPresent`, exactly as today when the copy returns early (region ACKs must still fire). In that case call `afterPresent(System.nanoTime()/1000)` directly instead of `submitFence`: there is no GPU work to wait for.
     - Do not set `lastCopyEndNs` for an empty copy, so `deferDraw` does not throttle the next real frame.
   - Otherwise, call `drawBase(canvasFbo, frontRects)`, then `drawStill(frontRects)`, then `copyCanvas(frontRects)`.
   - `damage.clear()` moves out of `copyCanvas` and happens right after `frontRects` is taken. This matters: anything that adds damage during the draw belongs to the next frame.
   - Queue mode (`offscreen == false`) passes `null`. It must behave byte-for-byte as today: no scissor.

2. **`drawBase(target, rects: List<PixelRect>?)` (:1111).**
   - When `rects != null`, enable `GL_SCISSOR_TEST` and loop over the rects. For each rect, set `glScissor(x, canvasH-(y+h), w, h)`, then `glClear`, then draw each region whose rect intersects the scissor. Draw only those regions: call `drawTile`/`drawScaledRegion` with the region's full viewport, and the scissor clips the result.
   - Simpler and equivalent: set the scissor and issue the existing region loop once per rect. Rects are few, and a non-intersecting draw is clipped for free.
   - Call `prepareUpscale` once per frame, before the loop, not per rect. It renders to `fbo` and must run with the scissor disabled: disable the scissor around it, because the scissor applies to every framebuffer bind.
   - Disable the scissor at the end.

3. **`drawStill(rects)` (:1208).** Same scissor loop around the single blended quad.

4. **`copyCanvas(rects)` (:1379).**
   - Take the rects as a parameter instead of reading `damage`.
   - Drop the `full` flag: the caller decides.
   - Keep `glFlush`.

5. **Catmull pass A cache (`prepareUpscale` :1172, `fboReady` :1117).**
   - Add `private var upscaledPts = NONE`.
   - Re-run pass A only when `scaledPts != upscaledPts`, or when the FBO was re-created (`ensureFbo` returned a new one). Otherwise keep `fboReady = true` from the last run.
   - Reset `upscaledPts = NONE` in `deleteFbo`, in `clearStills`/`resetBook` paths if they touch the scaled frame, and whenever `scaledWidth`/`scaledHeight` change.
   - This applies in both modes. It is the only queue-mode change. Keep it as its own commit so it can be reverted alone.

6. **Scissor state hygiene.**
   - Every function that enables `GL_SCISSOR_TEST` disables it before returning.
   - `applyCopies` (:966) and `drawCopyRect` use `glViewport` only. Assert in review that they run with the scissor disabled: they run inside `applyQueuedStills`, before the draw, so they do.

**Edge cases:**
- **First frame after `applyFront(true)`, after `ensureCanvasFbo`, and after `fallBackToQueue`.** All of them add full damage already (:722, :1445, :762). With `!frontActive` the rect is the full canvas, so the first front frame fills the whole FBO and the whole buffer.
- **Rotation / surface resize.** The canvas size is fixed per compositor, and a resize re-creates it. Check that nothing changes `canvasW`/`canvasH` in place.
- **Video layer.** `addUnsettled(mask)` (:607) runs only when `folded != null`. A redraw with `folded == null` on a frame where video latched cannot happen, because video always arrives as a submission. Keep it that way.
  - With full-canvas video (youtube, fullvideo: mask mostly 0), damage ≈ full canvas. The scissor buys nothing there, and front mode costs one extra full-screen copy (~4.5 ms) compared with queue. That is expected. Do not try to fix it in this branch.
- **Fades.** `advanceFades` adds damage per fading block (:1100). It runs before the rects are taken, so fades are covered.
- **Overlays.** These are separate Android views (`Overlays.kt`) above the SurfaceView, not drawn by the compositor. Nothing changes.
- **Mode switch mid-frame.** `applyFront` runs on the same handler thread, so there is no race. `fallBackToQueue` from the fence thread posts to the handler (:780).
- **Tearing / duplication.** A torn copy still mixes only two finished pictures inside one damaged rect, so §5.2 is unchanged. The FBO outside the damage must hold the previous exact picture. It does, provided damage is never cleared without the matching draw. That is why `damage.clear()` sits next to taking the rects, and why an empty-rect frame still clears.
- **`frontCopy=full` debug mode.** The full rect means a full draw and a full copy, the same as today.

**Tests (JVM, `android/app/src/test/.../FrontDamageTest.kt`, `CanvasCompositorTest.kt`):**
- Extract the per-frame decision as a pure function in `FrontDamage.kt`: `internal fun frontDrawRects(damage: FrontDamage, frontActive: Boolean, copyFull: Boolean, canvasW: Int, canvasH: Int): List<PixelRect>`. Test cases:
  - (i) `!frontActive` → one full rect;
  - (ii) `copyFull` → one full rect;
  - (iii) one region rect of 1 block → exactly that 64×64 rect;
  - (iv) no damage → empty list;
  - (v) the call clears the damage, so a second call returns empty;
  - (vi) `addUnsettled` with a mask of all 0 → full-canvas rects.
- A pure `upscaleNeeded(scaledPts, upscaledPts, fboRecreated)` truth-table test.
- The GL calls themselves have no JVM test (no GL in the JVM). Say so in the commit.

**Commands:**
```
cd android/regions-rs && cargo test && cargo clippy --all-targets -- -D warnings
cd android && ./gradlew testDebugUnitTest assembleDebug
python3 tools/frontdup_test.py --self-check
cd engine && swift build -c release && .build/release/sidetab-engine --check-front-buffer
```
Device (Neon), queue then front back to back, USB, 120 Hz, with `frontBuffer` toggled:
- `python3 tools/frontdup_test.py --serial DEVICE_SERIAL --modes queue,damage,full`. This needs a **debug** APK: the selftest hook lives in `android/app/src/debug/.../DebugHooks.kt` and R8 strips it from release.
- `sidetab-bench -w typing -d 30 --crispness`, `-w drag -d 30`, `-w scroll -d 20`, `-w youtube -d 40`. Also read `SidetabStages` `FRONT_GPU`.

**Acceptance (Neon):**

| Workload | Before (front) | Target |
|---|---|---|
| typing `FRONT_GPU` p50/p95 | 11.84/12.03 | ≤ 2/≤ 3 ms |
| typing `glass*` | 28.2/33.6 (queue 24.2/31.8) | p50 ≤ 20, p95 ≤ 28 (spec §8.3 asks queue −8 on p50: ≤ 16.2; record whether it gets there) |
| typing crispness | MAE 0.397% | within ±0.01% of queue; tile-2 duplication 0 |
| drag | uFPS 42.4, 71 skips | uFPS ≥ queue −1 (≥ 43.3), skips ≤ 2× queue, `glass*` p95 ≤ queue 51.6 |
| scroll | uFPS 49.8, 187 skips | uFPS ≥ queue −1 (≥ 55.7), skips ≤ 2× queue, `glass*` p95 ≤ queue 59.2 |
| youtube | 424 skips, `FRONT_GPU` p95 17–23 | allowed to stay ≈ queue +1 copy; `FRONT_GPU` p95 ≤ 8 ms, uFPS ≥ queue −3 |
| frontdup_test | — | PASS in queue and damage |
| queue-mode numbers | — | unchanged within noise (±1 ms), with the pass-A cache commit included |

**Expected bench effect:**
- Typing: FRONT_GPU drops to the upload + one 64 px copy, ~1–2 ms. glass* should land near the SF-bypass estimate: ~12 ms below queue minus the residual GPU time.
- Drag and scroll: damage is the moving window or rows, typically 20–40% of the canvas, so FRONT_GPU should fall to ~4–8 ms.
- Video-heavy: little change.

### (c) Size, tonight, default

- **Size:** ~60–80 lines in `CanvasCompositor.kt`, a ~20-line pure helper, and tests. Medium risk: GL scissor state, and the correctness of the damage invariant.
- **Tonight:** possible but low priority. It needs a debug APK for frontdup plus 4 workloads × 2 modes, about 40 min of device time. Do it only if R1/R2/R4/R5 are done.
- **Default tomorrow: front OFF (no change).** Even a perfect fix tonight would not justify turning it on:
  - spec 02's gate for the default includes run C, 240 fps filming with the user, for tearing;
  - "crisp first" outranks latency.
- **What is lost with it off:** the SF-queue bypass. The estimate is ~8–12 ms of typing glass p50 (queue 24.2 ms). Today's front build is worse than queue anyway, so nothing that works is lost.
- **Separate decision:** the pass-A cache (step 5) is a queue-mode GPU saving and can ship on by default if queue numbers do not move.

