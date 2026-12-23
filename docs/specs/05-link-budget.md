# Spec 05: link-aware region budget

Status: **draft (2026-12-06), ready for implementation.** Branch: `link-budget` off
`regions-fix`. Independent of spec 04 (COPY): COPY makes scroll and drag cheaper, but video and
settles still need this. No wire protocol change.

Rule: **lossless must never cause a backlog.** Every REGION byte is paid from a budget derived
from the measured link. When the budget is short, the change goes video (the H.264 path) and
converges to lossless later, at the rate the link allows.

## 1. Evidence (Neon, Wi-Fi, panel 120 Hz, regions on, `0d52673`)

| Workload | Result | Cause in the flight log (`flight-20261206-172917.jsonl`) |
|---|---|---|
| `youtube` | max glass 2.25 s, 7.6 MB backlog, ~23 unique fps | A settle REGION of **7,385 KB** when the video paused (and 3,929 KB, and many of 745–776 KB). Settles are unbudgeted: `regionSettleTick` packs every due block into one message. |
| `scroll` | 46.8 unique fps | REGION bytes at **64–78 Mb/s** beside video. The 64 KB budget is per update, not per second: ~40 updates/s × up to 64 KB each, plus settles. |
| `drag` | 38.4 unique fps, 78% of frames `r+s0` | Split captures (fixed by `exclusive` on `regions-fix`) plus the same per-second overrun. |
| any | refresh REGION 785 KB–1.5 MB | Whole-canvas refresh, "exempt from the budget" (`sendRegionRefresh`). |
| `video`, `youtube` | video at ~48 Mb/s | The encoder runs at the configured 50 Mbps whatever the link does. |

The app-level backlog limit is `1_500_000` bytes for every path. On USB that is ~10 ms; on a
40 Mb/s Wi-Fi link it is 300 ms of queue before anything skips.

## 2. Overview

```
send completions ─► LinkMeter ──► L (link estimate, bytes/s)
ping RTT ─────────►     │
                        ├─► video target bitrate  = clamp(0.5·L, 6 Mbps, settings)
                        ├─► region rate R         = max(Rmin, 0.85·L − V_1s)
                        │        └─► RegionBucket (tokens, depth D)
                        └─► backlog limit         = max(64 KB, L × 40 ms)

capture REGION : needs tokens ≥ its bytes, else its lossless blocks go video
settle  REGION : chunked; only while tokens ≥ reserve; oldest work first, ≤ maxMessage
refresh        : USB one message (as today); Wi-Fi progressive (video keyframe + settle)
```

On USB (loopback) the meter is off and `R = ∞`, so captures behave as today; only the settle
chunking (§5.2, with a 1 MB cap) and nothing else changes there.

## 3. LinkMeter (pure; Python reference + vectors)

The current module is `core/link_budget.blood`; the snippet below is the original design sketch.

```swift
struct LinkMeterConfig {
    var initialBps: Double = 5_000_000      // 40 Mb/s until measured
    var floorBps: Double = 1_000_000        // 8 Mb/s
    var ceilingBps: Double = 18_750_000     // 150 Mb/s (spec 06 R4b; the 5 GHz probe measured 89)
    var windowUs: Int64 = 250_000
    var minBusyUs: Int64 = 20_000           // a window with less busy time gives no sample
    var alpha: Double = 0.3                 // EWMA weight of a new sample
    var idleGrowthPerSec: Double = 0.10     // no sample for 2 s: grow 10 %/s, up to the goodput cap
    var goodputGain: Double = 1.5           // growth cap = this × the best goodput the stream showed
    var goodputWindows: Int = 40            // ring of windows behind the goodput figure (10 s)
    var bloatRttMs: Double = 40             // RTT above min RTT by this much means a full kernel buffer
    var bloatFactor: Double = 0.85
}
final class LinkMeter {
    init(config: LinkMeterConfig)
    private(set) var bps: Double
    /// A send completed. `waited` is true when the message was queued behind at least one other
    /// message still in flight (app backlog > 0 at its send start).
    func onSendDone(bytes: Int, startUs: Int64, doneUs: Int64, waited: Bool)
    func onRtt(ms: Double, nowUs: Int64)
    func tick(nowUs: Int64)                 // closes windows, applies idle growth
}
```

Semantics:

- `NWConnection` completes `.contentProcessed` when the kernel accepts the data. While the
  kernel buffer has room, completions are instant and say nothing about the link. A message
  that **waited** behind another completes when the kernel freed room, so its completions are
  paced by the link. Only waited messages count.
- Per window: `bytes += b` and `busyUs += doneUs − max(startUs, prevDoneUs)` for each waited
  completion (`prevDoneUs` = the previous completion of any message). At window end: if
  `busyUs ≥ minBusyUs`, `sample = bytes · 1e6 / busyUs`, `bps = clamp(α·sample + (1−α)·bps)`.
  Then reset `bytes`, `busyUs`.
- **Idle growth:** if no sample for ≥ 2 s, each `tick` multiplies `bps` by
  `1 + idleGrowthPerSec · dt`. The link may have improved and an idle link gives no evidence.
- **Goodput cap (spec 06 §R4(b)):** every completion adds its bytes to `allBytes`, waited or
  not. At each window close, push `allBytes` into a ring of the last `goodputWindows` windows and
  reset it. `goodput1s` is the last four windows over their span; `peakGoodput` is its maximum
  over the ring; `cap = max(initialBps, goodputGain · peakGoodput)`. A window with no waited
  sample is app-limited (we are slow because the tablet paces us, not because the link is free):
  if `bps > cap`, set `bps = cap`, else grow, but never above `cap`. A window that gave a waited
  sample is real evidence, is not capped, and may sit above `cap`.
- **Bloat:** keep `minRtt` (minimum over the last 10 s) and the median of the last 1 s of
  RTTs. If `median − minRtt > bloatRttMs`, multiply `bps` by `bloatFactor`, at most once per
  500 ms. This catches a kernel buffer full of our bytes that the app queue does not show.
  RTT comes from the existing ping (`latestRttMs`); if pings are slower than 4/s while
  streaming, raise them to 4/s on Wi-Fi.
- Clamp to `[floorBps, ceilingBps]` after every change.

`engine/client.blood`: the send path reports `(bytes, startUs, doneUs, waited)` for every
message (including video and control), where `waited = pendingBytesBefore > 0` measured before
`addBacklog`. `engine/session_link.blood` owns the meter and calls `tick` from the settle
timer (25 ms).

## 4. Budgets derived from L

Recomputed every 250 ms (on the window close) on Wi-Fi:

| Quantity | Formula | Notes |
|---|---|---|
| `videoTargetBps` | `clamp(0.5 · L · 8, 6e6, settings.bitrateMbps · 1e6)` | Applied when it differs from the current target by ≥ 15 %, at most once per second (§6). |
| `V_1s` | video bytes completed in the last second | measured, not the target |
| `R` | `max(Rmin, 0.85 · L − V_1s)` bytes/s, `Rmin = 500_000` (4 Mb/s) | region refill rate |
| `D` | Wi-Fi `128 KB`; USB n/a | bucket depth and `maxMessage` |
| `reserve` | `32 KB` | settles leave this for the next capture |
| `backlogLimit` | `max(64 KB, L × 0.040)` bytes | replaces `1_500_000` on Wi-Fi in every skip check (region, scaled, native, tiles) |

USB keeps `backlogLimit = 1_500_000`, no bucket, and the encoder bitrate from settings.

### 4.1 RegionBucket (pure)

```swift
struct RegionBucket {
    var depth: Int
    private(set) var tokens: Double         // starts full
    mutating func refill(nowUs: Int64, rateBps: Double)   // tokens = min(depth, tokens + rate·dt)
    func canAfford(_ bytes: Int) -> Bool    // tokens >= bytes
    mutating func spend(_ bytes: Int)       // tokens -= bytes (may go negative)
}
```

## 5. Session changes

### 5.1 Capture REGIONs (`handleRegionFrame`)

After `planner.decide`, before queueing the REGION:

- Compute the REGION's `compBytes` (already known). If `!bucket.canAfford(compBytes)` or
  `compBytes > maxMessage`: move **all** of `decision.lossless` into `decision.video` (with
  `exclusive`, the capture becomes all video), count `overflow += 1`, `overflowBytes +=
  compBytes`. No REGION is queued.
- Else queue it and `bucket.spend(compBytes)`.
- The existing per-update `budgetBytes` stays as a planner input (it decides hot/cold).

A capture that overflowed is not lost: its blocks are video-owned, so the settle path (§5.2)
sends them lossless when they stop changing and the budget allows.

### 5.2 Settle REGIONs (`regionSettleTick`, both transports)

Today one tick sends every due block. New:

1. `due = planner.settleDue(now)`; return if empty, or if (Wi-Fi) `bucket.tokens < reserve +
   minSettleBytes` (`minSettleBytes = 8 KB`).
2. `n = clamp(floor((tokens − reserve) / estBytesPerBlock), 1, maxSettleBlocks)` on Wi-Fi;
   on USB `n = floor(1 MB / estBytesPerBlock)`. `maxSettleBlocks = 256`.
   `estBytesPerBlock`: EWMA (α 0.25) of `compBytes / blocks` over past settle and refresh
   REGIONs; initial 6 KB.
3. Pick the first `n` due blocks in row-major order (`settlePick(due, n)`), pack, compress.
4. If `compBytes > maxMessage` and more than one block was picked: halve `n`, re-pick
   (keep the first half), and re-pack once. Then send whatever the second attempt gives.
5. Queue, `bucket.spend(compBytes)`, `planner.commit(lossless: picked, video: empty)`. The
   other due blocks stay video-owned and due; the next tick (25 ms) continues.

`settlePick` is pure and in the vectors. Row-major keeps rects merged and makes the
sharpening sweep down the area, which reads better than random order.

Settles respect `tabletBehind(.region)` and `pendingSets.count >= 3` as today, and the new
`backlogLimit`.

### 5.3 Refresh

- **USB:** unchanged, one whole-canvas REGION with flags bit 0.
- **Wi-Fi: progressive refresh.** When `needsRegionRefresh` is handled:
  1. Submit the current buffer to the video path as a keyframe with `explicitDirty = all
     blocks` and `explicitPts = P` (the path `handleScaledFrame` already takes for V; add a
     `forceKeyframe: Bool = false` parameter that reaches `encoder.encode`). It bypasses the
     video pacer and the `pendingSets` skip, not `tabletBehind`. If the submission is refused,
     keep `needsRegionRefresh` and retry next tick.
  2. `planner.commit(lossless: empty, video: all)` and `planner.touch(all, nowUs: now)` (new:
     sets `lastChangeUs`), so every block is video-owned and becomes due after `settleUs`.
  3. `gpu.commitReference(all)` from the current surface (the reference must equal what the
     settle will send; settle packs from `lastBuffer` at its own time anyway, and `packAndCommit`
     re-commits).
  4. `needsRegionRefresh = false`. Settle (§5.2) converges the canvas to lossless within the
     budget.
- The tablet needs no change: a video frame with DIRTY on every block clears every still
  whose `stillPts < P` (StillBook rule), and later settle REGIONs (pts > P) apply on top.
- A refresh requested because the tablet reported a region error works the same way.

### 5.4 Video bitrate (Wi-Fi)

`Encoder.setTargetBitrate(_ bps: Int)`: updates `normalBitrate` and `highQualityBitrate`
(same ratio as today) and sets `kVTCompressionPropertyKey_AverageBitRate` and
`kVTCompressionPropertyKey_DataRateLimits` (`[bps / 8 · 1.5, 1 s]`) on the live session. No
keyframe. Called from §4 on Wi-Fi when the target changes. A configure that changes
`bitrateMbps` resets the target to `min(settings, current target)`.

### 5.5 Video rung on Wi-Fi (Neon blocker 2)

Today the region video path always uses rung 0 (`Session.regionVideoRung = 0`, 1632×1088),
with `MotionPolicy` off. On Wi-Fi that pins video at s0 whatever the link does (Neon: `scroll`
39.5 Mbps at s0, 46.8 uFPS). New, Wi-Fi only (USB keeps rung 0):

- `regionRung` starts at 0. Target from the link: rung 0 if `videoTargetBps ≥ 20 Mb/s`,
  rung 1 if `≥ 12 Mb/s`, else the last rung (s2).
- **Down** at once (to the target, or one rung if the target did not change) when, over the
  last 500 ms, `tabletBehind` + `backlog` skips of video exceed 10, or `blBytes` stayed above
  `backlogLimit`.
- **Up** one rung only after 3 s with the target above the current rung and no skip of
  those kinds.
- A rung change is one IDR (~35 ms, no decoder reconfigure; hybrid B2 note 4). Log
  `{"t":"rung","tsUs":…,"rung":r,"why":"link"|"skips"|"backlog"|"up"}`.
- Pure `RungGovernor` (`core/link_budget.blood`, Python reference + `rung[]` vectors, Blood), same pattern as §3.

### 5.6 Settings and kill switch

- Env `SIDETAB_LINK_BUDGET=0` and `--no-link-budget` turn §3–§5.5 off (today's behaviour,
  except `exclusive`). Default on for Wi-Fi after the bench; ship it on, since the Wi-Fi
  numbers today are a regression against regions-off.
- No app setting.

## 6. Telemetry

- New line every 1 s while streaming on Wi-Fi:
  `{"t":"link","tsUs":…,"linkMbps":…,"sampleMbps":…|null,"rttMs":…,"minRttMs":…,
  "videoMbps":…,"regionMbps":…,"rateMbps":…,"tokens":…,"encMbps":…,"backlogLimit":…,
  "overflow":n,"overflowBytes":b,"settleBlocks":k}` (counts since the previous line).
- `region` line: `"why":"capture"|"settle"|"refresh"|"refreshP"`.
- `tools/flight/flight summary`: link section (L p10/p50, overflow per minute, max
  `blBytes`, settle convergence time = from the last change of a video-owned block to its
  settle). Update `tools/flight/SPEC.md`.

## 7. Interactions

- **`exclusive` (regions-fix):** overflow moves the whole capture to video, so overflow can
  never split a capture.
- **COPY (spec 04):** a REGION with copies pays its full bytes (copies are ~12 B each). On
  overflow, or when `exclusive` sends the capture to video, no REGION goes out: copied
  segments' blocks join V (the reference already moved to the current content for them, and
  V shows the current content). If V's submission then fails, `invalidate(blocks: V ∪
  copied)`.
- **Adaptive capture (spec 03):** unchanged. An overflow capture counts as motion (`video`
  non-empty), which is what it is on Wi-Fi.
- **Tile path / hybrid:** the backlog limit applies; nothing else changes. Degrading to the
  tile path is not needed: overflow to the H.264 frame is the degrade.

## 8. Python reference and vectors

`tools/link_budget.py`: `LinkMeter`, `RegionBucket`, `region_rate`, `video_target_bps`,
`backlog_limit`, `settle_pick`, `settle_count`. `tools/gen_region_vectors.py` emits:

- `linkMeter[]`: scripts of `onSendDone` / `onRtt` / `tick` with expected `bps` after each.
  Cover: instant (not waited) completions give no sample; a busy window gives the sample;
  < 20 ms busy gives none; idle growth after 2 s; bloat cut once per 500 ms; floor and
  ceiling.
- `bucket[]`: refill, cap at depth, negative after spend, canAfford.
- `settle[]`: `settle_count` (tokens, reserve, est, transport) and `settle_pick` (due mask, n)
  → picked indices.
- `budget[]`: `region_rate`, `video_target_bps`, `backlog_limit` rows.

`core/link_budget.blood` implements the same; `core/link_budget_tests.blood` runs the new sections.

## 9. Acceptance (bench after the tablet is handed back)

Wi-Fi (same network and tablet position as Neon's run), panel 120 Hz, regions on with link
budget vs regions on without (`SIDETAB_LINK_BUDGET=0`) vs regions off, back to back:

- `-w youtube -d 40`: max glass ≤ 300 ms; max `blBytes` ≤ `backlogLimit + 128 KB`; unique
  fps ≥ regions-off − 2.
- `-w scroll -d 20` and `-w drag -d 30`: unique fps ≥ regions-off − 2; zero split captures.
- `-w video -d 30`, `-w fullvideo -d 30`: unique fps ≥ regions-off − 2; settle after the
  video stops converges in ≤ `bytes / R + 0.5 s` with zero `backlog` skips.
- `-w typing -d 30 --crispness`: glass p50 ≤ regions-off; ≥ 90 % `rep r`.
- `soak` 10 min: no `blBytes` above `backlogLimit + 128 KB`; `link` L stays within
  [floor, ceiling] and tracks the bench's measured goodput within 30 %.

USB, back to back with and without: every workload within ±1 ms glass p50 and ±1 fps
(only settle chunking changes there).

## 10. Tests

- Vectors as §8; `blood test core/link_budget_tests.blood --release`.
- `python3 tools/gen_region_vectors.py --check`.
- Encoder target tests in `engine/session_tests.blood` (`target_pair` clamps and high ratio).

## 11. Open questions

- `NWConnection` exposes no `SO_SNDBUF` or `TCP_NOTSENT_LOWAT`. If the bloat signal (§3)
  proves too slow on the bench, move the Wi-Fi socket to a BSD socket with
  `TCP_NOTSENT_LOWAT = 128 KB`, so the app queue sees the backlog directly.
- If 0.5·L for video is too conservative on a good link (video quality drops visibly), make
  the split adaptive (video gets what regions do not use). Decide from the bench.
