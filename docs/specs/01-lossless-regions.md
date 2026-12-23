# Spec 01: lossless region path for UI ("regions")

Status: stage 1A landed on branch `regions` and measured on the tablet (2026-12-06,
`research/results/stage1a-device.md`): it beats regions-off on every workload once the hot-area
cap (`hotBlocksMax`, below) was added. Was: ready for implementation. Owner of the design: architecture review
([architecture-review.md](../architecture-review.md), §2.1–2.2, recommendation 1).
Implementer: DeepSeek, one stage per branch, in the order of §10.

## 1. Goal and non-goals

**Goal.** UI changes (typing, hovers, menus, drags of small things, text scrolls) reach the
tablet as exact pixels, with no hardware decoder in the path:

- **Mac:** Metal finds the exact changed 64 px blocks against what the tablet holds; they are
  packed as RGB24, compressed with zstd-1 and sent as one new message, REGION.
- **Tablet:** the Blood native library (`android/regions`) decompresses into RGBA; the compositor uploads with
  `glTexSubImage2D` into the canvas texture it already has (the still texture) and marks those
  blocks as owned by the region layer.
- **Video-like regions:** they keep going through the existing scaled H.264 stream, which
  shows through wherever the region layer does not own a block.
- **Crisp-first defaults:** when regions are active there are no STILLs, no still tracker, no
  settle sets, no idle-refresh keyframes and no native tiles. The region layer *is* the exact
  picture.

**Measured basis** (`research/results/region-encode-m5.md`, flight data):

- A keystroke is ~0.4 KB zstd-1; a hover ~4 KB; a full text-page scroll ~225 KB.
- Encode takes 0.01–1.8 ms on the M5; Metal diff 0.45–0.96 ms.
- Hardware decode costs a flat 8.5 ms per frame on the tablet, whatever the frame size.

**Non-goals in this spec:**

- scroll COPY operations (stage 1C below, a separate message);
- the front buffer (spec 02);
- 120 Hz (spec 03);
- removing the classic or hybrid code (it stays for old peers and when regions are off).

## 2. Negotiation (old peers keep the current path)

### HELLO (tablet → host), new optional key

```json
"regions":{"codecs":["zstd","lz4","raw"],"maxRawBytes":11520000}
```

The tablet sends it only when all of these hold:

1. it sends `hybrid` (the CanvasCompositor path);
2. `RegionCodec.available` (the native library loaded);
3. the pref `regionsDisabled` is false;
4. the debug extra `--ez regions false` is absent.

Fields:

- `codecs`: the codecs it decodes, in preference order. Values: `"zstd"`, `"lz4"`, `"raw"`.
- `maxRawBytes`: `canvasW * canvasH * 3`.

### CONFIG (host → tablet), new optional key

Sent only when the host runs regions:

```json
"regions":{"codec":"zstd"}
```

The host runs regions for a session iff **all** of these hold:

- HELLO has `regions` with at least one known codec;
- a hybrid plan exists (`hello.hybridPlan(...)` non-nil, at least one rung);
- `settings.lossless == true`;
- `settings.regions == true` (new setting, default true);
- `MTLCreateSystemDefaultDevice()` is non-nil;
- the engine option `--no-regions` is absent.

Codec choice: the first entry of the tablet's list among those the host implements. Both sides
implement all three. `raw` exists for tests and the probe.

When regions run:

- CONFIG `hybrid.native` is **false**. `tilesX`/`tilesY` are 1. No TILE or FRAME is ever sent.
- The `hybrid.scaled` list is unchanged.
- `acks` is true.

A tablet that gets CONFIG with `regions` it did not offer, or with a codec it did not list,
closes the connection, like any other CONFIG validation failure.

### Old peers

- The Windows engine ignores HELLO `regions` (unknown keys are ignored). It keeps the hybrid
  path, unchanged. Its port is stage 1W (§9).
- An old tablet never sends `regions`, so the Mac runs today's hybrid/classic path.

## 3. Wire format

### 3.1 REGION `0x8E` (host → tablet)

```
u64 ptsMicros          same clock and monotonic sequence as video pts
u8  flags              bit 0 = refresh (every block of the canvas is in this message)
                       bits 1-7 = 0 (receivers ignore unknown bits)
u8  codec              0 = raw, 1 = zstd, 2 = lz4 (LZ4 block format, no frame header)
u16 rectCount          1..2048
rectCount x { u16 x, u16 y, u16 w, u16 h }
u16 chunkCount         1..64
chunkCount x { u32 rawLen, u32 compLen }
u8[] data              the chunks' compressed bytes, concatenated in order
```

Header size: `12 + 8*rectCount + 2 + 8*chunkCount`.

**Rects:**

- Block-aligned exactly as STILL/DIRTY are (`Protocol.BLOCK` = 64): `x % 64 == 0`,
  `y % 64 == 0`.
- `w % 64 == 0` unless `x + w == canvasW`; `h % 64 == 0` unless `y + h == canvasH`.
- Inside the canvas, `w,h >= 1`, pairwise non-overlapping. Receivers check overlap with a
  per-block bitmap: mark each rect's blocks, and reject if a block is already marked.
- Order is free: it only defines the pixel order below. Hosts emit each group's rects in
  `mergedRects` order (§4.5 step 6).

**Pixels:**

- The concatenation of all chunks' decompressed bytes is the pixels of every rect in order.
- Each rect is row-major, top row first, 3 bytes per pixel, **R, G, B** (sRGB, the same pixels a
  BGRA SCK capture holds, alpha dropped).
- `Σ rawLen == Σ w*h*3`.

**Chunks:**

- Each chunk is independent:
  - zstd: one complete zstd frame, decompressing to exactly `rawLen` bytes;
  - lz4: one LZ4 block;
  - raw: `compLen == rawLen`.
- Chunk boundaries are arbitrary byte offsets in the raw stream; they need not fall on pixel or
  row boundaries.
- Hosts cut chunks at 262,144 raw bytes (the last one shorter). Receivers accept any
  `rawLen <= 1,048,576`.
- `Σ compLen == data.length`.

**Limits:**

- Receivers reject (log `ignored REGION: <reason>`, request a refresh per §3.3, keep the
  connection) any message whose header is short or inconsistent, whose rects fail the rules
  above, or whose `Σ rawLen > maxRawBytes`.
- A chunk that fails to decompress, or decompresses to a length other than `rawLen`, is
  rejected the same way.

**Ordering:**

- REGION, SCALED_FRAME and DIRTY share one ordered queue on the host. Pts are strictly
  increasing across REGION and SCALED_FRAME.
- When one capture produces both a REGION and a video frame, the REGION carries pts P and the
  video frame `P + 1`. Its DIRTY carries `P + 1` too.

**No DIRTY precedes a REGION.** A REGION *settles* its blocks: it is a still applied
immediately and in order. DIRTY keeps its meaning for video frames.

### 3.2 PRESENTED_ACK `0x0A` for REGION

After the swap that first shows a REGION, the tablet sends the 16-byte hybrid ACK:

- `ptsMicros` = the REGION pts;
- `tabletUs` = swap − first byte received;
- `decodeUs` = decompress + RGBA expand time.

The host counts unacknowledged REGIONs with scaled frames toward `maxUnackedSingle` (3).

PRESENTED `0x09` telemetry: new `flags` bit 6 = region update. `tilesExpected` = 1,
`decodeUs` as above, `presentHoldUs` = upload + draw until swap.

### 3.3 Refresh request

KEYFRAME_REQUEST `0x05` gets a new target bit: **bit 2 = regions**. The host answers with a full
refresh REGION (flags bit 0) built from the latest capture. The 0.4 s cooldown applies per
target.

The tablet sends it:

- after rejecting a REGION;
- after the RGBA buffer pool fails to allocate.

An empty payload still means bits 0|1 only (old meaning); it does not request a region refresh.

### 3.4 Control protocol and settings

- `configure` gets `"regions": bool` (default true). A change rebuilds the pipeline, like
  `dynamicResolution`.
- Engine option `--no-regions` forces it off for the run.
- Desktop app (`app/settings.blood`): persisted `regions: bool`, default true, sent in every
  `configure`. In the Advanced disclosure (`app/view_settings.blood`) add a toggle "Exact UI updates"
  next to the existing quality controls; off sends `regions:false`. Add a settings migration
  test: a missing key means true.

Defaults stay crisp-first. With `regions` on, the effective behaviour is:

- `lossless` true;
- `idleRefresh` ignored (no idle keyframes);
- stills disabled;
- `dynamicResolution` forced on for the session (the video path needs a rung). If the user
  turned `dynamicResolution` off, regions do not run, and the log says why.

Document all of this in `docs/protocol.md` (new section "Lossless regions", the message
tables, KEYFRAME_REQUEST bit 2, PRESENTED bit 6, configure field) in the same change as
stage 1A.

## 4. Host engine (Blood)

The Swift snippets below record the original design. The current implementation is in Blood:

### 4.1 Files

| File | What it holds |
|---|---|
| `core/region_codec.blood`, `core/region_decode.blood` | REGION encode/parse and the shared decoder (zstd in Blood's `std.compress.zstd`, LZ4 block codec in core). |
| `core/region_planner.blood` | Pure classifier state machine (§4.4). |
| `core/region_copy.blood`, `core/region_copy_detect.blood` | COPY helpers and detection (§5.4). |
| `core/block_mask.blood`, `core/tiles.blood` | Block masks, merged rectangles and tile geometry. |
| `engine/region_gpu.blood` | Reference invalidation, pack/commit and copy detection over the GPU bindings (§4.3). |
| `engine/native/mac/regions.m`, `engine/native/win/regions.cpp` | Metal and D3D11 kernels for diff, pack, shift mismatch, hashes and reference copies. |
| `engine/session_regions.blood` | Session integration (§4.5), region refresh, settle and rate control. |
| `engine/session_link.blood`, `core/link_budget.blood` | Region budget, settle chunking and telemetry. |
| `engine/native/mac/capture.m`, `engine/native/win/capture.cpp` | BGRA capture for regions. |
| `engine/native/mac/frame.m`, `engine/native/win/frame.cpp`, `core/color.blood` | Frame storage, scaling and colour conversion. |
| `engine/server.blood`, `engine/client.blood` | REGION message type and ordered sends. |
| `engine/main.blood`, `core/settings.blood`, `core/control.blood` | `--no-regions`, `--no-region-copy`, `configure` fields. |
| `engine/session_link.blood`, `core/telemetry.blood`, `engine/telemetry_socket.blood` | The `region` telemetry line (§4.6). |
| `core/*_tests.blood`, `engine/session_regions_tests.blood` | Shared vectors, planner/decoder checks and the end-to-end region path (§8). |

### 4.2 Capture

When regions run:

- `Capture(pixelFormat: .bgra)`, at the canvas size (`hello.widthPx x hello.heightPx`).
- `showsCursor` as today: off when the client draws the cursor.
- `minimumFrameInterval` unchanged.

The BGRA `CVPixelBuffer` is IOSurface-backed (`CVPixelBufferGetIOSurface` non-nil). If it
isn't, log once and fall back to the hybrid path at the next pipeline rebuild (set a session
flag `regionsUnavailable`).

### 4.3 RegionGPU (Metal)

```swift
final class RegionGPU {
    init?(width: Int, height: Int)           // nil if no Metal device or pipeline creation fails
    /// 64 px blocks that differ between `surface` and the reference. Synchronous (commit + wait).
    func changedBlocks(_ surface: IOSurface) -> BlockMask
    /// Packs `rects` of `surface` as RGB24 into the staging buffer, in order, and copies the
    /// same rects plus `alsoCommit` from `surface` into the reference. Synchronous.
    /// Returns a view of the staging buffer valid until the next call.
    func packAndCommit(_ surface: IOSurface, rects: [BlockRect], alsoCommit: [BlockRect]) -> UnsafeRawBufferPointer
    /// Copies `rects` of `surface` into the reference without packing (video-path blocks).
    func commit(_ surface: IOSurface, rects: [BlockRect])
    /// Marks every block changed until the next packAndCommit of the whole canvas.
    func invalidateReference()
    /// ORs `blocks` into a "force dirty" mask returned (and cleared) by the next changedBlocks.
    /// Used when a block was committed to the reference but its video frame was not submitted.
    func invalidate(blocks: BlockMask)
}
```

**Textures:**

- The SCK surface is wrapped as `MTLTexture(.r32Uint, shaderRead)`, made with
  `makeTexture(descriptor:iosurface:plane:0)`. Cache them by `IOSurfaceGetID` in a dictionary
  of at most 16 entries, evicting the oldest; SCK reuses a small pool.
- The reference is a private `.r32Uint` texture of the canvas size, created with
  `MTLTextureUsageShaderRead` only. A `ShaderWrite` reference made every read slower; the
  reference is updated by blits in `packAndCommit` or `commit`, never by the diff kernel.
- The staging buffer is `MTLBuffer(length: w*h*3, .storageModeShared)`.

**Diff kernel:**

- One thread per pixel, threadgroup 32×8. Both textures are read-only. A warp vote
  (`simd_any`) lets one thread per changed warp (lane 0) set its bit, instead of one atomic
  per changed pixel. The segment diff sets one bit per (pixel row, 64 px block column); the
  block diff sets one bit per 64 px block.
- `blocksX = ceil(w/64)`, `blocksY = ceil(h/64)`. The flags buffer is shared and zeroed with a
  blit fill in the same command buffer.
- The result converts to `BlockMask` (`core/block_mask.blood`, the same 64 px grid
  that STILL/DIRTY use).
- After `invalidateReference()`, `changedBlocks` returns all blocks without dispatching.

**Pack kernel:**

- One dispatch per rect, with grid = `rect.w x rect.h`. Pixel `v` (little-endian BGRA in a
  uint):

  ```
  staging[off + 3*i + 0] = (v >> 16) & 0xff   // R
  staging[off + 3*i + 1] = (v >>  8) & 0xff   // G
  staging[off + 3*i + 2] =  v        & 0xff   // B
  ```

  with `i = row*rect.w + col` and `off` = Σ previous rects' `w*h*3`.
- The reference copy is a blit `copy(from: srcTexture, sourceOrigin, sourceSize, to: reference,
  destinationOrigin)` per rect, in the same command buffer, after the pack.

**Timing:** each call measures commit→completed time for telemetry. Target: `changedBlocks`
≤ 1.5 ms p95, `packAndCommit` ≤ 1 ms p95 for under 0.5 Mpx.

**Correctness rule.** The reference must equal what the tablet will show once everything queued
is presented:

- a block is committed only when its REGION or video frame was *queued for sending*;
- when a capture is skipped (pacer or backlog), nothing is committed, so the next diff still
  sees those changes.

### 4.4 RegionPlanner (pure; shared semantics with the Windows port)

```swift
struct RegionPlannerConfig {
    var hotMin = 5                  // changes within the last 8 processed frames that make a block hot
    var settleUs: Int64             // 100_000 USB, 200_000 Wi-Fi
    var budgetBytes: Int            // 262_144 USB, 65_536 Wi-Fi (compressed bytes per update)
    var videoBytesPerBlock = 2048   // a hot group compressing worse than this is video-like
    var hotBlocksMax: Int?          // 40% of the canvas's blocks; a larger hot set is video (tablet cost)
}
enum Owner { case region, video }
final class RegionPlanner {
    init(blocksX: Int, blocksY: Int, config: RegionPlannerConfig)
    /// Call once per processed capture with its changed blocks D.
    /// Returns D split into sticky (owner == video), hotNew (popcount(history) >= hotMin and
    /// owner == region) and cold (the rest).
    func observe(_ changed: BlockMask, nowUs: Int64) -> (sticky: BlockMask, hotNew: BlockMask, cold: BlockMask)
    /// Final split, given the compressed sizes of hotNew and cold measured by the caller.
    func decide(sticky: BlockMask, hotNew: BlockMask, hotNewBytes: Int, cold: BlockMask, coldBytes: Int)
        -> (lossless: BlockMask, video: BlockMask)
    /// After the caller queued them.
    func commit(lossless: BlockMask, video: BlockMask)
    /// Video-owned blocks unchanged for settleUs. The caller sends them lossless, then commit(lossless:).
    func settleDue(nowUs: Int64) -> BlockMask
    func reset()                    // every block owner = region, history 0
}
```

**Per-block state:**

- `history: UInt8`, a bit per processed frame; bit 0 is the newest;
- `owner`, initially region;
- `lastChangeUs`.

**`observe`** shifts every block's history: `history = (history << 1) | (changed ? 1 : 0)`.
For changed blocks it sets `lastChangeUs = nowUs`.

**`decide`:**

```
hotIsVideo = hotNew nonEmpty && (hotNewBytes > videoBytesPerBlock * count(hotNew)
                                 || count(hotNew) > hotBlocksMax)
video    = sticky ∪ (hotIsVideo ? hotNew : ∅)
lossless = cold ∪ (hotIsVideo ? ∅ : hotNew)
if bytes(lossless) > budgetBytes { video = video ∪ lossless; lossless = ∅ }
if exclusive && video nonEmpty { video = video ∪ lossless; lossless = ∅ }   // one capture, one path
```

where `bytes(lossless) = coldBytes + (hotIsVideo ? 0 : hotNewBytes)`.

`hotBlocksMax` bounds the tablet's work, not the wire's. Full-screen video packs to about
30 B/block, so neither byte test fires. Lossless, though, it costs the Adreno 613 a full-canvas
decode (about 8 ms) plus an upload (about 9 ms) per frame, and capped it at 33 fps. A window
drag is hot on about 25% of the blocks; full-screen video on about 95%.

`exclusive` (true in the session): a capture never goes out on both paths. The tablet applies a
REGION at its next draw but shows a video frame only after decode (8–13 ms, more when it is
behind), so a REGION (pts P) and the video frame (P + 1) cut from the same capture put blocks of
capture N next to video of capture N − 2. Neon saw exactly that in `fullvideo` (a 64 px
checkerboard of frames #608 and #610); the flight log had 5,936 captures with both
`blocksL > 0` and `blocksV > 0`. Settle REGIONs are unaffected (their blocks are quiet for
`settleUs`, so their content is the same in every recent frame), and the tablet's StillBook
already keeps a still whose pts is newer than a later-presented DIRTY.

`stickyMin` (16 in the session): in `observe`, a capture with fewer than `stickyMin` changed
blocks owned by video sets `sticky = ∅` and classifies those blocks as hot or cold like any
region-owned block. `exclusive` plus sticky is otherwise a latch: a block that never stays quiet
for `settleUs` (a spinner, a caret, a clock) stays video after the change that put it there, and
`exclusive` then takes every other change of every capture to video with it. The user's flight
logs (2026-12-06, about an hour of real use) show ~50 video frames/s throughout and every REGION a
settle. A large sticky set (window video, a drag in progress) keeps its video ownership.
`tools/region_latch_sim.py --check`: typing lossless 0/67 → 66/67, video captures 600/600 → 1/600;
window and full-screen video unchanged.

**`commit`:** owner = region for lossless, video for video.

**`settleDue`:** blocks with owner == video and `nowUs - lastChangeUs >= settleUs`.

Rect merging uses the `BlockMask → [BlockRect]` merge from `core/block_mask.blood` (horizontal
runs merged across rows). No sorting is needed (§3.1).

### 4.5 Session integration

Add `private var regionsActive = false`, `regionGPU`, `regionPlanner`, and a serial
`regionEncodeQueue` (QoS userInteractive).

**`startPipeline`:**

1. Decide `regionsActive` per §2. When active, force the hybrid plan's `native = nil`, so no
   cutter, tile encoders, ContentProbe or MotionPolicy are created.
2. Create `RegionGPU` (failure → regions off for this session, with a log line).
   `regionPlanner = RegionPlanner(blocksX, blocksY, config(for: transport))`.
3. Do **not** call `startStillTimer()`. Do not create the settle timer or idle refresh; keep the
   `StillTracker` instance only for its mask helpers. Start a **region settle timer**: 25 ms,
   on the session queue, calling `regionSettleTick()`.
4. `sendConfig()` includes `"regions":{"codec":…}` (extend `hybridConfigObject`).
5. `startCapture` passes `.bgra`. `regionGPU.invalidateReference()`,
   `regionPlanner.reset()`, `needsRegionRefresh = true`.
6. The video prime: after CONFIG, prime `regionVideoRung` once (the existing `primeScaled`),
   with `needsPrime = true` even though `hasNative` is false.

**Video rung:** `regionVideoRung = 0` (the largest rung, 1632×1088 on the TCL): video-like
regions get the best quality that fits one decoder. A constant in `Session`, with a comment
citing decode 10.8 ms (s0) vs 8.5 ms (s2).

**`drainLatestFrame`:** when `regionsActive`, call `handleRegionFrame(frame)` and return. The
policy path is unused.

**`handleRegionFrame(frame)`**, on the session queue:

1. Keep `lastBuffer`, `lastPTS`, `lastCapUs` and `lastScPtsUs` as today.
2. If `tabletBehind(.region)`, `pendingSets.count >= 3` or `backlog().bytes > 1_500_000`: skip
   (count it; telemetry `skip reason`), commit nothing, mark the capture as skipped, return.
   The next free slot (ack, finished send, or the 25 ms settle tick) diffs the newest capture once
   no newer one has come for 1.5 frame intervals, so a screen that then stays still is not left
   stale, and a moving screen keeps the slot for its next capture.
3. `D = needsRegionRefresh ? all : regionGPU.changedBlocks(surface)`. If D is empty, return.
4. If `needsRegionRefresh`: build a refresh REGION of the whole canvas (§4.5.1). Then
   `regionPlanner.commit(lossless: all, video: ∅)`, `needsRegionRefresh = false`, return.
5. `(sticky, hotNew, cold) = regionPlanner.observe(D, now)`.
6. Pack `hotNew` and `cold` as two groups in one `packAndCommit`. The reference is updated for
   **all of D** via `alsoCommit`, because whichever path carries a block, its change is on its
   way.
   - Compress each group separately (chunks per group; group A's chunks first) on
     `regionEncodeQueue`. Wait for the result synchronously: zstd-1 measured ≤ 2 ms on the
     worst page scroll, and the session queue must not reorder.
   - Get `hotNewBytes` and `coldBytes`.

   *Exception:* when `hotNew` is empty, pack only `cold`.
7. `(L, V) = regionPlanner.decide(…)`.
8. If L is non-empty: append a `PendingSet(kind: .region, pts: P, payload: REGION bytes for the
   L rects)`.
   - By construction, L is `hotNew ∪ cold`, `cold` or ∅. The payload is therefore the
     concatenation of the already-compressed groups it contains (rects: hotNew's then cold's;
     chunks in the same order).
   - Never recompress. Chunks never span groups: each group is cut into its own chunks.
9. If V is non-empty: submit a scaled frame of rung `regionVideoRung` from this buffer, with
   pts `P + 1` and `dirtyBlocks = V` (pass the mask directly; do not use
   `recordDirtyBlocks`/`pendingDirtyBlocks` when regions are active).
   - Refactor `handleScaledFrame` to return `Bool` (submitted or not). If it returns false,
     undo the reference for V with `regionGPU.invalidate(blocks: V)`. That needs a small
     addition: a per-block "force dirty" bitmask OR-ed into the next `changedBlocks` result.
     Then V's change is re-sent next frame.
10. `regionPlanner.commit(lossless: L, video: V)`, also when the submit failed.
11. Call `flushReadySets()`.

**Current host path (Blood, 2026-12-23):**

- A video frame the encoder or scaler drops: REGIONs queued behind it stay queued. Its blocks
  are invalidated in the reference and the capture is marked as skipped. Its DIRTY is never
  replayed, because it could cover blocks that a later REGION made exact.
- Diff only compares. The reference is updated by `packAndCommit` for lossless rects, or by
  one `commit` for the video-owned blocks when lossless packing is skipped.
- When the previous capture left sticky blocks, the scaled frame for the next changed frame
  is submitted before diff, flagged PRIME and with no DIRTY. If the diff gives video any block,
  the pending set loses the flag and takes `V` as its dirty mask. If not, it goes out as PRIME:
  the tablet decodes it and shows nothing. It must go out, because the encoder already uses it
  as a reference. Its REGION, if any, has the pts before it and is queued ahead of it.
- A capture whose video submit fails is still committed as video-owned, so settle sends its
  blocks even when no other capture follows.
- When `exclusive` gives every changed block to video (`V` non-empty, `L` empty), the capture
  skips pack, compression and message build for `V`, submits video, then commits `V` to the
  reference. This is the video-owned fast path; copy-active captures still pack.
- Telemetry `encDoneUs` is recorded after the message is built (diff, pack, compression and
  message build included); `encode = encDoneUs - cutDoneUs`.

**`regionSettleTick()`:**

- Do nothing if `lastBuffer == nil`, `tabletBehind(.region)` or
  `pendingSets.count >= 3`.
- `S = regionPlanner.settleDue(now)`. If S is non-empty: pack S from `lastBuffer`'s surface and
  commit S to the reference, compress, append a REGION (pts = `nextPts(now)`), then
  `regionPlanner.commit(lossless: S, video: ∅)` and flush.

This replaces settle sets, stills and idle refresh.

**Refresh (`needsRegionRefresh`).** Set on:

- pipeline start;
- KEYFRAME_REQUEST with bit 2;
- display mode change (`restartCapture`);
- `invalidateReference()`.

It is answered by the next drained frame. If no frame comes within 50 ms (a static screen),
`regionSettleTick` builds it from `lastBuffer`.

**4.5.1 Refresh REGION:**

- rects = one rect per 64-px block row (`x=0, w=canvasW`, `h = 64` or less at the bottom), so
  the rect count stays at `blocksY` (25 on the TCL);
- flags bit 0;
- chunks of 262,144 raw bytes; codec as negotiated;
- compressed on `regionEncodeQueue`, ~10 ms for 11.5 MB raw; acceptable once per session or
  request.

It is exempt from `budgetBytes`.

**`PendingSet.Kind.region`:**

- complete when its payload is set;
- `flushSet` for `.region` calls `client.send(type: Wire.region, payload:)` and appends an
  `UnackedSet(kind: .region, unit: 1, …)`;
- `tabletBehind(.region)` uses `maxUnackedSingle`;
- `adjustInFlight` treats it like scaled.

`recordAck` already matches by pts; make sure a `.region` ack does not feed `MotionPolicy` (the
policy is nil when regions run, so guard on nil).

**KEYFRAME_REQUEST:**

- bit 1 (scaled) behaves as today, for the video rung;
- bit 2 sets `needsRegionRefresh` (cooldown 0.4 s);
- bit 0 (native) is ignored when regions run (log once).

**`handleLosslessToggled(false)` while regions run:** rebuild the pipeline (regions turn off).
`configure regions` changes rebuild too.

### 4.6 Telemetry (flight recorder)

New line, one per REGION queued:

```json
{"t":"region","pts":…,"capUs":…,"refresh":false,"rects":3,"blocksL":2,"blocksV":0,"blocksS":0,
 "rawBytes":12288,"compBytes":431,"diffUs":512,"packUs":300,"compUs":40,"codec":"zstd"}
```

- `blocksS` is non-zero for settle REGIONs.
- `sent` lines for REGION use `rep:"r"`.
- `tools/flight/flight` (summary, frames, view): accept `rep` `"r"` as its own column and
  stage table. In the stage table, "encode" for `r` is `packUs + compUs` and "decode" is the
  ACK's `decodeUs`.
- Update `tools/flight/SPEC.md` with the new line and rep.

## 5. Tablet (Android)

### 5.1 Toolchain (one-time, document in `CONTRIBUTING.md`)

The region decoder is Blood (`android/regions`), built with the pinned toolchain and NDK 29:

```sh
./scripts/install-blood.sh
sdkmanager "ndk;29.0.14206865"
```

NDK 29 is required because its clang 21 builds `std.compress.zstd` for Android; NDK 27 fails.

### 5.2 Blood package `android/regions/` (cdylib `sidetab_regions`)

- `package.blood` names the `tablet` package, depends on `sidetab` (workspace), lists the JNI
  symbols, and links `jni.c` as a common C source.
- `decoder.blood`:
  - `pub fn Scratch.new() -> Scratch` owns the parsed chunk table and up to four group RGB/zstd
    buffers; one scratch is kept in C behind a lock (`sidetab_scratch_get/set`) and leased from
    `std.hot` for each call, so decode allocates nothing after warm-up.
  - `pub const PARALLEL_RAW: u64 = 524_288` and `PARALLEL_PIXELS: u64 = 524_288`.
  - `@export("Java_com_andresmarpz_sidetab_RegionCodec_nativeDecode")` forwards the JNI handles
    to `jni.c`; the C bridge pins the byte/int arrays (`GetPrimitiveArrayCritical`), reads the
    direct buffer (`GetDirectBufferAddress`/`Capacity`), and calls the `@c_fn` Blood callback with
    slices. `std.tasks.par_for_chunks_mut` splits decompression across at most four groups above
    `PARALLEL_RAW` and RGBA expansion across at most four pixel ranges above `PARALLEL_PIXELS`
    (PoolTasks reuse one process pool; small regions stay single-threaded).
  - Reuses `sidetab.region_decode.decompress_chunks` and `expand_rgba` from `core/`; every
    hostile input length is checked before use.
  - Returns the RGBA bytes written (≥ 0), or a negative error:
    - −1 bad codec
    - −2 bad chunk table or source range
    - −3 decompress failed or wrong length
    - −4 dst too small or not direct
    - −5 too large (Σ raw > 50,331,648 or chunk raw > 1 MiB)
    (a trap inside the export returns 0, which Kotlin treats as −3 for a non-empty region).
- `decoder_alloc_tests.blood` checks that small and parallel decodes allocate nothing after
  warm-up. The shared vectors in `docs/test-vectors/regions-v1.json` are checked by the core
  `region_decode_tests.blood` tests; `ProtocolRegionTest` checks the JNI decoder on a device.
- Only `arm64-v8a` is built (Blood has no 32-bit ARM or x86-64 Android target). On other ABIs
  `RegionCodec.available` is false, HELLO omits `regions` and the host streams video.

### 5.3 Build integration

- `scripts/build-android.sh` checks NDK 29 at `ANDROID_NDK_HOME` or
  `$ANDROID_HOME/ndk/29.0.14206865`, removes `android/app/src/main/jniLibs/`, and runs:

  ```sh
  blood build tablet --emit cdylib --target android-arm64 --opt 3 --lto thin \
    -o android/app/src/main/jniLibs/arm64-v8a/libsidetab_regions.so
  ```

- `.gitignore`: `android/app/src/main/jniLibs/`.
- `android/app/proguard-rules.pro`:
  `-keepclasseswithmembernames class com.andresmarpz.sidetab.RegionCodec { native <methods>; }`.
- `.github/workflows/ci.yml` and `release.yml` Android jobs install NDK 29 and Blood via
  `scripts/install-blood.sh`, then build the decoder before Gradle.

### 5.4 Kotlin

| File | Change |
|---|---|
| `RegionCodec.kt` (new) | `object RegionCodec { val available: Boolean` (try `System.loadLibrary("sidetab_regions")`, catch `Throwable` → false, log once) `; fun decode(codec: Int, src: ByteArray, off: Int, len: Int, chunks: IntArray, dst: ByteBuffer): Int; private external fun nativeDecode(...) }` |
| `Protocol.kt` | `const val REGION = 0x8E`. `REGION_FLAG_REFRESH = 1`. `KEYFRAME_TARGET_REGIONS = 4`. `class RegionUpdate(val ptsUs: Long, val refresh: Boolean, val codec: Int, val rects: List<PixelRect>, val chunks: IntArray, val dataOffset: Int, val rawBytes: Int)`. `fun parseRegion(payload: ByteArray, size: Int, canvasW: Int, canvasH: Int, maxRawBytes: Int): RegionUpdate` implements every rule of §3.1 and throws `Malformed`; reuse `requireBlockRect` and add the overlap check (block bitmap). `hello(...)` gets a `regions: Boolean` parameter and writes the §2 JSON. CONFIG parsing reads `regions.codec` into `VideoConfig.regionsCodec: Int?` (null = off). |
| `ConnectionManager.kt` | HELLO: pass `regions = hybridOffered && RegionCodec.available && !prefs.regionsDisabled && debugExtraAllows`. CONFIG validation: `regions` present ⇒ it was offered and the codec was listed, else close. Dispatch `Protocol.REGION`: if `config.regionsCodec == null`, log `ignored REGION: no regions CONFIG`. Otherwise `parseRegion` (on `Malformed`: log, `requestKeyframe(KEYFRAME_TARGET_REGIONS)`) and `hybridStream.onRegion(update, payload, recvUs)`. The payload array must not be reused by the reader after hand-off: copy it if the reader recycles buffers (check `readFrame`). |
| `HybridStream.kt` | `fun onRegion(update, payload, recvUs)` forwards to `compositor.submitRegion(...)`, with `onShown = { presentUs, decodeUs -> sendAck(update.ptsUs, presentUs - recvUs, decodeUs); presented(...) }`, the same ACK/PRESENTED helpers scaled frames use, with PRESENTED flags bit 6. |
| `CanvasCompositor.kt` | §5.5. |
| `MainActivity.kt` | Debug extra `--ez regions false` → `regionsDisabled` for the session. The stats overlay shows `regions` when active. |

### 5.5 CanvasCompositor changes

- **`submitRegion(update, payload, recvUs, onShown: (presentUs: Long, decodeUs: Long) -> Unit)`**
  - Takes a sequence number under `stillLock`, exactly like `submitStill`, so REGIONs and STILLs
    apply in arrival order.
  - On `decodeThread`: take an RGBA direct `ByteBuffer` from a pool of 3 (each
    `canvasW*canvasH*4`, allocated lazily; allocation failure → `onDecodeError`).
  - Call `RegionCodec.decode(...)`. A negative result → recycle the buffer, post a no-op entry
    for this seq (so the queue advances), and request a region refresh.
  - Time the decode as `decodeUs`.
  - Post `decoded[seq] = DecodedRegion(update, buffer, decodeUs, onShown)` and `requestRedraw()`.
- **`decoded` value type** becomes a sealed type: `DecodedStill | DecodedRegion | Skip`.
- **`applyQueuedStills`:**
  - REGION entries are **not** subject to the `UPLOAD_*_BYTES` cap. A REGION never waits behind
    the cap, but a STILL before it in sequence still does (order is preserved).
  - For each rect, in order:

    ```kotlin
    GLES20.glBindTexture(GLES20.GL_TEXTURE_2D, stillTexture)
    GLES20.glPixelStorei(GLES20.GL_UNPACK_ALIGNMENT, 4)
    buffer.position(offset)   // offset += w*h*4 per rect
    GLES20.glTexSubImage2D(GLES20.GL_TEXTURE_2D, 0, x, y, w, h, GLES20.GL_RGBA, GLES20.GL_UNSIGNED_BYTE, buffer)
    ```

    Then `book.onStill(x, y, w, h, update.ptsUs)`. Settled blocks get mask 255
    **immediately** (no fade; add a `settleBlockNow(index)` that skips the fade logic). Cleared
    blocks go through `clearBlock`.
  - Return the buffer to the pool. Add `onShown` to a `regionShown` list for this draw, with
    its `decodeUs`.
- **`drawAndSwap`:** after the swap, call every `regionShown` callback with `presentUs`, then
  clear the list. This also happens for redraws with `folded == null`.
- **Draw scheduling:** `requestRedraw()` must not skip forever while `waiting` is non-empty. If
  a REGION is decoded while a video submission waits, it is applied in that submission's draw
  (already the case, because `applyQueuedStills` runs in every draw). Keep that.
- **Refresh REGION:** nothing special. Every block gets settled.

The still texture is created RGBA at canvas size today; keep it. The existing still shader
blends it over the base with the mask, which is unchanged.

The mask upload stays as is (one 38×25 luminance texture).

## 6. Edge cases (each needs handling and, where marked, a test)

1. **A REGION arrives before the prime/first video frame.** The base is black; the refresh
   REGION covers everything, so the screen is correct from the first swap. Test: compositor
   logic test with a refresh REGION and no video (book state: all settled).
2. **A video frame's DIRTY covers blocks a later REGION settles** (pts order P+1 < P2). The book
   handles it: `onStill` with pts P2 > dirtyPts settles. Test in `StillBookTest`: DIRTY(10),
   REGION/still(12) → settled; still(9) after DIRTY(10) → cleared.
3. **A REGION and its video for the same capture** (P, P+1). The REGION's blocks are not in
   DIRTY(P+1), because the planner splits D. Test in `RegionPlannerTests` (vectors).
4. **Pacer skip.** Nothing committed; the next diff includes the skipped change. Vector: observe
   without commit, then observe again; the changed set includes the old blocks because the GPU
   reference was not updated. The planner itself is pure, so the test is on the Session level;
   document it in a comment and verify with the probe (§8).
5. **Settle while the user types next to a playing video.** Typing blocks stay cold (history
   low) → lossless every keystroke. Video blocks stay sticky. Vector.
6. **A whole-window drag of text.** Hot after 5 frames; it compresses well (< 2 KB/block), so it
   stays lossless while under budget. Over budget → video for that frame. Vector with byte
   counts.
7. **A full-screen YouTube video.** Hot and poorly compressible → video (rung 0). It settles to
   lossless 100 ms after pause. Vector.
8. **Display mode change or reconfigure.** CONFIG → the tablet book resets → the host refresh
   REGION.
9. **The native library is missing on the tablet** (e.g. an x86 emulator build without it):
   `available=false` → no `regions` in HELLO → hybrid. Test: unit test of the HELLO builder
   with `available=false`.
10. **A malformed REGION** → logged, refresh requested, connection kept. Test:
    `ProtocolRegionTest` covers every validation rule.
11. **Telemetry off.** No `region` lines and no PRESENTED; ACKs are still sent (pacing).
12. **Wi-Fi.** A smaller budget (64 KB): page scrolls go video unless COPY (stage 1C) lands.
    Expected and documented.
13. **Memory.** The tablet pool is 3 × 15.4 MB plus the RGB scratch (11.5 MB); the host staging
    is 11.5 MB.

## 7. What to remove or disable (only when regions are active)

These are disabled, not deleted:

- STILL sending, still timers and the drain queue;
- settle sets (`scheduleSettle`, `sendSettleSet`);
- idle refresh (`scheduleIdleRefresh`, `sendIdleRefresh`, `sendScaledIdleRefresh`);
- native tiles and the untiled N path;
- MotionPolicy and ContentProbe.

Each guard reads `if regionsActive { return }` at the top of the scheduling function, with a
one-line comment pointing to this spec. The code stays for the classic and hybrid paths.

## 8. Tests and vectors

- **`docs/test-vectors/regions-v1.json`**, generated by a new
  `tools/gen_region_vectors.py` (standard library only; uses `zlib` for nothing, raw codec only
  for exact bytes):
  - `messages[]`: canvas size, rects, codec 0 (raw) chunks and the expected payload hex for
    small canvases (e.g. 192×128, 2–3 rects, 2 chunks splitting mid-pixel). The Blood encoder
    must match byte for byte. Kotlin `parseRegion` and the Blood decoder must decode them to
    the expected RGBA SHA-256.
  - `zstdMessages[]`: zstd payloads produced once by the encoder and checked in. The Blood
    decoder must decode them to the expected RGBA SHA-256. Encode determinism across zstd
    builds is **not** required.
  - `invalid[]`: payloads that must be rejected, each with the rule it breaks (one per rule in
    §3.1).
  - `planner[]`: a sequence of steps (`observe` with a block list and `nowUs`, `decide` with
    byte counts, `commit`, `settleDue`) and the expected outputs. Cover edge cases 3, 5, 6 and
    7 and the over-budget fallback.
- **Blood core:** `blood test core/region_codec_tests.blood core/region_decode_tests.blood core/region_planner_tests.blood --release` checks encode, parse, planner and zstd decode against `docs/test-vectors/regions-v1.json`.
- **Blood JNI decoder:** `blood test android/regions/decoder_alloc_tests.blood --engine native --release` covers allocation and the end-to-end region path is in `engine/session_regions_tests.blood`.
- **Kotlin:** `ProtocolRegionTest` (parse and invalid vectors), `StillBookTest` additions (edge
  case 2), `RegionHelloTest` (edge case 9). Run with `./gradlew testDebugUnitTest`.
- **`tools/probe.py`:**
  - offer `"regions":{"codecs":["raw"],…}` with `--regions`;
  - validate CONFIG `regions`, REGION headers and rects, `Σ rawLen`, and pts ordering against
    SCALED_FRAME;
  - send PRESENTED_ACK for each REGION;
  - check that the first REGION after CONFIG has the refresh flag and covers every block;
  - check that no STILL or TILE arrives;
  - send KEYFRAME_REQUEST with bit 2 and expect a refresh REGION within 200 ms.
- **`tools/fakehost.py`:** serve a REGION stream (raw codec) from a PNG with a moving 64 px
  block, for testing the tablet without the Mac. Flag `--regions`.

## 9. Stage 1W: Windows engine port (implemented)

The Windows build uses the same Blood core modules and session code as macOS:

- `core/region_planner.blood`, `core/region_copy.blood` and `core/region_copy_detect.blood`
  pass the shared `planner[]`, `copyPlanner[]` and `messages[]` vectors.
- `engine/native/win/regions.cpp` implements the D3D11 compute diff, shift-mismatch, probe
  hashes, reference matches, copies and pack/commit against the reference texture. DXGI
  Desktop Duplication reports dirty rects and move rects; capture packs from the shared
  textures.
- `engine/session_regions.blood` runs the region path; the Windows setting defaults off
  (`REGIONS_DEFAULT` in `core/settings.blood`) and the user can enable it. Software display
  adapters disable regions; set `SIDETAB_REGIONS_WARP=1` only for tests.
- Video regions use the same encoder rungs as macOS; stills and settle follow the same rules
  when regions run.

## 10. Stages, acceptance and bench commands

Each stage is one branch, merged only after its acceptance is met on USB with the panel at
120 Hz, back to back against the previous build. Record results in `docs/benchmarks.md`
(new "Regions" section) with flight summaries.

### Stage 1A: regions for UI, video fallback via budget only

Scope:

- all of §2–§8, but with the planner's video classification disabled:
  `videoBytesPerBlock = Int.max`, so video only happens on budget overflow or a hot set
  above `hotBlocksMax` (added after the device run; sticky owners follow from either);
- the prime and the video rung path still work.

Acceptance:

- `blood test core/region_codec_tests.blood core/region_decode_tests.blood core/region_planner_tests.blood --release` → pass;
  `blood test android/regions/decoder_alloc_tests.blood --engine native --release` → pass; `./gradlew testDebugUnitTest` → pass;
  `blood test --release` → pass.
- `python3 tools/probe.py --regions` against a live engine → exit 0.
- On the tablet, with the user's setup (USB, 120 Hz):
  - `sidetab-bench -w typing -d 30 --crispness`, regions on vs `"regions": false` (settings.json,
    restart the app), back to back:
    - glass p50 ≤ 25 ms and p95 ≤ 35 ms (today ~38 / 52);
    - ≥ 95% of typing frames are `rep r` (`flight summary --mark typing`);
    - crispness MAE at rest ≤ 0.05%;
    - zero STILL, settle or idle-refresh keyframes in the flight summary.
  - `-w drag -d 30`: glass p95 ≤ the regions-off p95 + 3 ms.
  - `-w scroll -d 20`: glass p95 ≤ regions-off; USB throughput ≤ 25 MB/s (the flight summary's
    bytes/s).
  - `-w youtube -d 40`: fps ≥ regions-off − 2. Video goes out through budget overflow at this
    stage; record the static-UI MAE.
  - Tablet `decodeUs` for `r`: p95 ≤ 3 ms for typing (flight summary decode column, rep r).

### Stage 1B: video classification

Scope: enable `videoBytesPerBlock = 2048` and sticky video owners. Settle via
`regionSettleTick`.

Typing beside a playing video (below) needs `exclusive = false`, which first needs a tablet
commit barrier: a REGION whose capture also produced video carries a new negotiated flag
("paired"), and the tablet holds its apply until the video frame `P + 1` latches, applying both
in the same draw (or after a 100 ms timeout, or at once when the host reports the video frame
was not sent). Specify it with this stage.

Acceptance:

- `-w youtube -d 40` and `-w video -d 30`:
  - fps ≥ the hybrid build's (round 3) − 1;
  - glass p95 ≤ round 3's + 3 ms;
  - static-region MAE in `video` ≤ 0.10% (hybrid measured 2.97%).
- `-w typing` while a video plays (`-w video` with a typing overlay, new bench workload
  `typingvideo`: the `video` workload plus the typing line in a separate window):
  - typing frames ≥ 90% `rep r`;
  - typing glass p50 ≤ 25 ms.
- All stage 1A acceptance numbers still hold.

### Stage 1C: scroll COPY (now specified in `docs/specs/04-region-copy.md`; the sketch below is superseded)

Sketch, for planning:

- **REGION_COPY `0x8F`** `{u64 pts, u16 count, count × {u16 sx, sy, w, h, dx, dy}}`, applied
  on the tablet as GPU copies inside the canvas texture before the REGION with the same pts.
- The host detects a vertical shift per dirty bounding box with Metal row hashes (the kernel in
  an old Metal diff prototype, removed; code in commit `cebaa66`) and a CPU match over
  ±400 rows.
- Expected bytes: 5–15 KB per scroll frame instead of 145–225 KB (measured).
- This lets Wi-Fi keep scrolls lossless.
