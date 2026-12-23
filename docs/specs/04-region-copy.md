# Spec 04: scroll and move detection with COPY (regions stage 1C)

Status: ready for implementation (2026-12-06). Builds on spec 01 stage 1A as merged on branch
`regions` (`0d52673`). Branch: `regions-copy`.

## 1. Goal

A full-page scroll or a window move today re-sends every block it touches. Measured with
regions on (USB): scroll goes over the 256 KB budget and falls back to video
(`s0` 99.9%); drag sends 232 blocks, ~167 KB per frame. On Wi-Fi (64 KB budget) both always
go to video.

Most of those pixels are already on the tablet, just somewhere else. This stage:

1. detects on the host that changed content is the reference shifted by `(dx, dy)` (vertical
   scroll, horizontal scroll or a window move);
2. sends a COPY op: the tablet moves pixels inside its canvas texture with the GPU;
3. sends only the residual (newly exposed rows, scrollbar, shadows) as lossless pixels, at row
   precision instead of whole 64 px blocks.

Targets (benched later, §10): full-page scroll under 20 KB per REGION at p50, region decode
under 1 ms, scrolls lossless on Wi-Fi.

Non-goals: zoom, rotation, sub-pixel motion, more than one motion vector per frame (the wire
allows several copies; the host emits copies for one vector per frame in this stage).

**SCK move rects are not usable.** `SCStreamFrameInfo` carries `dirtyRects` only; there is no
move-rect key (the old `CGDisplayStream` `kCGDisplayStreamUpdateMovedRects` is gone with it).
Detection is therefore done in Metal against the reference texture.

## 2. Concepts

- **Segment**: one pixel row of one 64 px block column: pixels `[c*64, min(c*64+64, W))` of
  row `y`. The canvas has `H * blocksX` segments (1600 × 38 = 60,800 on the TCL). A
  `SegmentMask` is a bitset over them, index `y * blocksX + c`. Its **block mask** has block
  `(c, y/64)` set iff any of its 64 segments is set.
- **Shift** `d = (dx, dy)`: content at reference pixel `s` is now at current pixel `s + d`.
- **Region-owned**: planner owner == region (spec 01 §4.4). For such a block the tablet's
  still texture equals the host reference exactly and its mask is 255. Video-owned blocks
  are not exact on the tablet.

## 3. Negotiation

### HELLO (tablet → host)

The `regions` object gets `"copy":1` (feature version) when the tablet implements this spec.
The tablet omits it when the debug extra `--ez regioncopy false` is present.

### CONFIG (host → tablet)

`"regions":{"codec":"zstd","copy":true}` iff all of these hold:

- HELLO `regions.copy >= 1`;
- the engine was not started with `--no-region-copy` and the env var
  `SIDETAB_REGION_COPY` is `1` (read in `engine/session_pipeline.blood`; it lets a bench
  A/B run through `open -g --env`);
- regions run (spec 01 §2).

A tablet that gets `copy:true` without offering it closes the connection. Missing key =
false: everything in spec 01 stays exactly as it is.

No desktop-app setting in this stage.

## 4. Wire format changes (only when CONFIG `copy` is true)

### 4.1 REGION `0x8E` layout

```
u64 ptsMicros
u8  flags              bit 0 = refresh, bit 1 = copies present, bits 2-7 = 0
u8  codec
[if bit 1] u16 copyCount          1..64
[if bit 1] copyCount x { u16 sx, u16 sy, u16 dx, u16 dy, u16 w, u16 h }
u16 rectCount          0..2048 (0 only if bit 1 is set)
rectCount x { u16 x, u16 y, u16 w, u16 h }
u16 chunkCount         0..64   (0 iff rectCount == 0)
chunkCount x { u32 rawLen, u32 compLen }
u8[] data
```

Header size: `12 + (bit1 ? 2 + 12*copyCount : 0) + 8*rectCount + 2 + 8*chunkCount`.
(`dx, dy` in a copy entry are the destination's top-left, not the shift.)

Without `copy` negotiated, the host never sets bit 1, and a receiver that sees it rejects
the message (the layout differs, so "ignore unknown bits" cannot apply to it).

### 4.2 Copy rules

- `w, h >= 1`; source `(sx, sy, w, h)` and destination `(dx, dy, w, h)` inside the canvas.
- No alignment requirement.
- **Snapshot semantics**: every copy reads the canvas as it was before this message's first
  copy. Destinations are pairwise non-overlapping (receivers check all pairs; at most 2,016).
  Sources may overlap anything, including destinations.
- Copies apply before the message's pixels.
- The refresh REGION (bit 0) never carries copies; bit 0 and bit 1 together are invalid.

### 4.3 Fine rects

With `copy` negotiated, REGION rects keep spec 01's x rules (`x % 64 == 0`, `w % 64 == 0`
unless `x + w == canvasW`) but **y and h are free** (`h >= 1`, inside the canvas).

Overlap check: receivers mark each rect on a row × block-column bitmap (`H * blocksX` bits,
the segment grid) and reject a rect that hits a marked bit. This replaces the block bitmap
check when `copy` is negotiated (an aligned rect is just a fine rect that covers whole
blocks).

Pixels, chunks, `Σ rawLen == Σ w*h*3` and every limit stay as in spec 01 §3.1.

### 4.4 Tablet semantics

In order, for one REGION:

1. Apply all copies (snapshot) to the still texture.
2. For each copy, `book.onStill(dst rect, pts)` and settle as REGION rects do (§5.5 of spec
   01). The host guarantees every touched block is region-owned, so this keeps them settled.
3. Upload the rects' pixels and update the book exactly as today (partially covered blocks
   are settled too; the host guarantees they are region-owned).
4. ACK and PRESENTED as today.

### 4.5 Host invariant

The host only emits a copy whose source and destination touch region-owned blocks, and only
emits a fine (not 64-aligned in y or h) rect over region-owned blocks. Video-owned blocks are
always sent as whole blocks (settle REGIONs and refresh use block rects).

Document all of §3–§4 in `docs/protocol.md` ("Lossless regions" section) in the same change.

## 5. Host (Mac engine)

### 5.1 Files

The Swift snippets below record the original design. Current implementation:

| File | What it holds |
|---|---|
| `engine/region_gpu.blood`, `engine/native/mac/regions.m`, `engine/native/win/regions.cpp` | Segment diff, shift-mismatch, probe hashing, reference copies and detection (§5.2). |
| `core/region_copy.blood` (`tools/region_copy.py` reference) | Pure: `SegmentMask`, fine-rect builder, copy-rect builder, vote (§5.3). |
| `core/region_codec.blood`, `core/region_decode.blood` | Encode and parse copies and fine rects (§4). |
| `engine/session_regions.blood` | Detection in `handle_region_frame`, fine rects in packing, telemetry (§5.4). |
| `core/region_copy_detect_tests.blood` | End-to-end COPY scenarios through a CPU model of the region GPU (§8.2). |
| `core/region_copy_tests.blood` | Vector sections (§8.1). |
| `core/settings.blood`, `engine/main.blood` | `--no-region-copy` and the `SIDETAB_REGION_COPY` guard. |
| `engine/session_link.blood`, `core/telemetry.blood` | New `region` line fields (§5.5). |

### 5.2 RegionGPU additions

The current GPU operations live in `engine/region_gpu.blood` and the native kernels; the snippet below is the original design sketch.

```swift
/// Changed segments vs the reference (replaces the block-flag diff; changedBlocks(_:) stays
/// as `changedSegments(_:).blocks()` for callers that want blocks).
func changedSegments(_ surface: IOSurface) -> SegmentMask
/// Segments in `area` (pixel rect, block-column aligned in x) where any pixel p has
/// p - d outside the canvas or current[p] != reference[p - d].
func shiftMismatch(_ surface: IOSurface, shift: (dx: Int, dy: Int), area: PixelRect) -> SegmentMask
/// 64-bit hashes of the current frame's 64-px row windows at `positions` (top-left pixels),
/// plus a uniform flag (all 64 pixels equal).
func probeHashes(_ surface: IOSurface, positions: [(x: Int, y: Int)]) -> [(hash: UInt64, uniform: Bool)]
/// Every reference position (x, y) in `area` whose 64-px row window hash is in `sortedHashes`.
/// Returns (x, y, index into sortedHashes); stops at `limit` matches (sets `truncated`).
func referenceMatches(sortedHashes: [UInt64], area: PixelRect, limit: Int) -> (matches: [(x: Int32, y: Int32, probe: Int32)], truncated: Bool)
/// Applies `copies` to the reference with snapshot semantics (§4.2): blit every source into a
/// private scratch texture at the same coordinates, then every scratch source to its
/// destination. One command buffer. The scratch texture is allocated lazily at canvas size.
func applyCopies(_ copies: [RegionCopy])
```

Kernels:

- **Segment diff.** Same one-thread-per-pixel diff as today, storing 1 into
  `segFlags[y * blocksX + x / 64]` (a `uint` buffer of `H * blocksX`, zeroed by a blit fill
  in the same command buffer). Keep `invalidateReference()` and `invalidate(blocks:)`: they
  now set whole blocks' segments.
- **Shift mismatch.** One thread per pixel of `area`; `src = p - d`; if `src` is outside the
  canvas or the values differ, store 1 into the segment flag. Segments outside `area` are 0
  in the result.
- **Hash.** For a window starting at `(x, y)`:
  `h = Σ_{k=0}^{63} v[x+k] * P^(63-k)` (mod 2^64, `ulong` arithmetic), `P = 0x100000001B3`,
  `v` the 32-bit BGRA value. Windows are always 64 px wide and fully inside the canvas.
  Collisions only cost a failed candidate: §5.3 verifies every pixel.
- **Reference matches.** One thread per position `(x, y)` with `x + 64 <= area.maxX`.
  Compute the window hash (direct 64-read sum is acceptable; a per-row prefix pass may be
  added if the timing target in §5.6 is missed), binary-search `sortedHashes` (≤ 512
  entries, in a constant buffer), and on a hit append through an atomic counter into a match
  buffer of `limit` entries (65,536).

All calls are synchronous (commit + wait) like the existing ones, and timed for telemetry.

### 5.3 RegionCopy (pure, shared semantics with `tools/region_copy.py`)

```swift
struct SegmentMask { let blocksX: Int; let height: Int; /* bitset */
    func blocks(blocksY: Int) -> BlockMask; var count: Int; func intersect/subtract(...) }
struct RegionCopy: Equatable { let sx, sy, dx, dy, w, h: Int }
/// Row-precise rects covering the segments of `segs` that lie in `blocks`: per block column,
/// runs of consecutive set rows; a gap of at most `gapRows` unset rows is bridged only if every
/// gap row's block is in `blocks` (bridged rows are re-sent unchanged; default 3). Then merge
/// horizontally adjacent columns whose runs have identical (y, h). Output sorted by (y, x). If
/// the result exceeds `maxRects` (2048), return `blocks.mergedRects()` instead.
func fineRects(_ segs: SegmentMask, within blocks: BlockMask, canvasW: Int, canvasH: Int,
               gapRows: Int = 3, maxRects: Int = 2048) -> [PixelRect]
/// Copy destinations for matched segments under shift d: the same run/merge procedure as
/// fineRects with gapRows 0; each destination rect becomes RegionCopy(sx: x - dx, sy: y - dy,
/// dx: x, dy: y, w, h). nil if more than 64 rects.
func copyRects(_ matched: SegmentMask, shift: (dx: Int, dy: Int), canvasW: Int) -> [RegionCopy]?
/// Probe selection: for each block of `changed` (row-major), positions (bx*64, by*64+16) and
/// (bx*64, by*64+48) where the window fits in the canvas; if n > 512, keep
/// positions[(j * n) / 512] for j in 0..<512.
func probePositions(_ changed: BlockMask, canvasW: Int, canvasH: Int) -> [(x: Int, y: Int)]
/// `matches[i].probe` indexes `probes` (map the GPU's sorted-hash index back: hashes of valid
/// probes are unique). Vote: drop uniform probes and probes whose hash occurs more than once
/// among all probes; for each
/// remaining probe with 1...4 reference matches, add one vote per match for d = probe - match,
/// skipping d == (0, 0). Return up to 2 shifts with votes >= max(8, valid/10), most votes first
/// (ties: smaller |dy|, then smaller |dx|, then dy, then dx).
func voteShifts(probes: [(x: Int, y: Int, hash: UInt64, uniform: Bool)],
                matches: [(x: Int32, y: Int32, probe: Int32)]) -> [(dx: Int, dy: Int)]
```

`tools/region_copy.py` is the reference for every function here (including the exact
merge order); the `copyPlanner[]` vectors pin it down.

`PixelRect` is a plain `{x, y, w, h}` (add it if `BlockRect` cannot carry unaligned y/h;
`BlockRect`'s users for video DIRTY stay block-based).

### 5.4 Session: `handleRegionFrame` with copy

Only when CONFIG `copy` is true; otherwise the current code path runs unchanged.

1. After the skip checks: `segs = gpu.changedSegments(surface)`, `changed = segs.blocks()`.
   Return if empty. Refresh handling unchanged.
2. **Detect** when `changed.count >= copyMinBlocks` (16):
   1. Candidates, in order: the previous frame's accepted shift (if any, `lastShift`); then
      `voteShifts(...)` from `probePositions(changed)`, `probeHashes`, and
      `referenceMatches(area: bbox(changed) in pixels)`. Skip the probe stage when
      `lastShift` was accepted with `matched >= 0.8 * segs.count`.
   2. For each candidate (at most 3 verifications per frame):
      `mm = gpu.shiftMismatch(surface, shift: d, area: bbox(changed))`,
      `matched = segs − mm`.
   3. **Ownership filter:** drop matched segments in video-owned blocks, and those whose
      source segment (`x − dx … x − dx + 63` at row `y − dy`) touches a video-owned block.
      (`RegionPlanner` gets `func isVideoOwned(block: Int) -> Bool`.)
   4. Accept the first candidate with `matched.count >= max(1024, segs.count / 2)` and
      `copyRects(matched, d) != nil`.
3. **Apply** an accepted candidate: `gpu.applyCopies(copies)`; `segs = segs − matched`;
   `changed = segs.blocks()`; `lastShift = d`. Not accepted: `lastShift = nil`.
   From here on, **any failure that returns without queueing this frame's REGION** (compress
   failure, etc.) must call `requestRegionRefresh()`: the reference already moved.
4. `planner.observe(changed, …)` and the rest as today, with two changes:
   - hot and cold groups are packed with `fineRects(segs, within: group)` instead of
     `mergedRects()` (their blocks are region-owned by construction); sticky blocks keep
     whole-block `alsoCommit` rects;
   - when `changed` is empty after the copy, skip observe/pack/decide and queue the REGION
     with copies only (still call `planner.observe(empty, now)` so histories age).
5. Queue one REGION (pts P) whenever copies exist or L is non-empty: copies first, then L's
   rects. Video for V keeps pts `P + 1`. If V's submission fails, `invalidate(blocks: V)` as
   today; the copy has been queued, so the reference stays consistent.
6. Copied segments are not "changed" for the planner: a scrolling page does not become hot,
   so `hotBlocksMax` does not send it to video. Only the exposed strip is hot.

**With `exclusive` (`regions-fix`, spec 01 §4.4):** when V is non-empty after decide, no
REGION is queued, copies included. The copied segments' blocks join V: the reference already
holds the current content for them, and V shows the current content. If V's submission fails,
`invalidate(blocks: V ∪ copiedBlocks)`. The same applies when spec 05's bucket overflows.

Settle REGIONs and the refresh REGION never carry copies or fine rects.

### 5.5 Telemetry

`region` line, new fields when copy is negotiated: `"copies":n, "copyPx":Σ w*h,
"shift":[dx,dy] (or null), "detectUs":…, "verifies":k, "segs":segs.count (after the copy)`.
Update `tools/flight/SPEC.md`, and have `tools/flight/flight summary` print copies/s and
copy pixels when present.

### 5.6 Timing targets (M5, 2400×1600)

- `changedSegments` ≤ 1.5 ms p95 (as the block diff today).
- Detection (probes + matches + verifications) ≤ 3 ms p95 on a full-canvas scroll.
- `applyCopies` ≤ 0.5 ms p95.

## 6. Tablet (Android)

| File | Change |
|---|---|
| `Protocol.kt` | `RegionUpdate.copies: List<RegionCopy>`; `parseRegion(..., copyEnabled: Boolean)` enforcing §4 (layout, copy rules, fine rects, segment-grid overlap). HELLO `regions.copy = 1` unless disabled. CONFIG `regions.copy` → `VideoConfig.regionsCopy`. |
| `ConnectionManager.kt` | Validate CONFIG `copy` against what was offered; pass `copyEnabled`. |
| `MainActivity.kt` | Debug extra `--ez regioncopy false`. |
| `CanvasCompositor.kt` | `applyCopies` before the rect uploads in `applyRegion` (below); StageStats `COPY`. |

`applyCopies(copies)` on the render thread:

- Lazily create `copyScratch` (RGBA `GL_TEXTURE_2D`, canvas size, NEAREST, CLAMP) and two
  FBOs: one with `stillTexture` attached, one with `copyScratch`. On failure: log once,
  request a region refresh (KEYFRAME_REQUEST bit 2) and skip the copies; the host's refresh
  fixes the picture.
- A trivial `sampler2D` passthrough program (`copyProg`).
- Pass 1: bind the scratch FBO, viewport `(0, 0, canvasW, canvasH)`, draw one quad per copy
  sampling `stillTexture` at the source rect and placed at the **source** rect.
- Pass 2: bind the still FBO, draw one quad per copy sampling `copyScratch` at the source rect
  and placed at the **destination** rect.
- Coordinates: texture row 0 is canvas row 0 (that is how `glTexSubImage2D` fills the still
  texture), and rendering into a texture via an FBO writes window row y to texture row y. So
  rect `(x, y, w, h)` maps to NDC `x0 = 2x/W − 1`, `y0 = 2y/H − 1` (no flip) and to texture
  coordinates `x/W, y/H`. NEAREST sampling with quads on pixel edges is exact.
- Restore the default framebuffer and viewport.
- `book.onStill(dst…)` per copy (§4.4 step 2).

Old compositor paths (tiles, scaled-only) are untouched; copies only exist in REGIONs.

## 7. Bench

- Workload `hscroll` in `tools/bench/runner.blood` and `tools/bench/views.blood`: like
  `scroll`, but a wide text view scrolling horizontally. Keep each run under 60 s.
- Print, when the flight has copy fields: copies/s, `copyPx` p50, REGION `compBytes` p50/p95.

## 8. Tests

### 8.1 Vectors (`docs/test-vectors/regions-v1.json`, new sections)

Generated by `tools/gen_region_vectors.py` with a new pure reference module
`tools/region_copy.py` (standard library only):

- `copyMessages[]`: raw-codec REGIONs with copies and fine rects (payload hex + expected
  RGBA SHA-256 of the canvas after applying copies then rects to a given starting canvas
  built from the vector pattern). Include a copy-only message (`rectCount` 0), overlapping
  source/destination (scroll by 37 rows), and a fine rect of height 1.
- `copyInvalid[]`: one per rule in §4 (copy outside canvas, zero size, overlapping
  destinations, bit 0 with bit 1, `rectCount` 0 without bit 1, fine rect overlap on the
  segment grid, x not aligned, bit 1 without negotiation).
- `copyPlanner[]`: `fineRects`, `copyRects` and `voteShifts` cases with expected outputs
  (gap bridging, column merge, the 2048-rect fallback, 65 copy rects → nil, vote ties,
  ambiguous probes dropped).

The Blood tests encode and match bytes, parse, and run the pure functions.
Kotlin `ProtocolRegionTest` parses `copyMessages`/`copyInvalid` and checks the post-copy
canvas SHA with a CPU apply helper (`RegionCopyApply.kt`, test-only or internal). The Android
native decoder checks the same vectors through `android/regions`.

### 8.2 COPY scenarios in `core/region_copy_detect_tests.blood` (end to end, CPU model)

The Blood test creates BGRA buffers and runs the copy detection and pack logic plus
a CPU tablet simulator (copies with snapshot semantics, then rects) on these cases:

1. vertical scroll by 37 px of a text-like area at x 213…2201 (not block aligned), with a
   static sidebar and a scrollbar thumb that moves;
2. horizontal scroll by −52 px;
3. a window (900×600, textured) moved by (−23, +11) over a textured background;
4. the same scroll repeated 10 frames (exercises `lastShift`);
5. a change that is not a shift (new random content): no copy, plain REGION;
6. a scroll whose source blocks are video-owned: copy dropped or reduced, still exact.

For each frame: the simulator's canvas must equal the current frame bit-exactly; print bytes
and timings; fail if case 1's compressed bytes exceed 20 KB per frame or detection is not
used. Exit 0/1.

### 8.3 Other

- `python3 tools/probe.py --regions --copy`: offers copy, validates CONFIG, parses REGIONs
  with copies (layout and rules only).
- `blood test --release`, `blood test android/regions/decoder_alloc_tests.blood --engine native --release`
  and `./gradlew testDebugUnitTest` all pass.

## 9. Edge cases

1. **Video-owned source** (a page that scrolled through video first): the ownership filter
   drops those segments; they go out as residual. Once settled, copies resume.
2. **False candidates / hash collisions**: verification is exact per pixel, so a wrong
   candidate is rejected; it only costs time (≤ 3 verifications).
3. **Cursor**: not in the capture (the tablet draws it), so it never breaks a match.
4. **Uniform areas**: uniform probes are dropped; uniform segments match any vertical shift
   and are simply copied (harmless).
5. **Skip/backlog**: detection runs after the skip checks, so a detected copy is always
   queued, or the frame triggers a refresh (§5.4 step 3).
6. **Refresh, reconfigure, KEYFRAME_REQUEST bit 2**: `lastShift = nil`; refresh as today.
7. **Memory**: tablet `copyScratch` 15.4 MB (lazily, only when a copy arrives); host scratch
   texture 15.4 MB (lazily).

## 10. Acceptance (bench after the tablet is handed back; USB and Wi-Fi; back to back vs `SIDETAB_REGION_COPY=0`)

- `-w scroll -d 20`: REGION `compBytes` p50 < 20 KB, p95 < 40 KB; ≥ 90% of frames `rep r`;
  region decode p95 < 1 ms; tablet `COPY` stage p95 ≤ 2 ms; glass p95 ≤ copy-off p95.
- `-w hscroll -d 20`: ≥ 80% of frames carry a copy; glass p95 ≤ copy-off p95.
- `-w drag -d 30`: REGION `compBytes` p50 ≤ 50 KB (stage 1A: 167 KB); glass p95 ≤ copy-off
  p95.
- Wi-Fi `-w scroll -d 20`: ≥ 90% `rep r` (copy-off: video), fps ≥ copy-off − 2.
- `typing`, `video`, `fullvideo`, `youtube`: within ±1 ms glass p50 of copy-off; detection
  never runs for typing (`detectUs` absent).
- Correctness: `blood test core/region_copy_detect_tests.blood --release` passes; crispness MAE after scroll at rest ≤ 0.05%.
