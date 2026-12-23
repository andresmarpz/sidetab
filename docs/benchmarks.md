# Sidetab Latency Benchmarks

> Historical record. Old source paths named in the entries below (Swift, Rust and
> `windows/`) exist at commit `a7f1934`; read them with `git show a7f1934:<path>`.

Hardware: MacBook Pro M5 ↔ TCL TAB A1 Plus (Android 16, Qualcomm SM4450, 2400×1600, 2×2 1200×800 H.264 tiles @ 60 fps, 50 Mbps, lossless PNG stills enabled).

## Targets

- **USB (60 s of 60 Hz window drag, 3 consecutive runs):**
  - End-to-end p95 ≤ 50 ms, p99 ≤ 80 ms, max ≤ 120 ms
  - Zero frames > 150 ms
  - Delivered ≥ 55 fps during motion
  - Zero drops or visual corruption
  - Idle crispness unchanged (MAE ≤ 0.24%)
- **Wi-Fi (5 GHz LAN):** p95 ≤ 80 ms

## Raw Transport Ceiling

Measured with a raw TCP probe (`TCP_NODELAY`) outside Sidetab:

| Transport | Sustained Throughput (RX) | 8 B Ping RTT (p50 / p95 / max) | 64 KB Chunk (p50 / p95) | 150 KB Chunk (p50 / p95) | 400 KB Keyframe (p50 / p95) | 2 MB Still Burst (p50 / p95) |
| --- | --- | --- | --- | --- | --- | --- |
| USB (`adb reverse`, USB 2.0 480 Mb/s) | 36.0 MB/s (288 Mbps) | 2.4 / 3.3 / 4.1 ms | 5.2 / 44.1 ms | 9.0 / 10.1 ms | 16.2 / 18.5 ms | 62.5 / 66.0 ms |
| Wi-Fi (5 GHz LAN) | 11.1 MB/s (88.8 Mbps) | 9.2 / 13.0 / 44.7 ms | 12.5 / 19.9 ms | 18.9 / 30.1 ms | 40.0 / 52.6 ms | 185.8 / 243.5 ms |

## Run Log

End-to-end latency is measured per frame from Mac capture callback to Android `releaseOutputBuffer` using minimum-RTT clock sync (`0x8A TELEMETRY` / `0x09 PRESENTED`), cross-checked against ack-arrival minus `minRTT/2`.

### USB 60s `drag` (primary target) & Wi-Fi `drag`

| Step / Commit | Transport & Workload | FPS | E2E p50 / p95 / p99 / max (ms) | >100ms / >150ms | Encode p50 / p95 (ms) | Wire p50 / p95 (ms) | RecvSpan p50 / p95 (ms) | Decode p50 / p95 (ms) | Hold p50 / p95 (ms) | Skips / Drops / Inc | Stills (motion) | Idle MAE |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline (`cef4255` + telemetry) | USB `drag` 60s | 38.8 | 81.8 / 116.5 / 126.8 / 163.0 | 489 / 5 | 28.7 / 44.5 | 10.3 / 43.3 | 7.4 / 39.4 | 15.6 / 24.6 | 16.0 / 52.9 | 796 / 0(8 late) / 71 | 0 KB | 0.184% |
| Baseline (`cef4255` + telemetry) | USB `scroll` 15s | 40.1 | 90.3 / 122.8 / 132.7 / 200.0 | 179 / 2 | 36.8 / 45.2 | 9.5 / 42.0 | 6.6 / 38.0 | 23.1 / 39.3 | 24.9 / 54.7 | 262 / 0(31 late) / 45 | 0 KB (176k clears/5s!) | — |
| Baseline (`cef4255` + telemetry) | USB `full` 15s | 38.5 | 86.7 / 119.6 / 132.3 / 146.1 | 191 / 0 | 42.5 / 45.2 | 10.4 / 45.8 | 7.2 / 40.8 | 15.5 / 24.5 | 15.9 / 54.0 | 277 / 0(1 late) / 23 | 0 KB | — |
| Baseline (`cef4255` + telemetry) | USB `cgdrag` 10s | 39.8 | 87.0 / 120.2 / 129.2 / 134.9 | 94 / 0 | 43.1 / 44.7 | 8.8 / 42.4 | 6.8 / 39.6 | 16.1 / 27.2 | 16.5 / 53.0 | 178 / 0(4 late) / 21 | 0 KB | — |
| Baseline (`cef4255` + telemetry) | USB `transitions` 20s | 42.1 | 83.8 / 114.1 / 124.4 / 135.7 | 97 / 0 | 40.5 / 44.7 | 9.7 / 42.6 | 7.1 / 39.0 | 15.6 / 25.1 | 16.2 / 50.7 | 214 / 0(1 late) / 11 | 4.54 MB | 0.098% |
| Baseline (`cef4255` + telemetry) | Wi-Fi `drag` 30s | 46.5 | 72.4 / 107.8 / 167.7 / 320.3 | 91 / 20 | 19.6 / 42.5 | 9.7 / 40.0 | 6.6 / 10.9 | 16.1 / 31.3 | 14.8 / 29.5 | 339 / 0(38 late) / 88 | 0 KB | — |
| Fix 1: App Nap off + `.userInteractive` QoS + parallel cut + per-tile encode queues + frame duration | USB `drag` 60s | 59.3 | 58.5 / 83.1 / 105.2 / 153.4 | 59 / 2 | 15.6 / 25.6 | 10.3 / 25.2 | 5.5 / 14.7 | 16.4 / 33.1 | 15.2 / 30.3 | 12 / 0(18 late) / 268 | 0 KB | — |
| Fix 2: Batch `DIRTY` + all `TILE`s into one `NWConnection.send` | USB `drag` 60s | 58.1 | 49.3 / 74.5 / 90.4 / 208.9 | 23 / 1 | 12.9 / 24.9 | 3.2 / 23.4 | 5.1 / 8.1 | 15.5 / 30.6 | 14.1 / 26.8 | 10 / 0(15 late) / 114 | 0 KB | — |
| Fix 3: `StillOverlay` skip already-clear blocks + coalesce `onPresented` + skip empty draw | USB `scroll` 15s | 57.6 | 50.0 / 75.0 / 102.5 / 179.5 | 11 / 1 | 14.2 / 17.8 | 4.9 / 23.4 | 4.7 / 9.0 | 16.4 / 34.2 | 15.5 / 31.0 | 10 / 0(10 late) / 43 | 1.78 MB (598 clears/5s vs 176k) | — |
| Fix 3 re-run (`e43dfdb`, same-session reference) | USB `drag` 60s | 57.8 | 40.7 / 66.9 / 81.8 / 143.1 | 9 / 0 | 8.2 / 17.4 | 2.9 / 22.5 | 5.5 / 8.3 | 15.4 / 28.9 | 14.5 / 25.8 | 1 / 0(16 late) / 80 | 0 KB | — |
| Fix 4: per-tile decoder feed threads (reader never blocks on `dequeueInputBuffer`) + URGENT_DISPLAY priority + realtime codec priority/max operating rate | USB `drag` 60s | 57.1 | 39.9 / 61.7 / 69.5 / 83.1 | 0 / 0 | 8.2 / 16.9 | 3.0 / 20.2 | 1.0 / 3.9 | 17.2 / 26.8 | 14.8 / 18.9 | 2 / 0(0 late) / 2 | 0 KB | — |


### Glass-to-glass era (from step 1 of the latency-floor plan)

The run-log table above stops at `releaseOutputBuffer`. From here on the bench also reports:

- **display -> capCb**: `SCStreamFrameInfo.displayTime` (when WindowServer composited the frame on the virtual display) to the SCK callback, from a per-frame `cap` telemetry line. On this Mac SCK's pts equals `displayTime`, so this matches `scPts -> capCb`. The wait between an app's change and that composite (mean half a virtual-display refresh, ~8 ms at 60 Hz) is still not visible to telemetry.
- **release -> scan-out (SF)**: the bench polls `dumpsys SurfaceFlinger --latency` for the four tile layers every 1.2 s over adb (SF keeps ~127 frames per layer) and joins each set to its present fence, the time it starts scanning out. That's either by the stream pts, for builds that release with the pts, or by the release timestamp, for builds that release with `System.nanoTime()`. A set's scan-out is the latest of its tiles. `--no-sf` turns the polling off; it doesn't change the other stages measurably.
- **Glass (disp->scan)**: display time on the Mac to present fence on the tablet, through the clock mapping. This is the closest telemetry gets to glass-to-glass; LCD response and the composite wait above come on top.

Note on noise: VideoToolbox encode time on this Mac varies between sessions (8 ms p50 for 4 tiles in the Fix 4 run, 16-18 ms later the same evening with other screen-capture clients running). Compare changes against a reference run taken back to back, and read tablet-side changes from the tablet-side stages.

| Step / Commit | Transport & Workload | FPS | E2E p50 / p95 / p99 / max (ms) | Glass p50 / p95 / p99 / max (ms) | Release -> scan-out p50 / p95 | Encode p50 / p95 | Wire p50 / p95 | Decode p50 / p95 | Hold p50 / p95 | Skips / Drops / Inc |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Step 1 reference: Fix 4 + new probes, panel 60 Hz, release with pts | USB `drag` 60s | 56.8 | 50.0 / 72.0 / 78.9 / 89.3 | 82.2 / 104.2 / 110.7 / 127.2 | 37.1 / 45.0 | 16.4 / 27.0 | 3.2 / 22.3 | 17.1 / 28.8 | 14.0 / 20.4 | 21 / 0 / 2 |
| Step 2: panel at 120 Hz (highest multiple of the stream rate, no `setFrameRate(60, FIXED_SOURCE)`; tablet setting `peak_refresh_rate` raised from 60 to 120) | USB `drag` 60s | 57.1 | 50.1 / 72.1 / 80.3 / 123.8 | 77.8 / 98.9 / 107.2 / 136.1 | 33.5 / 42.0 | 13.2 / 27.0 | 2.9 / 20.9 | 18.5 / 33.7 | 14.7 / 24.7 | 21 / 0 / 22 |
| Step 3a: release with `System.nanoTime()` instead of the stream pts (Mac clock) | USB `drag` 60s | 56.9 | 53.4 / 72.3 / 79.0 / 95.3 | 78.3 / 96.0 / 104.3 / 129.4 | 32.5 / 40.9 | — | — | 19.1 / 31.1 | 18.5 / 33.5 | 21 / 0 / 4 |
| Step 3b: compose the four tiles with OpenGL ES into one SurfaceView (`TileCompositor`) | USB `drag` 60s | 56.8 | 54.3 / 74.6 / 83.2 / 93.1 | **64.3 / 87.5 / 96.7 / 112.6** | 16.4 / 20.6 | 15.3 / 27.9 | 2.9 / 16.5 | 20.1 / 34.0 | 18.4 / 26.9 | 25 / 0 / 0 |
| Step 5 reference (step 4 build, back to back) | USB `drag` 60s | 56.9 | 54.1 / 73.6 / 80.6 / 96.0 | 65.0 / 83.3 / 90.3 / 106.9 | 16.5 / 20.6 | 15.7 / 27.7 | 3.1 / 17.1 | 20.2 / 34.0 | 17.9 / 24.8 | 17 / 0 / 0 |
| Step 5: Constrained High profile | USB `drag` 60s | 56.9 | 52.2 / 74.7 / 84.1 / 121.0 | 64.5 / 83.9 / 93.9 / 125.1 | 16.9 / 20.6 | 16.0 / 27.0 | 2.8 / 18.7 | 19.8 / 33.6 | 17.4 / 23.9 | 21 / 0 / 0 |
| Step 6a: TCP_QUICKACK on the tablet socket after every message | USB `drag` 60s | 56.9 | 54.7 / 65.7 / 70.5 / 80.5 | **65.3 / 77.7 / 82.6 / 94.8** | 16.0 / 20.5 | 15.2 / 26.8 | **2.5 / 4.0** | 20.0 / 27.3 | 20.8 / 34.1 | 19 / 0 / 0 |
| Step 6b: safety keyframe staggered one tile at a time (each tile every 10 s, one every 2.5 s) | USB `drag` 60s | 57.0 | 55.0 / 65.5 / 70.3 / 95.9 | 64.5 / 78.8 / 83.7 / 94.0 | 16.0 / 20.5 | 15.2 / 27.0 | 2.7 / 4.3 | 19.4 / 26.6 | 20.6 / 34.4 | 13 / 0 / 2 |
| SCK `minimumFrameInterval` 10% under the frame period | USB `drag` 60s | **60.1** | 52.6 / 57.2 / 59.9 / 76.1 | **57.4 / 64.2 / 67.9 / 82.2** | 17.0 / 20.6 | 15.7 / 17.6 | 2.6 / 3.9 | 19.3 / 24.1 | 17.1 / 20.4 | **0** / 0 / 0 |
| Step 6c reference: no pacing, tablet freshly rebooted (back to back) | USB `drag` 30s | 59.3 | 54.8 / 199.5 / 210.8 / 220.4 | 86.4 / 207.2 / 219.7 / 236.5 | 37.8 / 49.9 | 16.9 / 24.1 | 2.4 / 4.0 | 19.9 / 68.8 | 17.2 / 29.4 | 53 / 0 / 0 |
| Step 6c: pace on PRESENTED_ACK, at most 4 sets unacknowledged, run 1 | USB `drag` 30s | 58.6 | 57.2 / 67.8 / 74.0 / 80.0 | 62.0 / 74.2 / 82.3 / 86.4 | 16.9 / 20.6 | 17.2 / 25.5 | 2.4 / 3.8 | 21.0 / 33.0 | 18.1 / 22.0 | 95 / 0 / 0 |
| Step 6c, run 2 | USB `drag` 30s | 58.0 | 57.9 / 88.7 / 102.8 / 115.6 | 63.5 / 97.1 / 108.6 / 122.2 | 17.0 / 21.3 | 16.8 / 24.2 | 2.7 / 4.5 | 21.4 / 53.6 | 18.4 / 25.2 | 236 / 0 / 0 |

Step 2 notes: the app cannot raise the panel above the tablet's own *peak refresh rate* setting (`settings system peak_refresh_rate`, a user-setting vote above app requests); it was 60 on this tablet. At 120 Hz SurfaceFlinger runs with app/SF durations of 11.7/12.3 ms (16.7/15.7 at 60 Hz). Release -> scan-out improved less than expected (~19 ms floor) because composition falls back to the GPU: the panel is natively portrait, every landscape YUV tile needs a 90° rotation, and the display processor has a single offline rotator. `dumpsys SurfaceFlinger` shows one tile on `Rot-off-1` + a pipe and the other three tiles, the app window and the system overlays in the GPU target; the HWC missed-frame counter climbs by thousands per minute of streaming.

Step 3a notes: latency-neutral, as expected; it removes the hazard of SurfaceFlinger holding frames whose Mac-clock pts happens to fall within 1 s ahead of the tablet clock. TCL's `TctRefreshRatePolicy` rewrites `peak_refresh_rate` whenever another activity resumes (the launcher gets 60), so runs set it to 120 with Sidetab in the foreground; for users the TCL refresh-rate setting decides.

Step 3b notes: the decoders now render into four SurfaceTextures, and a compose thread draws them 1:1 into one RGBX SurfaceView sized to the picture, then swaps (`eglSwapInterval 0`, presentation time = now). SurfaceFlinger gets one layer, which the system pre-rotates: SDM shows it as a device layer on a pipe with no rotator, and the GPU target holds only the static window and system bars. Release -> scan-out here is compositor swap -> present fence, 32.5 -> 16.4 ms p50 (at 120 Hz with SF's 12.3 ms duration, about one SF cycle). A set is also presented atomically now: all tiles in one buffer. E2E and hold now end at the swap rather than at `releaseOutputBuffer`, so they include the draw (~2 ms p50, 4.5 ms p95); glass is the number to compare, down ~14 ms p50 and ~9 ms p95. The first version waited for each tile's arrival count to reach the frames released, and every draw ran into its 8 ms deadline: a decoder's output queue drops a frame that a newer one replaces before it is acquired and signals `onFrameAvailable` only once, so counts undercount. Latching on arrival and comparing the buffer timestamp with the batch's release timestamp fixed it (submit -> draw 0.07 ms p50). Idle crispness is unchanged by the compositor: 0.430% composited vs 0.438% with four SurfaceViews back to back (`--ez compose false`); both are above the earlier 0.24% because of live content on the Sidetab display this session.

Step 5 notes: of the planned encoder flags, the low-latency H.264 encoder on this Mac accepts only the profile. `MaxFrameDelayCount`, `PrioritizeEncodingSpeedOverQuality` and `MaxH264SliceBytes` return `kVTPropertyNotSupportedErr` (-12900) on a low-latency session (checked with a standalone session; `MaxAllowedFrameQP`, `MinAllowedFrameQP` and `DataRateLimits` are accepted). Low-latency mode is already one frame in, one out, so there is no delay to remove, and the 4-slice A/B isn't possible through VT. Constrained High is latency-neutral here, within run noise; it stays because it lets the decoder skip reorder buffering. The "cheaper motion frames" idea doesn't apply to this workload: a full 4-tile motion set is 23 KB p50 / 40 KB p95 (11 Mbps against a 50 Mbps budget), so neither the bitrate nor the QP-36 cap binds, and a 25 Mbps run was the same. Encode (~4 ms per tile, serialized) and decode (~5 ms per tile, serialized on the VPU) cost per macroblock, not per bit; only fewer or smaller tiles (or HEVC on the tablet) move them.

Step 6a notes: the USB wire tail was not adb's speed or the tablet's load. During a stream the tablet's receive stalled for 25-30 ms about twice a second, in episodes that came at multiples of ~0.28 s, independent of set size; then the backlog arrived in a burst. The reader thread never blocked (≤3 ms per message). A raw 25 KB / 60 Hz echo through `adb shell -T cat` stayed clean (p50 5 ms, max 12-32 ms) both idle and during a stream, and adding 120 small upstream writes per second didn't disturb it. The difference is Sidetab's last hop: adbd talks to the app over loopback TCP with Nagle on. When adbd writes a set as two segments, the second waits for the app's ACK of the first, and Linux delays that ACK (min 40 ms timer) unless it rides on data the app sends. The app can't change adbd's socket, so it sets `TCP_QUICKACK` on its own socket after every message (the kernel drops back to delayed ACKs on its own). Wire went from 2.8 / 18.7 to 2.5 / 4.0 ms (p50 / p95), p99 from 27 to 6.8 ms, stall episodes from ~120 to ~2 per minute, and RTT p95 from 24.5 to 9.7 ms. Over Wi-Fi the setting does the same for the Mac's own segments and costs a few extra ACKs.

Step 6b notes: the 10 s safety refresh used to re-send all four tiles as keyframes in one set (up to 420-550 KB, the Wi-Fi stall in key finding 6). Now each tile is refreshed on its own once it is 10 s old, at most one tile every 2.5 s, so a refresh set is one keyframe tile plus whatever else is dirty. The biggest set in a minute of drag fell from 421 to 172 KB; on USB the latency is unchanged, as expected, since 420 KB is ~12 ms of USB bandwidth. Recovery keyframes (drops, decoder resets, the tablet's requests) and the idle refresh still send the whole picture.

Frame-rate notes: every workload ran at 56.5-57.5 fps with no skips, so the pipeline sent every frame it captured; the shortfall was ScreenCaptureKit. With `minimumFrameInterval` at exactly 1/60 on a 60 Hz display, a composite that lands a little early (vsync jitter) is dropped: the drag trace had 147 double-length capture gaps in 50 s. Driving the bench from the display's CVDisplayLink instead of a timer didn't change it. Asking for 1/66 s (the display still caps delivery at 60) gives 60.0 fps in `full` and `drag` with zero skips, and the missing 33 ms gaps take ~14 ms off glass p95 (78.8 -> 64.2) and ~10 ms off p99. 20 s checks: `full` 60.0 fps, E2E 47.7 / 55.2 / 57.8 / 67.7, glass 52.5 / 68.1; `drag` 60.2 fps, glass 58.6 / 63.8. Earlier 20 s runs at 1/60 (`scroll` 57.2, `cgdrag` 56.6, `full` 57.4 fps) had the same ~57 ceiling. Tile cut rose to ~7 ms p50 in this run (1.5 before) while encode p95 fell from 27 to 18 ms, so cut + encode is about the same; the split moved with 60 sets/s, not investigated further.

Step 6c notes: at a full 60 fps the tablet has almost no decode slack (a 4-tile set takes ~17-19 ms on the VPU, serialized), so once a burst queues a set or two behind the decoder, the queue never drains and every later frame waits behind it. On USB that shows as runs with a bimodal tail (decode p95 65-69 ms, E2E p95 ~200 ms while p50 stays ~55). On Wi-Fi, where bursts are constant, it runs away: the stream backs up into the TCP buffers for 1-2 s, every set arrives incomplete, and the decoder stays saturated (77 ms per set). The tablet now sends PRESENTED_ACK (8-byte pts) for every set it shows, when CONFIG has `"acks": true`, and the host keeps at most 4 sets between the socket and the tablet's screen; past that, captures wait and only the newest goes. The steady state is ~2.4 sets in flight (wire + decode + hold ~40 ms). With 5 a set stood in the queue for good (USB p50 75-77 ms, decode 27-30, hold 32-34). With 3 the latency matched 4 (USB p50 59, p95 71) but fps fell to 56.8 on USB and 51.7 on Wi-Fi. Older tablets never send the ACK and aren't paced. Unlike Wi-Fi, USB pays ~1-2 fps for the bounded tail; the best ungated USB run (the SCK row, 60.1 fps, p95 57) came from a tablet in a better state, so it isn't a back-to-back comparison.

Tablet state matters at this margin: after ~11 h of uptime and many app restarts (1.4 GB in swap) the same build decoded at 26 ms p50 instead of 19-20 (hold 35 instead of 17), with no thermal throttling and the panel at 120 Hz. A reboot restored it, after ~5 min of post-boot background work during which decode was ~90 ms. Compare tablet-side stages only between runs taken back to back.

#### Follow-ups from the OpenDisplay review (USB `drag` 30s, back to back, tablet warm)

Each was benched against the run just before it; the tablet was in its warm state (decode ~25 ms, hold ~33 ms), so read the Mac-side stages and the deltas.

| Variant | FPS | E2E p50 / p95 / max (ms) | Glass p50 / p95 | Cut p50 | Encode p50 / p95 | Decode p50 / p95 | Hold p50 | Set size p50 / p95 | Result |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Reference: low-latency rate control (final build) | 59.4 | 71.7 / 81.1 / 92.2 | 76.2 / 85.0 | 7.4 | 15.7 / 17.4 | 25.9 / 39.6 | 33.5 | 23 / 38 KB | — |
| Standard rate control + `MaxFrameDelayCount` 0 + `PrioritizeEncodingSpeedOverQuality` | 59.2 | 72.9 / 82.3 / 103.3 | 76.7 / 87.8 | 7.8 | 16.0 / 17.5 | 26.2 / 40.4 | 32.1 | 50 / 75 KB | Not kept: no faster, sets twice as big |
| Untiled 1632x1088 (largest single-decoder mode), 2x2 native run just before it | 60.1 vs 59.3 | **34.4 / 41.1 / 52.2** vs 73.3 / 81.4 / 90.8 | **37.2 / 44.6** vs 78.5 / 87.0 | 0 vs 7.9 | 12.9 / 14.0 vs 16.0 / 17.4 | 10.9 / 12.9 vs 26.1 / 40.1 | 0 vs 34.4 | 42 / 51 KB vs 23 / 38 KB | Numbers only (decision pending) |
| GPU tile cut (Metal blit between the IOSurfaces; exact, verified against the CPU cut) | 59.4 | 71.4 / 80.2 / 91.1 | 76.1 / 85.2 | 6.6 | 12.1 / 17.3 | 25.5 / 38.5 | 33.2 | 26 / 43 KB | Not kept: no E2E change |

Encoder notes: the standard rate controller accepts the two keys, holds no frames (no new `pendingSets` skips), and encodes at the same speed: 4 tiles take ~16 ms serialized either way. OpenDisplay's 0.8 ms gain doesn't reproduce here.

Untiled notes: `prefer=smoothness` does not pick an untiled stream on this tablet; it means "the largest mode that reaches the fps", and the 2x2 2400x1600 mode reaches 60. The run patched the selection to the first untiled mode (1632x1088, from the tablet's list `2400x1600x2y2, 1632x1088, 1600x1066, 1280x854`). One 1632x1088 frame costs 12.9 ms to encode and 10.9 ms to decode, with no cut and no tile sync, against 7.9 + 16.0 + 26.1 + 34.4 ms for the four tiles: about 40 ms less E2E and glass on the warm tablet. The cost is resolution (68% linear) during motion; stills are still captured at stream size today.

Tile-cut notes: the ~7 ms is almost all waiting, not copying. Timed inside the cutter, `CVPixelBufferLockBaseAddress` on the SCK buffer took 3-5.5 ms and the memcpy 0.4-0.9 ms; on a buffer no one else writes, the whole CPU cut takes 0.08 ms. A Metal blit (exact copy) takes ~2 ms when the screen is idle and 5-6 ms during motion, so the wait is on WindowServer's GPU composite of that surface, which any reader (CPU, Metal, VideoToolbox) has to queue behind. With `minimumFrameInterval` at 1/66 SCK hands the frame over before that work finishes, so the wait moved into the cut (1.5 ms at 1/60). A VideoToolbox pixel transfer with a clean-aperture crop is not exact: it filters chroma (37k bytes differ per tile, up to 23 levels).

#### Physical floor per stage (USB, 2x2 tiles, panel 120 Hz)

Floor estimates from the latency-floor research, against the final build. "Cool" is a 30 s run after a 5-minute pause; "warm" is the 60 s run under sustained load right before it.

| Stage | Floor on this hardware | Final, cool (p50 / p95) | Final, warm (p50 / p95) | What separates them |
| --- | --- | --- | --- | --- |
| Mac composite wait (change -> composite) | ~4 ms at 120 Hz (8 ms mean at 60 Hz) | not measured (~8 mean) | same | Virtual display at 60 Hz (120 Hz deferred) |
| Composite -> SCK callback | ~1-3 ms | 2.6 | — | At the floor |
| Tile cut | ~0 (exact copy 0.1-0.9 ms) | 6.4 / 9.4 | 6.9 / 10.0 | Waits for the GPU composite (see above); not a copy cost |
| Encode, 4 tiles | ~3-5 ms | 11.1 / 17.5 | 16.8 / 26.0 | VT low-latency H.264 serializes ~4 ms per tile; varies 8-17 ms p50 between sessions on this Mac |
| Wire (USB) | ~1.5-3 / ~5 ms | 2.6 / 4.0 | 2.8 / 4.4 | At the floor (step 6a) |
| Decode, 4 tiles | ~17-18 ms (4.3-4.6 ms per tile, serialized) | 22.5 / 39.5 | 25.3 / 39.9 | Near the floor at p50 cool; the VPU slows under sustained load |
| Hold (set sync) | ≈ 0 beyond decode | 18.1 / 22.4 | 28.0 / 41.1 | Same serial VPU time seen from the first tile; shrinks only with decode |
| Release -> scan-out | ~19 ms at 120 Hz (+ LCD) | 16.8 / 20.7 | 15.9 / 19.6 | At the floor (steps 2, 3b) |
| Glass (display -> scan-out) | ~40 ms (H.264 tiles) | 62.3 / 72.3 | 76.8 / 85.7 | Encode and the serial tile decode + hold; an untiled stream measured 37.2 / 44.6 |

#### Pointer latency (step 7, `-w cursor`, USB, panel 120 Hz)

Probe: the bench posts a mouse move every 16.7 ms over a static backdrop and joins each one to the first picture that shows it. With the cursor in the video, that's the first captured frame whose display time is after the move, to its present fence. With the client-side cursor, it's the first CURSOR_POS sampled after the move, to the tablet applying it and to the activity window's present fence.

| Step / Commit | Move -> tablet present/draw p50 / p95 / p99 (ms) | Move -> scan-out p50 / p95 / p99 / max (ms) |
| --- | --- | --- |
| Before: cursor baked into the video | 65.5 / 81.1 / 85.8 | 83.7 / 100.0 / 101.7 / 110.5 |
| Step 7: client-side cursor (CURSOR_SHAPE / CURSOR_POS) | 5.4 / 8.8 / 11.2 | 35.8 / 44.4 / 45.4 / 60.1 |

Step 7 notes: the host leaves the pointer out of the video and stills, polls its position every 4 ms (and right after injected touches), and sends CURSOR_POS when it moves; CURSOR_SHAPE carries the image (re-rendered at stream scale, compared by pixels every 50 ms). The tablet moves a small view's translation, so a move redraws nothing but the window's composition. What's left after the draw (~30 ms) is the ordinary window path: UI thread -> RenderThread -> SurfaceFlinger at 120 Hz (app 11.7 + SF 12.3 ms durations). Drawing the cursor in the GL compositor instead (swap -> scan-out ~16 ms) would take ~10-15 ms more off; not done yet. Capturing without the cursor doesn't make pointer-only motion free: ScreenCaptureKit reports the whole virtual display dirty on every pointer move, with or without the cursor, so ~58 identical 2 KB sets per second are still encoded and decoded. The parked exact frame diff would skip them; it no longer affects pointer latency.

#### Wi-Fi (5 GHz LAN, `--ez usb false`)

| Step / Commit | Transport & Workload | FPS | E2E p50 / p95 / p99 / max (ms) | Glass p50 / p95 / p99 / max (ms) | Wire p50 / p95 / p99 | Decode p50 / p95 | Hold p50 / p95 | RTT p50 / p95 | Inc |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Baseline (`cef4255`, from the first table) | Wi-Fi `drag` 30s | 46.5 | 72.4 / 107.8 / 167.7 / 320.3 | — | 9.7 / 40.0 | 16.1 / 31.3 | 14.8 / 29.5 | — | 88 |
| After steps 3b-6b | Wi-Fi `drag` 60s | 56.8 | 64.3 / 91.3 / 116.5 / 136.0 | 75.0 / 105.9 / 125.7 / 155.9 | 6.4 / 19.6 / 38.9 | 20.8 / 43.9 | 23.0 / 40.7 | 12.6 / 24.9 | 76 |
| + low-latency Wi-Fi lock, run 1 | Wi-Fi `drag` 60s | 56.7 | 62.5 / 86.9 / 98.3 / 126.2 | 73.0 / 100.0 / 109.1 / 138.6 | 6.4 / 18.4 / 37.2 | 20.7 / 40.8 | 21.4 / 38.7 | 12.9 / 20.1 | 22 |
| + low-latency Wi-Fi lock, run 2 | Wi-Fi `drag` 60s | 56.7 | 64.5 / 95.5 / 112.3 / 160.8 | 75.9 / 105.7 / 128.4 / 163.1 | 6.7 / 20.0 / 39.9 | 21.0 / 43.6 | 21.9 / 41.5 | 12.4 / 46.0 | 101 |
| After the SCK interval fix (60 fps), no pacing (step 6c build with the gate disabled) | Wi-Fi `drag` 30s | 59.1 | 555 / 1828 / 1920 / 1965 | 499 / 1762 / 1854 / 1895 | 241 / 1499 / 1603 | 77.4 / 82.3 | 43.7 / 51.1 | 13.5 / 1133 | 1712 |
| Step 6c: pace on PRESENTED_ACK (at most 4 sets unacknowledged), run 1 | Wi-Fi `drag` 30s | 56.3 | 70.4 / 90.2 / 103.9 / 148.2 | 74.2 / 95.0 / 107.2 / 123.8 | 5.9 / 14.7 / 38.5 | 23.5 / 41.2 | 22.0 / 35.2 | 13.3 / 51.6 | 8 |
| Step 6c, run 2 | Wi-Fi `drag` 30s | 56.4 | 70.4 / 92.2 / 106.6 / 153.8 | 75.1 / 96.7 / 109.1 / 155.2 | 6.4 / 15.9 / 41.8 | 23.7 / 40.6 | 22.2 / 36.2 | 13.5 / 30.5 | 0 |
| Final build (step 6c), 60 s | Wi-Fi `drag` 60s | 55.9 | 65.7 / 90.5 / 99.2 / 199.5 | 71.4 / 95.2 / 104.1 / 204.0 | 6.7 / 26.1 / 40.3 | 23.7 / 39.6 | 20.9 / 35.4 | 12.4 / 38.4 | 4 |
| AirDrop A/B: Contacts Only (this Mac's setting, `DiscoverableMode` unset) | Wi-Fi `drag` 30s | 55.8 | 64.1 / 93.0 / 107.0 / 129.1 | 71.0 / 99.4 / 113.7 / 133.7 | 6.3 / 28.2 / 41.8 | 23.6 / 39.9 | 20.1 / 35.2 | 12.5 / 34.0 | 10 |
| AirDrop A/B: Everyone | Wi-Fi `drag` 30s | 40.8 | 67.8 / 147.3 / 166.4 / 189.3 | 73.7 / 152.7 / 169.5 / 198.5 | 7.6 / 89.4 / 101.0 | 26.7 / 47.9 | 18.4 / 31.8 | 25.8 / 133.2 | 22 |
| AirDrop A/B: Off | Wi-Fi `drag` 30s | 57.1 | 64.3 / 86.4 / 98.3 / 135.2 | 67.4 / 91.7 / 104.5 / 141.8 | 5.8 / 19.4 / 38.1 | 22.5 / 35.8 | 21.9 / 35.7 | 13.1 / 23.7 | 4 |

The periodic keyframe stalls are gone (max 320 -> 126-161 ms; largest set ~160 KB instead of ~550 KB). At 57 fps the decoder could still catch up between bursts; at 60 fps (after the SCK interval fix) it can't, and without pacing the stream backs up for seconds (step 6c rows). With pacing, Wi-Fi holds 56.4 fps at p95 ~91 and max ~150 ms. AirDrop A/B (set with `defaults write com.apple.sharingd DiscoverableMode` and a sharingd restart, then restored): "Everyone" is very harmful (41 fps, wire p95 89 ms, ~170 receive stalls/min). But the ~110 stalls/min baseline stays with AirDrop "Off" (~114/min; wire p95 19 vs 28 ms, within run noise), so AirDrop isn't its source on this Mac, which was already on Contacts Only; AWDL stays active for Continuity/Auto Unlock either way. The engine now reports `{"event":"airdrop","everyone":true}` so the app can suggest Contacts Only during a Wi-Fi stream. The p95 target (≤80 ms) is not met. What's left is radio jitter: ~110 receive-stall episodes per minute, 0.2-0.5 s apart, wire p99 ~38 ms, and bursty arrivals that push decode p95 to ~43 ms. The tablet's `WIFI_MODE_FULL_LOW_LATENCY` lock (power save off while Sidetab is in the foreground) is kept as standard practice, but two runs can't separate it from run-to-run noise. The Mac's `awdl0` (AirDrop/Continuity) interface is up, and AWDL's periodic off-channel dwells are a known source of exactly this pattern; disabling it needs root and changes the user's system, so it wasn't tried.

#### Touch input (step 4)

Probe: age of each pointer sample when `TouchInput` handles it (`uptimeNanos()` minus the sample's event time), for 10 injected 1.5 s swipes (`adb shell input touchscreen swipe`) while a bench window covers the Sidetab display. A batched sample's age is the delay it adds before the pointer message is sent; the wire and the Mac's CGEvent post come on top.

| Step / Commit | Samples per MOVE event | Newest sample age p50 / p95 (µs) | Oldest sample age p50 / p95 (µs) |
| --- | --- | --- | --- |
| Before: vsync-batched MOVEs, only the newest sample sent | 2 (1 dropped) | 3,190 / 5,890 | 7,420 / 9,500 |
| Step 4: `requestUnbufferedDispatch` on down, and batched (historical) samples sent oldest first | 1 | 2,230 / 3,320 | 2,230 / 3,320 |

The remaining ~2.2 ms is the system's input path (reader, dispatcher, app looper) for injected events. Two-finger scrolls still accumulate deltas per event; they gain the unbuffered dispatch but send no historical samples, since the delta sum is the same.

### Hybrid motion stream (B2, 2026-12-06)

Mac host and tablet as above; the tablet panel at 120 Hz (`peak_refresh_rate`), 60 fps stream,
lossless on. "Before" is `b349e04` (classic 2×2 tiles); "after" is the `hybrid` branch with
dynamic resolution on. Glass is display time → tablet present fence; E2E is capture → tablet
present. All values in ms, p50 / p95.

**Back to back, same load (the fairest comparison):**

| Workload | Before fps | Before E2E | Before glass | After fps | After E2E | After glass | After rep |
| --- | --- | --- | --- | --- | --- | --- | --- |
| USB drag 20 s (run a) | 53.0 | 41.7 / 52.2 | 56.8 / 65.3 | 53.9 | 23.3 / 30.0 | 34.1 / 42.4 | s2 100% |
| USB drag 20 s (run b) | 54.4 | 40.9 / 47.5 | 53.2 / 61.7 | 54.1 | 22.4 / 28.2 | 34.4 / 42.7 | s2 100% |
| Wi-Fi drag 60 s | 47.6 | 46.7 / 72.4 | 60.1 / 84.7 | 47.8 | 25.6 / 39.4 | 38.6 / 52.4 | s2 100% |
| USB video 60 s | 59.3 | 52.5 / 60.8 | 56.7 / 70.9 | 59.5 | 24.9 / 29.3 | 31.3 / 39.6 | s2 100% |
| USB cursor 20 s, move → scan-out | | | 34.7 / 43.0 | | | 31.6 / 39.7 | |
| USB typing 30 s | 8.4 | 48.0 / 55.0 | 61.6 / 70.1 | 16.6 | 41.7 / 143.8 | 50.0 / 162.5 | n 49% / s2 51% |

Static-region MAE in `video` (mid-run): 0.42% before, 2.97% after.

**Full suite.** Before was run at 01:30–01:55, after at ~03:00 under higher Mac load (load
average 7–10: other apps busy). That load costs drag fps on both builds, as the table above
shows.

| Workload | Before fps | Before glass | After fps | After E2E | After glass |
| --- | --- | --- | --- | --- | --- |
| USB drag 30 s, cool | 59.4 | 61.2 / 69.6 | 48.2 | 22.0 / 27.2 | 36.4 / 41.0 |
| USB drag 60 s, warm | 59.8 | 56.8 / 67.1 | 48.0 | 22.0 / 26.7 | 37.2 / 41.2 |
| USB scroll 20 s | 59.9 | 51.7 / 67.4 | 59.2 | 34.8 / 43.7 | 39.2 / 47.9 |
| USB full 90 s | 59.8 | 49.5 / 63.7 | 59.3 | 31.3 / 35.6 | 36.1 / 37.7 |
| USB fullvideo 120 s | 59.5 | 58.9 / 70.0 | 59.3 | 24.3 / 29.5 | 31.5 / 39.8 |
| USB onset 40 s, first frame after each onset | | 66.7 / 75.2 | | 36.8 / 41.1 | 49.7 / 63.4 |
| Crispness MAE at rest | 0.4605% | | 0.0370% | | |

Notes:

1. **The policy stays on the smallest rung.** On this tablet `tabletUs` (receive → present) is
   ~12.8 ms at s2: 8.3 ms decode, ~4 ms compositor hold, 0.5 ms input wait. Predictions for
   other rungs scale that whole figure by megapixels (s1 ≈ 18 ms, s0 ≈ 24 ms), so neither
   passes `TAB_MAX` (13.3 ms), even at `TAB_MAX` = 1.0 × FRAME. With the policy forced to s0
   (an experiment, not kept), drag glass was 42.4 / 46.3 and 40.4 / 48.5 against 34–37 / 41–43
   at s2, at the same fps. The decode alone at s0 is 10.8 ms.
2. **ScreenCaptureKit reports the whole canvas dirty for almost every frame in this setup**,
   even when only a small view changes. A 200×60 px window changing on its own gives small dirty
   rects; the same change in front of, or inside, a large window gives 0,0,2400,1600. A
   full-display BetterDisplay overlay window sits above everything on the Sidetab display and
   is the likely cause; this was not confirmed. With the whole canvas dirty:
   - no block is ever quiet during motion, so no stills go out while video plays, and the
     static UI around a video stays at the scaled resolution (the static-region MAE above);
   - every keystroke in `typing` looks like a full-screen change, so it goes out scaled
     (E2E 25.8 / 34.9, glass 40.5 / 48.9 for those frames) and turns exact through the settle
     set ~100 ms later. The bench counts the settle frames with their original capture time,
     which gives the 140 ms p95.

   An experiment that narrowed the reported rects by comparing each frame with the previous one
   per 64 px block (reverted) brought the `video` static-region MAE to 0.42%, but it cost ~3 ms
   of CPU per frame (reads from capture surfaces are slow), and with stills now flowing during
   motion the tablet's compositor hold rose from ~4 to ~8-10 ms p50. Drag glass p95 went
   41 → 50.5 (7.6 MB of backdrop stills during a 20 s drag) and `video` 39.6 → 48.6. Typing
   did not improve: a one-tile N set still measures ~18 ms decode + ~17 ms hold, over
   `TAB_MAX`, so small changes still go scaled. Exact static UI beside moving content and the
   lowest motion latency pull against each other on this tablet.
3. **Pointer:** no regression (back to back, 31.6 / 39.7 against 34.7 / 43.0).
4. **Decoder (H0, `tools/decoder_bench.sh`):** scaled P-frame decode 11.4 / 12.1 (1632),
   10.4 / 11.4 (1440), 9.1 / 12.9 (1200); a rung switch is one IDR (~35 ms) with no reconfigure
   hitch; 4 tiles plus a primed idle scaled decoder coexist (scaled 11.6 / 12.2). A 2×1 portrait
   rung was slower than S0, so it was not added.

### Flight recorder: pipeline breakdown on Wi-Fi (2026-12-06)

Recorded with the always-on flight recorder (`tools/flight`, engine `ab1000b`) on the user's
setup: Wi-Fi, a full-display BetterDisplay overlay above the Sidetab display, hybrid on. The
workloads are the bench's (`--no-sf`), run back to back with markers; "still" is 20 s with no
input. The table is the build with the content probe (`976534c`). All values are ms,
p50 / p95. fps is frames presented per second while the workload runs. Glass is display time to
the tablet's present (no SurfaceFlinger fence on Wi-Fi). On sparse frames it is not
meaningful, because SCK's `displayTime` can predate the callback by hundreds of ms there, so read
E2E instead.

| Workload | fps | rep | queue | scale | encode | send | wire | decode | composite | E2E | glass | onsets/min before → after |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| still 20 s | 0.2 | n 100% | 0.0 | — | 8.8 / 9.8 | 0.7 / 28.7 | 12.0 / 56.6 | 11.5 / 28.3 | 35.7 / 58.9 | 68.7 / 134 | — | **24 → 0** |
| cursor only 20 s | 0 during motion | — | — | — | — | — | — | — | — | — | — | 0 → 0 (the remaining onsets are the bench window appearing/disappearing) |
| typing 20 s (8 keys/s) | 8.1 | s2 98% | 0.0 | 3.1 / 8.2 | 7.1 / 11.8 | 0.3 / 0.4 | 6.0 / 21.7 | 9.1 / 10.0 | 7.2 / 8.6 | 31.8 / 54.3 | 28.4 / 50.0 | 6 → 6 |
| scroll 15 s | 44.9 | s2 | 0.0 | 2.5 / 7.5 | 6.0 / 11.0 | 0.2 / 0.6 | 8.3 / 54.8 | 8.6 / 11.8 | 4.4 / 11.4 | 30.8 / 83.3 | 22.2 / 76.1 | (one onset per run) |
| window drag 20 s | 40.2–44.7 | s2 | 0.0 | 2.0 / 4.8 | 5.6 / 8.8 | 0.3 / 0.5 | 8.2 / 33.2 | 8.7 / 10.6 | 5.8 / 8.4 | 30.0 / 58.7 | 27.7 / 55.9 | (one per run) |
| windowed video + static UI 30 s | 49.7 | s2 | 0.0 | 2.4 / 7.5 | 5.8 / 10.9 | 0.2 / 0.4 | 5.8 / 18.5 | 9.0 / 10.9 | 5.6 / 8.0 | 28.5 / 45.6 | 21.9 / 39.1 | (one per run) |
| full-screen animation 30 s | 54.3 | s2 | 0.0 | 2.5 / 7.8 | 6.1 / 11.3 | 0.3 / 0.4 | 6.8 / 18.6 | 8.9 / 10.5 | 5.7 / 8.3 | 29.9 / 48.3 | 22.6 / 40.7 | (one per run) |

Capture → callback reads about −1 ms here (SCK's `displayTime` lands slightly after the
callback on this Mac), so it is left out. A real 1080p YouTube session was not in the
recording window. Run `flight summary --mark <text>` on one.

Findings:

1. **Why the policy left native on a still screen.** On this Mac ScreenCaptureKit reports a whole
   window as dirty for a tiny change, or for none. Chrome's window on the Sidetab display came back
   as one `[0,60,2400,1540]` rect every 1–13 s with nothing visible changing, and the bench
   panels as the whole display. These are not `unknown` (empty) reports: they are real rects
   with area class 3 and p = 4. With p = 4 the native prediction (40–120 ms tablet) fails, so
   each one started a scaled onset: 24 onsets/min on a still screen. The probe compared a luma
   grid on those frames, and **5 of 5 claimed full-screen updates had 0 changed blocks**.
   `976534c` checks such claims only at an onset and takes them to 0/min. Cursor-only motion
   produces no frames at all (the cursor is client-side). The onsets the user saw with "only the
   mouse moving" are most likely the same Chrome whole-window repaints (hover effects); not yet confirmed.
2. **Why it always ends on 1200x800.** Measured tablet time (receive → present) on Wi-Fi is
   ~16–17 ms even for s2 (decode 9 + composite hold 6–8), above `TAB_MAX` = 13.3 ms. No rung is
   ever "allowed", so the onset falls back to the last rung. s0/s1 cells read 50–110 ms
   because they are fed by isolated frames and keyframes.
3. **Typing stays soft.** With the probe narrowing a keystroke to 1–2 blocks, a native set of
   the changed tiles still costs ~18 ms on the tablet (2 tiles: decode 10–13 + hold 8, at <1 KB).
   That is no better than s2 and fails `TAB_MAX` the same way. Encoding only the probed tiles
   plus probing sparse frames in scaled mode was tried and reverted: typing stayed 94% s2. The
   fix has to be in the policy (all three ports and the vectors). Prefer native when its
   predicted tablet time is within a margin of the chosen rung's, and keep idle-refresh and
   isolated-frame samples out of the EWMA cells.
4. **Recorder cost.** The new per-frame `dec` line costs 17 µs p50 / 31 µs p95 (max 0.2 ms) on
   the engine queue, measured in-engine over 3000 frames. Socket and file writes run on a utility
   queue. Recording turns on the tablet's 52-byte PRESENTED report per frame. Its cost was not
   isolated: it is one small upstream message, and E2E/fps matched the earlier socket-client runs.
5. The "ms climbing to ~34 then dropping to 0" seen on the tablet overlay has no counterpart in
   any recorded stage: decode is flat at 9–10 ms, hold 5–9 ms, inFlight 0–1, and there is no
   backlog growth. Engine RSS was flat (123–124 MB). Wi-Fi bursts (wire 25–40 ms on 2 frames,
   every 1–3 s) are the only periodic effect.

### Key Baseline Findings

1. **VideoToolbox internal frame buffering (20–45 ms encode latency!):** `Encoder.swift` leaves `MaxFrameDelayCount` unset and never flushes, causing VideoToolbox to buffer 1–2 frames internally (~43 ms on even frames, ~20 ms on odd frames, popping pairs simultaneously). This alone causes 683 `pendingSets >= 2` skips in 60 s and caps delivered FPS at ~39 fps.
2. **USB `adb reverse` 40 ms delayed-ACK / per-tile split (`tile recv span` p95 = 39.4 ms on USB vs 10.9 ms on Wi-Fi):** `Server.swift` calls `NWConnection.send` 4–5 separate times per tile set (`DIRTY` + 4 `TILE`s). Over `adb reverse`, tile 0 arrives in ~2 ms while tiles 1–3 stall ~40 ms behind a TCP delayed-ACK / adb packet boundary, causing `TilePresenter` to wait 50+ ms (`incomplete = 71`) and delaying the next frame on the wire (`wire` p95 = 43.3 ms).
3. **`StillOverlay` redundant clears (176,400 clears / 5 s during `scroll`):** `StillOverlay.clearDirty` checks `if (stillPts[index] >= ptsUs) continue` without skipping `stillPts[index] == NONE`, so every `DIRTY` frame repaints and invalidates hundreds of already-transparent blocks on the UI thread, causing GPU texture re-uploads and `scroll` latency spikes up to 200 ms.
4. **Stills bursts during motion / transitions:** `transitions` sent 4.54 MB of PNG stills during active/transitioning periods, and `stillTick` only checks `client.backlog()` (kernel send queue), not whether motion is active or whether the USB/Wi-Fi pipe is busy.
5. **Android reader thread + MediaCodec decode skew:** `MediaCodec` decode averages 15.6 ms p50 / 24.6 ms p95 (with tiles 2 & 3 spiking to 47 ms under load), and `VideoDecoder.onFrame` runs synchronously on the socket reader thread (blocking reading of sibling tiles and pings).
6. **Periodic 10 s full keyframes on Wi-Fi:** 548 KB full keyframe sets every 10 s cause 198–320 ms Wi-Fi stalls.

### Round 2 (2026-12-06): near-native policy, rung costs, real YouTube

- **Policy (3fd450c).** Stay native when its predicted cost is within 3 ms of the rung's. Keyframes and frames after a 250 ms gap no longer feed the cost tables.
  - Glass p95 vs probe2: typing 50.0→38.1 ms, drag 55.9→46.0, video 39.0→37.8, fullvideo 40.4→37.1.
  - "near" never fired. While scaled, SCK claims the whole window (p=4), so native is predicted at 30–40 ms and typing stays 99% s2.
- **Clean per-update tablet costs** (tabletUs median):
  - s2: 15.6 ms (decode 8.8, hold 5.7);
  - s1: 18.6 ms (decode 10.6, hold 5.2);
  - 4-tile native: 30.5 ms (decode 20.2, hold 15.6).
- **Rungs.** Nothing above s2 fits TAB_MAX 13.3 ms. A "rung near the smallest" rule was tried and reverted before measuring: s1's predicted latency is about 6 ms over s2's (+2.5 tablet, +3 encode).
- **Real YouTube** (`sidetab-bench -w youtube -d 40`, 4K60 embed):
  - 53.4 fps presented, 12.7 Mbps;
  - e2e p50/p95 31.2/54.8 ms, glass 21.1/45.5 ms;
  - decode 8.9/10.7 ms, hold 5.0/8.3 ms;
  - 301 tabletBehind skips.
- **Tablet path, from code** (not measured yet; needs adb):
  - One c2.qti.avc.decoder.low_latency per tile, each fed by its own input thread. Output threads run at URGENT_DISPLAY. KEY_LOW_LATENCY, PRIORITY 0, OPERATING_RATE and the qti low-latency and picture-order keys are set, with surface output to a SurfaceTexture.
  - The compositor swaps with interval 0 and presentation time "now", so it never waits for a vsync.
  - "hold" spans: release → BufferQueue → onFrameAvailable on the compose thread → updateTexImage → a full 2400x1600 draw → eglSwapBuffers. The display present after that (the next 120 Hz latch) is not in tabletUs.

### Round 3 (2026-12-06): USB, 120 Hz, tablet stages, pipelined budget

All runs are on USB (the tablet was plugged in) with the panel verified at 120 Hz before and after each workload. Glass is the SurfaceFlinger present fence.

- **Tablet stages** for s2, p50 ms, from `adb logcat -s SidetabStages`:

  | Stage | p50 ms |
  |---|---|
  | decode | 8.2–9.5 |
  | releaseOutputBuffer | 1.1–1.4 |
  | release → onFrameAvailable | 0.9 |
  | updateTexImage | 0.5–0.7 |
  | wait | 0.8 |
  | draw | 1.6–2.7 |
  | swap | 1.0–1.6 |
  | release → swap (p95 8–9) | 4.9–6.6 |

  - SurfaceFlinger measures release → scan-out at about 29 ms p50, so most of the time after the swap is the display pipeline.
  - "hold" doubles under continuous video (8.5–9.2 ms) against drag (4.0 ms).
- **Pipelined budget (b1e00b9).** Motion stays s2 on USB. s1's predicted latency is about 49 ms, past USB's LAT_MAX of 30 ms, and the s2 stage sits at the budget.
- **Exact tile diff on whole-window claims: reverted.**
  - It cost 3–9 ms per frame on ScreenCaptureKit surfaces, against 0.35 ms on fresh IOSurfaces. Likely first-touch mapping of each new surface.
  - Drag glass p95 went 39.3 → 43.9 ms.
  - Typing still didn't go native, for two reasons. First, native tile decoders go cold while the stream is scaled: the first native sets after a scaled stretch cost about 55 ms tablet time and poison the native cells. Second, the bench's typing line sits on the tile seam and scrolls once it's full, which changes 2–4 tiles per keystroke.
- **The 120 Hz cap.** The app already asks for 120 Hz with `preferredDisplayModeId`. When `system peak_refresh_rate` is 60, the user-setting vote in DisplayModeDirector outranks the app's request.
  - Android wrote the value back to 60 (`pkg:android`, `defaultSystemSet:true`) a few minutes after it was set to 120.
  - It didn't recur over 15 minutes in the foreground, or after an app restart or a reinstall.

### Round 4 (2026-12-06): crisp-first policy, in-cutter tile skip, USB 120 Hz hold, display-pipeline study

All runs on USB (TCL TAB A1 Plus, Android 16, SM4450 / Adreno 613) with panel verified at 120 Hz. Still MAE remained `0.0269%` across all kept commits.

- **Bench typing fix (`e6f8b51`) + crisp-first motion policy (`1b4b973`) + in-cutter tile skip (`bd0caf0`).**
  - `e6f8b51`: `TypingTextView` now draws and wraps inside top-left tile 0 instead of straddling `y=midY`.
  - `1b4b973`: native stays default; leaving native requires sustained large-area motion (`>=500 ms`, `>=20` frames, `area>=0.50`) that native cannot sustain (`tab > 33.3 ms`, `enc > 20 ms`, or `lat > 75 ms` USB / `95 ms` Wi-Fi) with switch cost amortized (`80 ms / 8 frames`); once scaled, minimum dwell `3 s`, hold-up `1 s`; first 3 clean acks after any rep/rung switch warm decoders without updating EWMA; `Session` tracks per-rep idle gaps and only fires `onSkip` on real lost frames. All three implementations (Python, Swift, Rust) pass 16 vector cases (332 expectations).
  - `bd0caf0`: `TileCutter.cut()` skips bit-identical non-required tiles (`memcmp` on Y/CbCr against the previous native buffer while already locked) before copy/encode/wire/decode, avoiding the 3–9 ms standalone probe cost (`tile cut` stays `0.6–0.8 ms`).

  | Workload (USB, 120 Hz) | Base rep / fps / glass p50/p95 | Crisp policy (`1b4b973`) | + Tile skip (`bd0caf0`) |
  |---|---|---|---|
  | `typing` (8.3 fps) | 49% n / 51% s2 · 8.5 · 50.3/158.5 (s2 41.5/50.3) | 100% n · 8.5 · 51.9/60.2 | 100% n · 8.3 · **43.2/51.4** (e2e 26.7/33.8) |
  | `scroll` | 99.9% s2 · 58.6 · 43.1/52.1 | 100% n · 59.0 · 50.7/59.2 | 100% n · 59.4 · 50.4/59.0 |
  | `drag` | 100% s2 · 50.8 · 44.3/51.8 | 100% n · 50.0 · 53.8/58.0 | 100% n · 50.0 · **49.0/57.9** |
  | `video` (static MAE) | 99.9% s2 · 59.0 · 42.3/49.8 (`2.97%`) | 100% n · 59.8 · 48.2/56.6 (`0.42%`) | 100% n · 60.0 · 47.8/56.2 (**`0.43%`**) |
  | `fullvideo` | 99.9% s2 · 59.2 · 44.7/52.0 | 100% n · 59.5 · 50.7/59.8 | 100% n · 59.7 · 50.2/50.9 |
  | `youtube` | 99.6% s2 · 57.8 · 46.8/57.4 | 100% n · 56.5 · 49.8/61.4 | 100% n · 56.8 · 52.7/61.6 |
  | Switches/min | 12.0/min (48) | **0.0/min (0)** | **0.0/min (0)** |

- **120 Hz over USB (`d29cb88`).**
  - Root cause of drops back to 60 Hz: TCL's `TclRefreshRateForPenManagerImpl` drops `peak_refresh_rate` and `min_refresh_rate` to `60.0` two seconds after touch input when TCL's `fake_rate_settings=2` (Smart mode), and `DisplayModeDirector` sets `mIgnorePreferredRefreshRate: true`.
  - `app/src/adb.rs` reads and saves `system peak_refresh_rate` on USB connect, sets `120.0`, polls every 4 s to re-apply if dropped, restores original value (or deletes if unset) on disconnect/quit, and logs every set/re-apply/restore in the flight recorder (`66/66` cargo tests + live connect/drop/disconnect/reconnect verified).

- **Tablet `release -> on-screen` latency study (all experiments reverted).**
  - SurfaceFlinger diagnostic: `SurfaceView` already runs on a dedicated HWC `DEVICE/DEVICE` overlay (`SDE Pipe 75`, `RGBX_8888_UBWC`, pre-rotated `transform: 0/0/0`, `Mode:Video`, `vsync_period = 8.333 ms`), with **`SF duration = 12.333 ms`** (1.48 vsyncs) and `latch_unsignaled = 1`. Any multi-buffered swap has a ~16.5 ms median (2-vsync) floor (`sf_r2s = 15.7–17.9 ms` p50, `17.5–20.8 ms` p95; 3-vsync tail when `typing`/`drag` GPU `swap->rdy` hits 9.7–16.9 ms).
  - Reverted experiments:
    - Omit `eglPresentationTimeANDROID`: `sf_r2s` 16.0 ms (same as baseline's 15.7–17.7 ms range), no glass win.
    - `Choreographer.postVsyncCallback` + `SurfaceControl.Transaction.setFrameTimeline`: regressed all 3 workloads (`fullvideo` `sf_r2s 17.7→20.2 ms`, `glass 49.2/57.7→50.8/67.6 ms`, mostly 3 vsyncs).
    - `EGL_IMG_context_priority` (`HIGH`, granted `0x3101`): 0 ms change in `swap->rdy` (`typing` 9.6 vs 9.7 ms, `drag` 5.1 vs 5.1 ms) or `sf_r2s`.
    - `PerformanceHintManager` (ADPF): 0 ms change in `swap->rdy` (`typing` 9.6 vs 9.7 ms, `drag` 5.1 vs 5.1 ms) or `sf_r2s`.
    - `EGL_KHR_mutable_render_buffer` + `EGL_ANDROID_front_buffer_auto_refresh` (single-buffer front-buffer rendering): activates on hardware (`renderBuf=0x3085`, 1 gralloc buffer, `MAE 0.0269%`), bypassing SF's 12.33 ms queue (`0..8.33 ms` scan-out wait; `typing` GPU `glFinish` drops `12.4→4.65 ms` with 1-tile redraw, estimated ~10–12 ms lower glass). Reverted because partial-tile redraw on `RGBX_8888_UBWC` duplicated `typing` text into tile 2 in `screencap`, full-frame `glFinish` cost 12.4 ms on `typing`, physical-panel tearing on 60 fps `fullvideo` cannot be checked over adb, and `dumpsys SurfaceFlinger --latency` stops logging per-frame fences (`frame=1`).

### Stage 1A lossless regions on the tablet (2026-12-06)

USB, Mac display 60 Hz, panel 120 Hz, back to back. Glass p50/p95 in ms. Details and runs
A/B/D: `research/results/stage1a-device.md`.

| Workload | Regions off | Regions on (with hot-area cap) |
|---|---|---|
| `typing` (glass / input glass) | 40.1/45.1 · 63.8/72.2 | **27.3/35.2 · 51.0/59.6** (100% `r`, MAE 0.0108%) |
| `scroll` | 63.3/68.1 | **42.4/50.8** |
| `drag` | 48.5/57.9 | **40.6/56.3** |
| `video` | 64.4/72.2 | **39.2/47.4** |
| `fullvideo` | 65.9/73.5 | **36.8/53.4** (87.7/107.2 before the cap) |
| `youtube` | 67.5/83.7 | **38.1/54.9** |

### Motion policy: Swift to Blood (2026-12-22)

`--bench-policy 300` on a MacBook Pro M5: 300 generated sessions, 962,627 frames, median of 15 passes.
A frame is every policy call one capture makes. Both builds return the same digest, also over
3,000 sessions (9,627,287 frames), so every decision and prediction is unchanged.

| Build | ns/frame |
|---|---|
| Swift, cost tables in dictionaries (before) | 254 |
| Swift, cost tables in flat arrays (control, not kept) | 67–69 |
| Blood, flat arrays (now) | 67–70 |

- The gain comes from the flat tables, not from the language.
- It does not show in glass latency: 0.2 µs of an 8.3 ms frame.
- The engine grew from 2,457,440 to 2,473,616 bytes. A clean engine build stays at 41 s.


## Control path (Blood port, 2026-12-23)

Branch `port/control-path` (base `313f680`, merged with `blood-port`) on the TCL tablet over USB,
120 Hz panel, fake-source engine. All measurements are latency from the scripted host sample to
the tablet path; lower is better, all values in ms.

### Pointer visibility: View overlay vs SurfaceControl layer

Five interleaved rounds per condition (layer/view order alternated), 1 s per round, scripted
cursor positions at 60/120/240 Hz, idle (`SIDETAB_FAKE_STATIC=1`) and full-motion video
(`SIDETAB_FAKE_FULL_MOTION=1`, `--no-regions --no-dynamic-resolution`). Table cells are
p50 / p95 / p99 / max of sample -> apply over all samples in the five rounds; CPU is median
per-round tablet app CPU from `/proc/<pid>/stat` over the measurement window.

- **View** is the old cursor View; **Layer** is a SurfaceControl layer positioned directly from
  the reader thread.
- **SF present time is not claimed for the layer.** `SurfaceControl.Transaction` completed
  callback with `TransactionStats.getPresentFence()` (API 35+) was tried on the Android 16
  tablet; for position-only transactions the present fence is invalid (`latch=-1`,
  `SyncFence.isValid=false`) because no buffer frame is latched. The View present fence comes
  from `dumpsys SurfaceFlinger --latency`, so the two are not like-for-like and no scan-out
  number is compared here. The earlier 29.8 -> 4.4 ms claim compared View present fence to a
  layer transaction commit time and is withdrawn.
- Host engine CPU was 0.9-1.5% idle and 10.5-10.8% during video.

| Load | Rate | Path | sample -> apply p50 / p95 / p99 / max | App CPU |
|---|---|---|---|---|
| idle | 60 Hz | View | 1.46 / 2.78 / 9.55 / 12.48 | 25.4% |
| idle | 60 Hz | Layer | 1.11 / 1.80 / 4.35 / 8.80 | 20.4% |
| idle | 120 Hz | View | 1.89 / 8.92 / 10.01 / 12.38 | 41.9% |
| idle | 120 Hz | Layer | 1.09 / 1.73 / 4.80 / 10.73 | 30.3% |
| idle | 240 Hz | View | 2.77 / 5.84 / 10.81 / 14.53 | 46.1% |
| idle | 240 Hz | Layer | 0.89 / 1.53 / 6.34 / 9.81 | 38.6% |
| motion | 60 Hz | View | 1.31 / 5.65 / 9.14 / 11.90 | 42.0% |
| motion | 60 Hz | Layer | 1.02 / 1.74 / 5.08 / 12.42 | 34.6% |
| motion | 120 Hz | View | 5.02 / 7.70 / 9.84 / 12.82 | 58.1% |
| motion | 120 Hz | Layer | 0.98 / 1.78 / 4.37 / 11.42 | 46.1% |
| motion | 240 Hz | View | 3.38 / 8.93 / 13.46 / 25.10 | 63.9% |
| motion | 240 Hz | Layer | 0.96 / 2.39 / 7.08 / 12.91 | 61.5% |

Notes: at 240 Hz the View path coalesced cursor updates on the main thread (about 60% as
many applied samples as the layer even with a longer polling window); the layer applied every
sample. The View `sample -> apply` distribution is bimodal (main-thread scheduling); the layer
stays near 1 ms. Sample-count windows differ slightly because View polling runs `dumpsys` over
adb inside the short round. Optional layer prediction stays off by default and was not measured.
The View fallback remains for Android < 12 and layer failures. The tablet's touch trace
(`SidetabTouch`) was missing in the first swipe run because the socket write ran on the UI
thread and threw `NetworkOnMainThreadException`; it is now sent by the dedicated input sender
thread (see the touch entry below).

### Engine input path (local fake client)

`tools/control_bench.py` on the same machine, fake-source engine, 2 s per rate:
reader-thread injection (`rx` bytes read -> `ap` just before injection) and cursor wire time
(host send -> client receive). The baseline engine was the old engine-loop input path with the
same trace patch. Engine CPU was 5.5-7.6% of one core in both builds.

| Rate | Kind | Before rx->ap p50 / p95 / p99 / max | After rx->ap p50 / p95 / p99 / max |
|---|---|---|---|
| 60 Hz | pointer | 0.013 / 0.068 / 2.239 / 2.939 | 0.002 / 0.007 / 0.010 / 0.010 |
| 60 Hz | scroll | 0.013 / 0.036 / 1.214 / 2.580 | 0.003 / 0.005 / 0.006 / 0.007 |
| 120 Hz | pointer | 0.011 / 1.167 / 4.149 / 5.843 | 0.002 / 0.005 / 0.009 / 0.013 |
| 120 Hz | scroll | 0.009 / 0.024 / 0.070 / 1.760 | 0.002 / 0.006 / 0.009 / 0.014 |
| 240 Hz | pointer | 0.007 / 0.028 / 3.365 / 4.984 | 0.001 / 0.005 / 0.010 / 0.016 |
| 240 Hz | scroll | 0.007 / 0.467 / 4.024 / 5.720 | 0.001 / 0.004 / 0.007 / 0.014 |

Cursor wire time at 120 Hz went from p95 2.633 / max 10.709 to p95 0.515 / max 10.721 (all
239/240 positions were received). The client scripts these positions, so no pointer polling is
involved; an earlier note that credited a 1 ms poll was wrong.
All input runs had zero missing, duplicate or out-of-order actions. Run-to-run variance on the
shared machine is high, so treat small p50 differences as noise and the tail reduction as the
signal.

### Touch input (tablet)

The first tablet swipe run disconnected on touch: the input path wrote to the socket on the UI
thread and Android raised `NetworkOnMainThreadException`. Input now goes through a dedicated
sender thread (`InputQueue`, urgent-display priority, condition wake-up, no per-sample
allocation) so the UI thread never touches the socket. `tools/device_touch_test.py` ran 10 idle
and 10 full-motion rounds on the TCL TAB A1 Plus with the signed release APK and the fake-source
engine (each round: swipe, five fast taps, long press, two-finger scroll, and a swipe while the
engine is SIGSTOPped for 3 s in idle): all 20 rounds passed with one connection and zero
disconnects, no `NetworkOnMainThreadException`/`FATAL`, every host down matched by an up with no
held button, host positions within 1 px of the tablet's written positions, matching action
counts, and a complete down/up sequence delivered after `SIGCONT`. A separate `InputQueueTest`
covers move merge, control order, scroll sums and ring growth. The release build no longer
traces touch or runs test gestures, so later runs of this test and of the latency tool use the
`bench` build (release code with the test hooks).

Tablet touch latency, old app vs new app, interleaved (old/new alternating), two runs per load,
6 swipes per run, 516 matched pointer samples per run (1,032 per app and load), both locks held.
`event` is the touch sample event time, `write` the tablet socket write end, `rx` the host engine
socket read, `recorder` the host OS/recorder call (all ms):

| Load | App | event -> socket write p50 / p95 | write -> engine rx p50 / p95 | event -> recorder p50 / p95 / p99 | App CPU |
|---|---|---|---|---|---|
| idle | old | 2.056 / 2.626 | 1.012 / 1.263 | 3.080 / 3.761 / 4.725 | 41.2% |
| idle | new | 2.062 / 2.624 | 0.960 / 1.186 | 3.012 / 3.648 / 4.622 | 27.7% |
| motion | old | 2.195 / 3.170 | 0.913 / 1.453 | 3.113 / 4.234 / 5.274 | 59.8% |
| motion | new | 2.172 / 3.226 | 0.977 / 1.322 | 3.159 / 4.352 / 6.585 | 48.0% |

Bootstrap median difference (new - old) for event -> recorder: idle -0.068 ms (95% CI -0.102 to
-0.012), motion +0.046 ms (95% CI -0.009 to +0.089). The sender thread is therefore latency-neutral
(not a speed win); it is kept because it fixes the UI-thread network crash and cuts tablet app
CPU by 13.5 points idle and 11.8 points motion. The largest part of the remaining ~3 ms is
before the socket write (Android input delivery and app handling).

### Pointer rate and video pacing (tablet, 2026-12-23)

TCL TAB A1 Plus on USB at 120 Hz, bench APK, `SIDETAB_FAKE_SCENARIO=endlessvideo` (about 60 fps),
pointer scripted at a fixed rate, 3 interleaved rounds of 8 s each
(`tools/device_control_bench.py --action pointer --load video`). A rate of 1000, 500 or 250 Hz is
the most messages that 1, 2 or 4 ms polling sends for a 1000 Hz mouse. "Late" is the share of
video frames more than 25 ms after the previous one.

| Pointer | Tablet app CPU | Engine CPU | sample -> apply p50 / p95 ms | Late | Video fps |
|---|---|---|---|---|---|
| 1000 Hz (1 ms) | 150% | 14.1% | 4.84 / 12.85 | 9.9% | 57.8 |
| 500 Hz (2 ms) | 107% | 13.7% | 2.91 / 6.69 | 14.3% | 59.0 |
| 250 Hz (4 ms) | 78% | 12.8% | 1.82 / 5.81 | 11.3% | 59.5 |
| still | 42% | 11.6% | - | 1.0% | 59.8 |

Engine CPU here does not include reading the real pointer. A read-only probe of that call costs
0.18% / 0.11% / 0.07% of one core at 1 / 2 / 4 ms. The engine polls every 4 ms. With the wait for
the next sample added (uniform over the interval, computed, not measured), move -> apply p50 / p95
is 5.35 / 13.32 ms at 1 ms, 3.95 / 7.84 ms at 2 ms and 4.22 / 8.30 ms at 4 ms.

A moving pointer costs video pacing with either way of drawing it. Same setup, `--pacing-only`,
View pointer (before this branch) against the layer:

| Pointer | Tablet app CPU | sample -> apply p50 / p95 ms | Late | Video fps |
|---|---|---|---|---|
| View 250 Hz | 88% | 4.07 / 8.64 | 6.8% | 59.2 |
| Layer 250 Hz | 76% | 1.78 / 6.07 | 8.0% | 59.3 |
| View 125 Hz | 81% | 5.43 / 9.45 | 4.9% | 59.4 |
| Layer 125 Hz | 59% | 1.58 / 6.12 | 5.2% | 59.3 |

Late frames differ by less than the spread between rounds (View 250 Hz 3.4-9.4%, layer 250 Hz
6.8-9.6%). The View drew at most once per refresh and applied about half the 250 Hz positions.

### Pointer pacing against video (tablet, 2026-12-23)

TCL TAB A1 Plus on USB at 120 Hz, bench APK, 3 interleaved rounds of 10 s each. Before is the app
at `e5cc4df`, after at `e6808b2`. "Late" is a video frame more than 25 ms after the previous one.
"Apply" is host sample to the pointer transaction. "Age" is how old the sample on screen is when
SurfaceFlinger wakes (`tools/pointer_trace.py`, from Perfetto). The pointer layer has no scan-out
time, so nothing here is measured at the glass.

Video is the 60 fps `endlessvideo` scene (`device_control_bench.py --action pointer --load video
--pacing-only --perfetto DIR`):

| Pointer | Late, before -> after | Apply p50 / p95 ms | Age p50 / p95 ms | App CPU |
|---|---|---|---|---|
| 250 Hz | 8.43% -> 2.18% | 2.1 / 6.1 -> 4.2 / 8.2 | 4.6 / 8.4 -> 6.2 / 14.6 | 83% -> 76% |
| 125 Hz | 5.13% -> 1.70% | 1.8 / 5.5 -> 6.1 / 9.9 | 6.3 / 10.5 -> 8.4 / 16.7 | 65% -> 69% |
| still | 1.15% | - | - | 48% |

Real capture: the `drag` benchmark through the signed test app (region updates), with the real
pointer warped in an ellipse at 250 Hz. An injected mouse drag was not possible from the test
session (no permission to post events).

| | Late | Video buffers SurfaceFlinger deferred | Pointer updates a second |
|---|---|---|---|
| Before | 10.11% (171/1691) | 568 | 184 |
| After | 5.78% (98/1695) | 17 | 61 |
| Pointer left alone | 5.10% (86/1685) | 0 | 0 |

## 2026-12-23: original app (v0.2.0, Swift and Rust) against Blood, real tablet over USB

Real screen capture, 6 s per workload, all interleaved runs of the evening pooled (median of runs). The Blood runs are
`c0c820b` and `fb80b40`, which adds the lost update fix. Latency is from screen change to light on the tablet, in ms. The
range is the 95% bootstrap interval of the difference.

| Measure | Runs each | Original -> Blood | Difference | Verdict |
|---|---|---|---|---|
| window drag, typical | 11 | 32.5 -> 28.2 | -7.2 to +0.9 | not settled |
| window drag, slowest 5% | 11 | 37.9 -> 35.1 | -5.8 to +0.3 | not settled |
| typing, typical | 11 | 20.9 -> 17.1 | -6.0 to +0.5 | not settled |
| typing, slowest 5% | 11 | 21.1 -> 20.3 | -3.7 to +5.7 | not settled |
| scroll, typical | 8 | 44.4 -> 40.3 | -6.1 to +1.2 | not settled |
| scroll, slowest 5% | 8 | 45.0 -> 41.8 | -5.6 to +2.6 | not settled |
| full video, typical | 8 | 36.8 -> 32.9 | -6.8 to +1.2 | not settled |
| full video, slowest 5% | 8 | 38.0 -> 39.2 | -7.0 to +3.9 | not settled |
| CPU s, drag | 8 | 1.75 -> 2.36 | +0.4 to +0.7 | worse |
| CPU s, typing | 8 | 0.54 -> 0.40 | -0.2 to -0.1 | better |
| CPU s, scroll | 8 | 1.67 -> 1.25 | -0.6 to -0.2 | better |
| CPU s, full video | 8 | 1.75 -> 1.25 | -0.6 to -0.3 | better |

Frame rates are the same: 58 to 60 in motion, 8.3 while typing.
