# Stage 1A on the tablet: runs A, B (leftover), D and regions on vs off (2026-12-06)

Tablet: TCL TAB A1 Plus (serial `DEVICE_SERIAL`), SM4450, Adreno 613, panel at 120 Hz,
connected over USB. Mac: M5. Raw outputs are in `research/results/stage1a/`.

## Run A: decoders and region decode on the tablet

Hardware decoder sessions are exclusive: run A has to stop Sidetab first (`am force-stop`).
Otherwise `c2.qti` fails with `err 12` and decodelab is killed.

| Decoder (1200x800 tile) | P-frame p50 | Notes |
|---|---|---|
| `c2.qti.avc.decoder.low_latency`, Surface output | 8.6–8.8 ms | IDR 87–130 ms |
| same, ByteBuffer output | 11.4–11.5 ms | |
| `c2.qti.hevc.decoder.low_latency`, Surface output | 8.1–8.3 ms | drops frames on hover/codescroll |
| `c2.android.avc.decoder` (software) | ~116 ms | 7-frame output delay even with `KEY_LOW_LATENCY`: unusable |

Region decompress plus copy, `regions-rs`, aarch64, on one core:

| Payload | LZ4 p50/p95 | zstd p50/p95 | Copy only |
|---|---|---|---|
| typing | 0.00 / 0.01 | 0.05 / 0.07 | 0.00 |
| hover | 0.23 / 0.24 | 1.28 / 1.45 | 0.06 |
| drag | 0.08 / 0.10 | 0.34 / 0.37 | 0.01 |
| codescroll | 4.72 / 5.57 | 12.24 / 14.26 | 0.78 |
| codescroll with scroll detection | 0.18 / 0.24 | 0.78 / 1.11 | 0.03 |
| pagescroll40 | 8.10 / 8.59 | 19.99 / 21.07 | 1.45 |
| pagescroll40 with scroll detection | 0.31 / 0.43 | 1.16 / 1.60 | 0.06 |

zstd costs about 2.5× LZ4 on this core. Neither is a problem for UI-sized updates. Full-page
changes are only affordable with scroll detection (COPY, stage 1C) or through video.

## Run B (leftover): texture upload, present-lab `mode=upload`

Measured with `glTexSubImage2D` into a 2400x1600 RGBA texture on the Adreno 613, with
`glFinish` included:

| Size | Direct p50/p95 | PBO p50/p95 |
|---|---|---|
| 64x64 | 4.2 / 5.9 ms | 3.4 / 4.2 ms |
| 256x256 | 3.7 / 4.3 ms | 3.4 / 3.9 ms |
| 600x400 | 3.9 / 4.5 ms | 4.0 / 4.8 ms |
| 1200x800 | 5.4 / 5.6 ms | 6.6 / 7.3 ms |
| 2400x1600 | 8.7 / 9.9 ms | 13.0 / 13.4 ms |

A fullscreen textured draw costs 4.5 / 5.0 ms.

Each call has a floor of about 3.5 ms (the sync). The marginal cost is about 5 ms per full
canvas. PBO never wins, so the current direct upload stays.

A full-canvas lossless update costs the tablet about 8 ms of zstd decode, plus about 9 ms of
upload, plus the draw. That is why full-screen animation sent lossless capped at 33 fps (see
the fix below).

Neon's round 4 already answered the rest of run B: front buffer works but was reverted. The
duplication check under the offscreen-FBO design was not run.

## Run D: 120 Hz virtual display

macOS accepts a 1200x800 @ 120 Hz virtual display (System Information shows 120.00 Hz).

Debug knobs used: `open -g --env SIDETAB_DISPLAY_HZ=120 --env SIDETAB_CAPTURE_FPS=120
~/Applications/Sidetab.app`.

"Input glass" is a new bench metric: keystroke to tablet scan-out. The old "Glass" starts at
the Mac composite, so it cannot see this gain.

| Config (regions off) | Typing input glass p50/p95 | Drag |
|---|---|---|
| display 60, capture 60 | 64.9 / 72.0 | 47 fps, glass 48.5 / 57.9 |
| display 120, capture 60 | 61.2 / 70.9 | 61 fps, glass 56.7 |
| display 120, capture 120 | **57.4 / 65.7** | overload: 1935 skips, glass 73.9 / 90.7 |
| regions on, display 120, capture 120 | **42.3 / 53.1** (vs 51.0 / 59.6 at 60) | 73.8 fps, glass 48.2 / 57.0 (vs 40.6 / 56.3), 1147 tabletBehind skips |

120 Hz saves 7–9 ms on input glass. At 120 fps, though, the tablet cannot absorb motion:
neither hybrid video nor regions keeps up. Spec 03 should keep capture at 60 fps during
motion (it already says so for hybrid). 120 Hz stays opt-in.

## Stage 1A: regions on vs off

USB, Mac display at 60 Hz, tablet panel at 120 Hz. Each pair ran back to back, with the same
background (a browser page playing video behind the bench windows).

| Workload | Regions off | On (first build) | On + hot-area cap (`onfix60`) |
|---|---|---|---|
| typing, glass | 40.1 / 45.1 | 25.5 / 33.6 | 27.3 / 35.2 |
| typing, input glass | 63.8 / 72.2 | 49.0 / 57.3 | 51.0 / 59.6 |
| typing, idle MAE | 0.0107% | 0.0108% | 0.0108% |
| scroll | 63.3 / 68.1, 58.8 fps | 44.6 / 48.6, 58.5 fps | 42.4 / 50.8, 58.2 fps |
| drag | 48.5 / 57.9, 46.5 fps | 42.3 / 51.3, 45.3 fps | 40.6 / 56.3, 43.9 fps |
| video, static MAE | 64.4 / 72.2, 0.4248% | 43.7 / 45.2, 0.4414% | 39.2 / 47.4, 0.4406% |
| fullvideo | 65.9 / 73.5, 59.6 fps | **87.7 / 107.2, 33.2 fps** | 36.8 / 53.4 |
| youtube | 67.5 / 83.7, 57.2 fps | 40.0 / 52.3 | 38.1 / 54.9 |

Glass figures are p50/p95 in ms.

Typing, regions on: 100% rep `r`, zero STILL, keyframe or switch events in the window, and
region decode p50/p95 of 0.28 / 0.45 ms.

The static MAE in the video row is dominated by the background page's video, so it is the
same with regions on and off.

With regions on, the youtube and fullvideo fps counts include both the region set and the
video set per frame. Region and video frames both carry `pres` acks, so those counts are not
comparable with regions off.

### Fix: hot-area cap (`hotBlocksMax`)

Full-screen video changes every block, but its frames compress to about 30 B per block. The
compressed-byte budget therefore never sent it to video, and stage 1B's bytes-per-block test
would not have caught it either. The tablet then decoded and uploaded the full canvas every
frame, and topped out at 33 fps.

The planner now also sends a hot set to video when it has more than `hotBlocksMax` blocks.
The value is 40% of the canvas (380 of 950 blocks at 2400x1600). For comparison, a window
drag is hot on 232 blocks at p50 and 245 at p90, so it stays lossless. Cold one-off changes,
such as a tab switch, still go out lossless.

The change is in `tools/region_planner.py`, the new vector case "hot-area cap", the Swift
`RegionPlanner`, and Session. Effect on fullvideo: 87.7 / 107.2 → 36.8 / 53.4 ms.
