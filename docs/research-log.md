# Research log (experiment ledger)

> Historical record. Old source paths named in the entries below (Swift, Rust and
> `windows/`) exist at commit `a7f1934`; read them with `git show a7f1934:<path>`.

Every experiment, kept or not, with its numbers, so nothing gets retried blindly.

- Results tables stay in [`benchmarks.md`](benchmarks.md) and `research/results/`; this file
  records the decision and why, and links there.
- Priorities: crisp first, then lowest latency, then a steady 60 fps; native typing is worth up
  to +3 ms of typing glass p95; the tablet is dedicated to Sidetab while it runs.

Verdicts: **KEPT** (in the product), **REVERTED** (tried, measured, removed), **DEAD END**
(do not retry without new evidence), **OPEN** (in progress or not yet measured).

Entry template:

```
### YYYY-MM-DD: title
- Hypothesis:
- Method: what changed (file, branch)
- Numbers: before → after
- Verdict: KEPT | REVERTED | DEAD END | OPEN
- Commit/branch:
- Why:
```

## Hard facts about the hardware (measured; do not re-measure)

Tablet: TCL TAB A1 Plus, Android 16, SM4450 / Adreno 613, 2400×1600 panel (natively
portrait). Mac: MacBook Pro M5.

**Decode** (run A, `research/results/stage1a-device.md`; architecture review §2.2)
- HW AVC `c2.qti.avc.decoder.low_latency`: **~8.5–8.8 ms per P-frame regardless of size**
  (Surface output; ByteBuffer 11.4 ms). It is Codec2 pipeline depth, not macroblock work.
  IDR 87–130 ms on a 1200×800 tile.
- **Decoder instances serialize on the VPU**: a 2-tile set costs twice one tile; 4 tiles
  ~17–20 ms. More, smaller tiles add latency.
- Hardware decoder sessions are exclusive: a lab run must stop Sidetab first (`c2.qti` err 12).
- HW HEVC low-latency: 8.1–8.3 ms, but **drops frames** on hover and code scroll.
- SW AVC `c2.android.avc.decoder`: ~116 ms and a 7-frame output delay even with
  `KEY_LOW_LATENCY`. **DEAD END.**
- AVC/HEVC/VP9 hardware capped at 1920×1088. AV1 software only. Not an option.
- No root (`ro.debuggable=0`): the decoder HAL cannot be patched or replaced. NDK
  `AMediaCodec` uses the same Codec2 path (same fixed cost).
- Lossless region decode (the Android region decoder, one core): typing 0.05 ms zstd, drag 0.34 ms,
  full-page scroll 20 ms zstd / 8 ms LZ4 without scroll detection, ~1 ms with it.

**Upload and present** (run B, Neon round 4)
- `glTexSubImage2D` on the Adreno 613: ~3.5 ms floor per synced call; full 2400×1600 8.7 ms;
  PBO never wins (2400×1600 13.0 ms). Fullscreen textured draw 4.5 ms.
- The SurfaceView already composes as a **HWC DEVICE overlay** (pre-rotated, UBWC, no GPU
  composition). Nothing left to gain in SF composition.
- **SF duration 12.33 ms** at 120 Hz (1.48 vsyncs); swap → present ~16–18 ms p50 for any
  multi-buffered swap (2-vsync floor).
- A full-frame `glFinish` costs ~12.4 ms on `typing`.
- At 120 Hz the panel's vsync period is 8.33 ms.

**Transport**
- USB 2.0 HS via `adb reverse`: **~35–36 MB/s** (288 Mb/s), RTT 2.4 ms p50 (raw probe).
- Wi-Fi 5 GHz LAN (raw probe): 11.1 MB/s (89 Mb/s), RTT 9.2 / 13.0 ms p50/p95.
- adbd → app is loopback TCP with Nagle on: the app must set `TCP_QUICKACK` after every
  message (step 6a) or a delayed ACK stalls sets 25–40 ms.
- Wi-Fi has ~110 receive-stall episodes per minute (radio jitter; AWDL suspected, needs root
  to disable). AirDrop "Everyone" is very harmful (41 fps); Contacts Only / Off are fine.

**Display rate**
- The panel reaches 120 Hz only if `system peak_refresh_rate` is 120 (a user-setting vote
  outranks the app). TCL Smart mode (`fake_rate_settings=2`) drops peak and min to 60
  **two seconds after a touch**. The desktop app sets 120 over adb on USB connect, re-applies
  every 4 s, and restores on disconnect (`d29cb88`).

**Mac side**
- **SCK dirty rects lie**: Chrome's window comes back as one whole-window rect every 1–13 s
  with nothing changed; a change inside a large window reports the whole canvas. A pointer
  move reports the whole display dirty. SCK has no move rects (`SCStreamFrameInfo` carries
  `dirtyRects` only).
- Reading a fresh SCK surface from the CPU costs 3–9 ms (first-touch mapping);
  `CVPixelBufferLockBaseAddress` waits on WindowServer's GPU composite (3–5.5 ms). A Metal
  64 px block diff of 2400×1600 costs ~1 ms p50 on pooled textures.
- VideoToolbox low-latency H.264: ~4 ms per tile, serialized; varies 8–17 ms p50 for 4 tiles
  between sessions. Only `Profile`, `MaxAllowedFrameQP`, `MinAllowedFrameQP` and
  `DataRateLimits` are accepted on a low-latency session; `MaxFrameDelayCount`,
  `PrioritizeEncodingSpeedOverQuality` and `MaxH264SliceBytes` return -12900.
- SCK `minimumFrameInterval` exactly 1/60 on a 60 Hz display drops early composites
  (~57 fps); ask for 1/66.
- macOS accepts a 1200×800 @ 120 Hz virtual display.
- Long tablet uptime (≈11 h, 1.4 GB swap) slows decode 19 → 26 ms; compare tablet stages only
  back to back.

## Entries (newest first)

### 2026-12-23: hold new captures until the tablet's first ack
- Hypothesis: after the capture handshake, the worst frames are still in the first 250 ms. The host does not pace before the first ACK, so frames queue while the tablet sets up its surfaces and decoder.
- Method: one set in flight until the first ACK (250 ms cap for tablets without ACKs); a REGION skipped in that window is kept and sent after 50 ms if no newer capture arrives. Also tried: keeping every skipped REGION (not only at startup), resending it at once on ACK, and no hidden prime.
- Numbers (final version against the commit before it):
  - Lab, `video_window` and `fullvideo`, seeds 22-27, 12 pairs per link, p50 / p95 ms: USB 41.0 / 46.6 → 40.9 / 47.1; Wi-Fi 51.7 / 84.8 → 51.4 / 76.3; bad Wi-Fi 66.1 / 228.4 → 64.4 / **153.1**.
  - Losses: bad Wi-Fi time-to-sharp **+12.8 ms** (95% CI 5.9 to 18.9); USB fps **-0.3** (-0.5 to -0.2). The other 8 workloads did not finish.
  - Tablet: not run for the final version. The version that kept every skipped REGION, 7 paired runs: p50 22.0 → 22.1, p95 68.5 → 49.7, p99 224 → 89 ms (pooled frames), fps +1.4, time-to-sharp **+10 ms** (1 to 20).
  - Keeping every skipped REGION and resending on ACK added 10 ms to bad Wi-Fi p50. Dropping the prime did not help.
- Verdict: **OPEN**. Not merged.
- Commit/branch: local branch `port/startup-hold`, not pushed.
- Why: large gain on the first frames, but time-to-sharp got worse and the final version has no tablet or full-workload run.

### 2026-12-23: ack pacing by time, adaptive 4 and READY instead of the limit of 3
- Hypothesis: the limit of 3 unacked sets (4 tile sets) allows only a 50 ms round trip at 60 fps, so one late swap costs a capture.
- Method: four host variants against the limit of 3: hold while the oldest unacked set is older than a window (50, 55, 60 or 66 ms); limit 4 that drops to 3 after 500 ms at the limit; `READY` from `port/tablet-ready` freeing the slot. Lab: interleaved, 6 workloads, seeds 1-3. Tablet (USB, `port/tablet-ready` app for all variants): 7 paired groups (`video_window` 3, `fullvideo` 3, `mix` 1). Accept only if fps rises and p95 does not.
- Numbers (change against the limit of 3, 95% CI):
  - 66 ms window, lab: Wi-Fi fps +3.5, p95 **+8.4 ms** (1.7 to 16.4); bad Wi-Fi fps +8.0, p50 **+1.5 ms** (0.6 to 2.7), p95 +6.7 (-2.3 to 15.3); USB fps +0.5, p95 rises on `video_window` (+5.8, 0.6 to 9.6) and `typing` (+2.4, 0.2 to 4.0).
  - 50 / 55 / 60 ms windows, lab: fps +2.1 to +5.4, but Wi-Fi p95 +4.9 to +6.6 and bad Wi-Fi p50 +1.3 to +1.9 (CI above 0 for all three).
  - Adaptive 4, lab: Wi-Fi p95 **+14.9** (2.3 to 29.2), bad Wi-Fi **+17.6** (4.0 to 33.9). Tablet `video_window` p95 **+19.1** (10.9 to 27.5).
  - READY, lab: no fps gain on Wi-Fi or bad Wi-Fi (-0.1). Tablet: fps +0.2 (-0.4 to 0.7), `video_window` p95 +3.7 (2.4 to 5.7).
  - 66 ms window, tablet: fps +1.1 (0.5 to 1.8), p95 -3.5 (-10.9 to 3.4), mostly from startup; steady USB streaming almost never hits the limit.
- Verdict: **REJECTED** (all four). The limit of 3 stays.
- Commit/branch: none (experiment code not kept).
- Why: a deeper limit buys fps on Wi-Fi only by letting frames queue, which costs latency; on USB there is little to gain.

### 2026-12-23: startup capture handshake and prime order — tablet tail stutter
- Hypothesis: the tablet's video p95 tail is startup, not steady decode: the host captures before the client's sink exists, the app's first `KEYFRAME_REQUEST` arrives after the hidden prime started, and regions queue behind the prime's first-encode warm-up. The tablet worker's 36 paired runs also saw 100 ms outliers in `video_window`, `fullvideo` and `mix` with the old and new tablet app alike, pointing at the engine or the pacing between host and tablet.
- Method: `engine/session_pipeline.blood` holds `start_capture` until the first `KEYFRAME_REQUEST` (120 ms cap) so frames are not drawn before the sink exists; with regions on and no link budget, the opening refresh `REGION` is submitted before the hidden prime so its PTS precedes the prime on the wire; pending REGION sets may queue up to 8 while the prime is encoding; `engine/session_native.blood` exposes `prime_holding`. `tools/latency_lab.py` sends `KEYFRAME_REQUEST` on CONFIG like the app's `setSink`, and `--device`/`--device-all` refuse a locked tablet like the harness scripts.
- Numbers (27 paired lab runs, `video_window`/`fullvideo`/`mix` × `usb`/`wifi`/`badwifi` × seeds 1-3):
  - Combined B−A: p95 median **−32.9 ms** (95% CI −47.2 to −1.1), p50 median +0.1 ms (CI −0.7 to +0.3), fps median −0.42 (CI −0.42 to 0.0).
  - p95 medians old → new: `video_window` Wi-Fi 107.0 → 71.2 ms, bad Wi-Fi 234.2 → 195.6; `fullvideo` Wi-Fi 223.2 → 94.3, bad Wi-Fi 423.5 → 242.7; `mix` Wi-Fi 114.1 → 73.4, bad Wi-Fi 223.5 → 193.1. USB p95 stayed within ±3.9 ms (e.g. `fullvideo` 46.4 → 48.9).
  - 494 Blood tests, Windows-target `blood check`, and all 21 `tools/stream_check.py` modes pass; lab decoding verifies 0 region/H.264/pixel/timestamp errors.
  - Real tablet (content→present USB, 3 seeds each): `video_window` p50 22.30 → 22.32 ms, p95 96.45 → 29.10 ms (median Δ −67.35, 95% CI −70.42 to −2.42), fps 57.81 → 57.39; `fullvideo` p50 21.32 → 21.29 ms, p95 46.42 → 26.78 ms (Δ −6.36, CI −20.69 to −3.51), fps 56.24 → 56.18. Startup `pendingSets` skips disappeared; `tabletBehind` startup skips rose 4 → 6 and 6 → 8 (addressed by item 2).
- Verdict: **KEPT** (lab and tablet p95).
- Commit/branch: `port/latency-lab`.
- Why: removes the duplicate startup keyframe window and keeps exact refresh ahead of the prime encode; device p95 falls 67 ms on `video_window` and 6-20 ms on `fullvideo` with p50 unchanged; the remaining startup skips are pacing (item 2).

### 2026-12-23: Windows thread roles never joined MMCSS; with the fix, MMCSS is not better on CI
- Hypothesis: `st_thread_role` never called `AvSetMmThreadCharacteristicsW` (saved-priority flag set just before the condition that required it clear), so joining MMCSS "Capture" as intended may give steadier capture, encode and send.
- Method: self test (task handle after STREAM and CAPTURE, kept over role changes, returned on NORMAL, priority restored, fallback when registration fails) fails on the old condition and passes with the fix on Windows Server 2022 and 2025. A/B with `SIDETAB_THREAD_ROLE=priority|mmcss`, engine at normal priority class, fake source, four modes, 12 interleaved rounds, idle and with one busy normal-priority process per logical processor (4 vCPU runners, software H.264; run `51344705875`). New perf stage `cap.sent` (capture to send done).
- Numbers: idle, both images: every capture-to-send, encode and frame-interval p50/p95/p99 within 1 % of each other. Loaded (85 and 80 of 96 runs, job hit 45 min; stills 6 and 4 rounds): no consistent difference. Encode p95 ms priorities -> MMCSS: 2022 classic 15.17 -> 15.83 (MMCSS worse in 9/12), 2022 hybrid 16.01 -> 15.13 (better 9/12); encode p99 2025 classic 13.87 -> 15.96, hybrid 14.75 -> 17.99 (worse 8/12). Capture to send follows encode. A third condition with load above normal priority starved the test harness and gave no data.
- Old engines: the Rust engine (`a7f1934`, `dbfbb50`) never joined MMCSS and set no thread priority (only `timeBeginPeriod(1)`); the C++ bindings at `a7f1934` already had this bug.
- Verdict: **KEPT** bug fix, thread priorities stay the default. The MMCSS path stays only until the PC benchmark has run on real NVENC hardware; remove it if that says the same.
- Not tested: real GPU, real capture under a game, other programs' network speed. Microsoft documents that MMCSS limits network receive to 10 packets per millisecond while multimedia threads run (Vista-era article; `NetworkThrottlingIndex` is 10 on the runners).

### 2026-12-23: Windows measurements for present time, GPU give-ups and the kernel send queue
- Hypothesis: the engine lacks three facts: how old a desktop present is when acquired, whether the capture GPU query ever gives up, and how much data `send` has accepted that is not sent.
- Method: perf stages `cap.present` and `cap.interval` from `LastPresentTime`; a log line when the query gives up after 100 ms; `SIO_TCP_INFO` sampled every 250 ms while sending, its peak written on the `[perf]` line (first tried as its own `[net]` line, four lines per second). Checked on both runner images with a self test (peer that does not read), a 1.2 Mbit/s reader in front of the engine, and the real capture thread on the runner desktop (WARP, 64 Hz).
- Numbers: slow reader: our backlog read 319 bytes while the kernel still held 354 KB (2022) and 466 KB (2025), about 2.4 to 3 s at that rate; the largest unsent value was 763 KB beside a backlog of 869 KB. So the backlog counts only what has not reached `send`. Real capture: `cap.present` p50 0.07 ms, p95 15.5 ms (one refresh); no GPU give-up. Cost: `SIO_TCP_INFO` 1.6 to 2.0 us per call and four per second; 15 ns per perf sample.
- Verdict: **KEPT** (measurements only; no policy change). Open: count the kernel's unsent bytes in the Windows backlog rule.

### 2026-12-23: old picture on the switch to front present (tablet)
- Hypothesis: an unfinished first copy causes it (wrong: `glFinish` before the switching swap
  gave 41 of 72 against 38 of 72 before).
- Method: `tools/present_switch_test.py --mode flip --idle-ms 1500`: new content before every
  switch, screen recording judged frame by frame, 12 switches each way per run.
- Numbers (old picture for one refresh, queue->front): before 38/72 (6 runs); picture drawn
  before the switch 16/24; written again after the swap 14/24; two extra swaps first 0/24;
  auto-refresh after the switching swap 0/24, then 0/72 on the final build (6 runs).
  Front->queue: 0/72 before and after. Switch time, median: 6 ms to front, 4 ms back.
- Verdict: **KEPT** (auto-refresh starts after the switching swap). Front stays off by default.
  Lifecycle, rotation and the overlay layer design have no valid device result.
- Commit/branch: `port/tablet-present`.
- Why: screenshots passed while the recording showed the fault; judge switches by recording.

### 2026-12-23: queue mode damage composition 6-round paired tablet test (reverted for queue)
- Hypothesis: damage-only canvas composition reduces tablet upload/composition time enough to win in
  queue mode as well as front mode.
- Method: base APK `313f680` vs queue-damage test build (reverted), same merged
  engine `03dd736`, `tools/latency_lab.py --device`, 6 rounds x 6 workloads (typing, window_drag,
  video_window, page_scroll, fullvideo, mix), 3.4 s each, base/branch order alternating by round,
  both locks held per round and released between rounds. Pair delta = branch - base; interval is
  mean +- t(95 %, 5 df) * s / sqrt(6).
- Numbers (tablet content->present ms; paired delta p50 / p95 [95 % CI]):
  - typing: +0.23 [-0.13, 0.60] / +4.06 [-0.61, 8.73]
  - window_drag: +0.45 [-1.84, 2.73] / -0.99 [-6.25, 4.27]
  - video_window: -1.32 [-3.86, 1.23] / -19.26 [-66.05, 27.52]
  - page_scroll: +0.36 [-3.07, 3.79] / -1.86 [-9.55, 5.82]
  - fullvideo: -0.10 [-2.54, 2.34] / -47.94 [-134.74, 38.86]
  - mix: +0.71 [-1.68, 3.11] / -40.95 [-77.16, -4.74] (p95 driven by base outliers; p50 flat/loss)
  - Per-run p95 was dominated by 100 ms-class outliers (e.g. video_window base 109-123 ms in 5 of 6
    rounds; fullvideo/mix similar), while p50 has no convincing gain and typing p95 is worse.
- Verdict: **REVERTED for queue**. Damage composition did not win queue present latency; queue mode
  keeps the old full direct composition, damage path is used only for front mode and the replay
  test. Buffer-age/damage-history code removed.
- Commit/branch: `port/tablet-present`.
- Why: present telemetry stops at swap and queue rendering was already off the critical path; the
  extra damage bookkeeping showed up as present-time cost. Pixel equality for both modes remains
  required.

### 2026-12-23: latency-lab tablet A/B of damage composition and front damage copy (losses first)
- Hypothesis: composing only damaged rectangles instead of the full canvas should remove tablet
  upload/compose time; front-buffer damage copies should remove the full-canvas front redraw.
- Method: merged `origin/blood-port` (`03dd736`), built the base APK (`313f680`), the
  experimental branch APK and merged engine. Ran `tools/latency_lab.py --device` on the real TCL
  tablet (USB, 120 Hz peak, scripted pixel-checked scenes, 3.4 s, one run per workload) with both locks
  around every install+run. Queue mode is the default; front mode used `-- --front-buffer`.
  Screenshot check every run: MAE 0.007-0.009 %, bad blocks 0.33 % (Android edge pill only).
- Numbers (tablet content->present, p50/p95 ms, base -> branch):
  - Losses/neutral, queue default: typing 5.17/8.02 -> 5.93/11.96; window_drag 11.27/15.91 ->
    11.38/16.35; video_window 23.68/37.17 -> 26.47/36.69; page_scroll 24.13/29.51 ->
    24.05/28.54; mix 26.08/35.42 -> 25.20/35.02; fullvideo 25.37/153.63 -> 24.00/42.68
    (p50 gain within run noise, p95 was a tail outlier in base).
  - Gain with front enabled: typing 8.93/11.46 -> **6.16/8.97**; mix p50/mean 29.29/35.77 ->
    **25.89/32.59**, but mix p95 39.09 -> 104.35 (one extra 100 ms outlier changed the p95
    bracket; p99 152.82 vs 153.05). Front is off by default and still needs camera/tearing and
    mix-tail confirmation.
  - Reverted experiment: composing queue damage straight into the back buffer (no canvas FBO
    copy) gave mix p50 26.08 -> 23.06 and window_drag 11.27/15.91 -> 9.54/14.53, but regressed
    typing 5.17/8.02 -> 5.55/12.05, page_scroll p95 29.51 -> 56.94, video_window p95
    37.17 -> 59.33 and mix p95 35.42 -> 81.48. Reverted, not committed.
- Verdict: **OPEN** (front small-damage copy is the only present-time gain; default queue path
  has losses/no clear gain; keep front default OFF).
- Commit/branch: `port/tablet-present` (this log follows `8508250`; reverted experiment not
  committed).
- Why: present telemetry stops at swap (queue) or fence (front); queue composition savings are
  mostly off that path while extra damage bookkeeping is on it, whereas the front copy/fence is
  on the path. The lab's visible model still expects the upload/compose reduction to help glass
  latency, which adb cannot measure.

### 2026-12-23: damage-only canvas composition, skipped Catmull pass, front large-damage fallback (tablet)
- Hypothesis: scissoring clear/base/still composition into the canvas FBO to the merged damage and
  copying the same rectangles in both present modes removes the full-canvas GPU passes on UI
  updates; keeping the Catmull FBO valid across unchanged scaled frames removes its repeated
  pass; front mode can stay for small damage and leave the scan-out buffer for sustained large
  damage.
- Method: `android/.../CanvasCompositor.kt`, `FrontDamage.kt`, `GlWork.kt`, `RegionBuffers.kt`;
  debug replay `ReplayActivity.kt`, JVM tests `FrontDamageTest`, `RegionBuffersTest`, and device
  benchmark `scripts/bench-tablet-present.py`. Branch `port/tablet-present`. This experiment also
  composed queue damage with EGL buffer age (reverted later; see the queue entry above); front
  mode uses the damage rectangles and falls back to queue after two consecutive frames over 25 %
  canvas damage;
  standalone coverage, resize, mode switch, keyframe/rung change, fades, copies, clearStills and
  first frame all force full damage. Mask uploads are skipped when the mask does not change;
  stacked same-width REGION rects upload as one `glTexSubImage2D`; small compressed REGIONs
  decode inline (≤ 32 KiB); decode pool and fence waiter run at urgent display priority; the
  frame path uses reusable rect lists and a preallocated buffer-age ring.
- Numbers (emulator AVD `sidetab_test`, headless SwiftShader; times not latency):
  - Replay test: 3000 random sequences, 8999 actions over REGION (rects, refresh, copies), STILL,
    DIRTY + SCALED/TILE, fade, clearStills, full-redraw switches and queue full-damage bypass;
    exact pixel equality old full-redraw vs new damage = **true**; fade mode exact = **true**.
  - GL work per frame at 2400×1600, release linear (`legacy` → `damage`; passes = full-canvas
    pixel equivalents; uploads in one call and RGBA bytes):
    - typing: 3.000 → 0.004 passes; 11,520,000 → 16,384 px; 1 call, 16,384 B (was 17,334 B with
      the redundant mask upload removed);
    - scroll: 3.000 → 0.160 passes; 11,520,000 → 614,400 px; 1 call, 614,400 B;
    - drag: 3.000 → 0.085 passes; 11,520,000 → 327,680 px; 0 uploads;
    - video: 3.000 → 0.388 passes; 11,520,000 → 1,490,944 px; 0 uploads;
    - fullvideo (queue bypass): 2.000 → 2.000 passes; 7,680,000 px unchanged; 0 uploads.
  - Catmull5 (`legacy` → `damage` passes/frame): typing 3.462 → 0.004; drag 3.460 → 0.546;
    video 3.460 → 0.849; fullvideo 2.460 → 2.460. The 1632×1088 Catmull pass A is skipped when
    the scaled frame did not change (typing steady state; one-time setup is outside the samples).
  - **Device (real TCL on USB, 120 Hz peak, scripted fake-source scenarios from the
    latency-lab engine, old = base build vs new, 5 interleaved rounds, 2.1 s per run, 0.45 s
    warmup; medians of rounds; times are real tablet numbers):**
    - `mix` queue: E2E p50/p95/p99 26.21/33.90/41.42 → **23.53/32.69/42.11 ms**; presented fps
      69.0 → 69.4; present interval p50/p95/p99 16.13/21.14/26.85 → 15.34/23.23/27.34 ms;
      median per-run intervals over two refresh periods / at most one 36/10 → 46/12 (no gain in
      evenness); SurfaceFlinger swap→visible p50/p95 17.85/24.65 → **17.65/23.22 ms**; skips
      `tabletBehind` 1–2 every run before, 0–2 after; stage `swap` p50 0.66 → 0.41 ms. New logs
      `draw` for every draw (including region uploads), old only for video sets, so `draw` p50
      0.38 → 1.21 ms is not comparable across builds.
    - `mix` front: E2E 28.08/37.84/64.35 → **24.25/33.48/35.62 ms**; fps 66.6 → 69.0; interval
      p50/p95/p99 15.61/25.77/31.80 → 15.96/22.27/28.48 ms; `FRONT_GPU` p50/p95 6.20/10.43 →
      **2.69/6.72 ms**; `rel->swap` 8.25/17.25 → 4.71/9.33 ms; skips 3–9 → 1–5 per run. New
      falls back to queue in 4 of 5 runs when mix damage exceeds 25 % twice (`front disabled:
      large damage`), old stays on the slow full redraw. One new run stayed front with E2E p50
      27.46 ms and `FRONT_GPU` 6.23/11.73 ms, so the fallback depends on whether two large
      frames occur in the measured window.
    - `fullvideo` queue (one pair): E2E 26.71/32.09/35.05 → 24.09/29.63/49.87 ms; swap→visible
      17.74/22.21 → 17.75/25.14 ms; skips 2 → 1. `fullvideo` front (one pair): E2E
      28.57/33.95/47.28 → 22.79/32.93/86.02 ms; new falls back to queue after two full frames
      (the p99 tail was worse in this single pair and needs more samples).
    - `typing` front (one pair): E2E 7.51/12.53/12.53 → 6.44/14.64/14.64 ms (14 sparse frames;
      p95 noise); `FRONT_GPU` p50/p95 3.64/8.44 → **0.82/14.01 ms** (p95 includes the post-run
      CONFIG full copy); front stayed active for the workload.
    - Picture check (default fake pattern, static pixels vs true background): queue and front
      screenshots both **0.0615 % error** outside the app's host-switch card (the card hides after
      1.28 s; script screenshots now wait 2.5 s).
    - Tearing cannot be seen over adb; the front switch and panel tearing need a 240 fps camera
      (run C). Front stays default OFF.
- Verdict: **KEPT** (queue damage path and front fallback; front default stays OFF until a real
  tablet proves it).
- Commit/branch: `port/tablet-present`.
- Why: every damaged pixel now costs only the clipped composition and copy; full redraws remain
  available through `fullRedraw` and the legacy path and are pixel-identical.

### 2026-12-23: fixed frame-period present timestamps (reverted)
- Hypothesis: setting `eglPresentationTimeANDROID` to a fixed 1/60 s grid removes the 1-3-1-3
  vsync pattern on a 120 Hz panel.
- Method: `CanvasCompositor.presentTargetNs` target grid with idle stall resync; tablet A/B on
  the scripted `video` scenario (old build vs new build with the grid), 2.1 s, same engine.
- Numbers (USB, 120 Hz): old vs grid — frames in window 165 vs 165; present interval p50/p95/p99
  16.67/33.49/71.0 vs 16.77/34.34/70.97 ms (no smoothing); frames whose SurfaceFlinger scan-out
  was within 60 ms of the swap 120/165 vs 26/165, p50 swap→visible 17.8 vs 50.3 ms (the grid
  drifted ahead of a slightly faster scene and held buffers in SurfaceFlinger). Reverted.
- Verdict: **REVERTED** (restored `eglPresentationTimeANDROID(swapStartNs)`; smoothness still
  OPEN for a vsync-phase-aware or front-mode pacing design).
- Commit/branch: `port/tablet-present`.
- Why: lowest latency wins; a free-running target grid can only delay frames relative to now.

### 2026-12-23: front switching rebuilt on the pointer-pacing tree (tablet)
- Hypothesis: front mode fits the current queue path as a small change, and leaving front needs an
  extra swap before the large frame is drawn (a review finding: that frame lands on screen).
- Method: merged `origin/blood-port` (`26b6e05`); took its compositor and re-added only the switching
  rule, the auto-refresh order and damage-only composition in front. `present_switch_test.py`
  `flip --idle-ms 1500`, `switch`, `lifecycle` and `auto` (the app's own rule, no forced switch).
- Numbers: with the extra swap, front->queue showed an older picture for one refresh in 11 of 12
  switches (2 runs of 2); without it, 0 of 12 (2 runs). Queue->front 0 of 12 in all four.
- Verdict: extra swap **DEAD**. The leaving frame is composed off screen and copied instead: built,
  not yet run on the tablet.
- Also removed, as they showed no queue gain: inline region decode, merged uploads, urgent decode and
  fence priorities, the Catmull and mask-upload skips, and the pixel replay harness that needed
  compositor hooks (last at `abd9267`).

### 2026-12-23: Windows GPU load fields, 20-round loss re-measure, 60 fps scripted source
- Hypothesis: the apparent 10 % old vs 0 % new GPU load was a counter fallback, not engine work; most old-vs-new losses were fixed by `port/bench-ab`/`port/latency-lab` already in `blood-port`; the old fake source hides pacing with its 30 Hz clamp and 7/40-tick pause.
- Method:
  - Audited every raw field in engine runs of package run `51303268605`: old had only `gpu.total_util_*`, new only `gpu.process_util_*`; new also had two transient PDH notes. Fixed in `9bdcbcb`: `GpuSamplerThread(pid=...)` snapshots the engine process tree by PID each 0.2 s, records process + children and whole-machine values in every run, marks missing per-PID samples with `process_visible=false` and `process not visible to the counter`, never substitutes total for process. `read_windows_bench.py` prints separate process and whole-machine columns; `read_tests.py::test_gpu_like_with_like` covers one visible side.
  - Package rebuilt from merged `blood-port` (`63ae073`, new engine `6b110fa8…`) and tested on WARP in run `51310935567` (all 7 parts OK, artifact `17652924808`, zip SHA-256 `2ca5b440…`). GPU: both engines record only whole-machine totals (~9–10 % avg) on WARP; both report `process not visible to the counter` (old never creates a D3D11 device; new does not appear after the software-adapter probe skip).
  - 20 interleaved rounds per mode, old/new and old/old control, exact package harness (`bench_runner.run_engine_once`, 2400×1600, `--no-cursor`, `--no-idle-refresh`, 4 s): runs `51314989826` artifacts `win-losses-package-*`. Old/old control median noise: pacing p95 ±0.3 ms, first frame −1.8..+0.4 ms, hybrid steady memory +0.06 MB; tiled steady −0.20..+0.25 MB. (`tools/engine_compare.py` was not used for tiled/classic/stills because its probe args leave probe default canvas 1920×1200 instead of package 2400×1600; the initial run was discarded.)
  - 60 fps scripted source (`caret_spinner`, `mix`; 10 rounds new-only; run `51316099877`) and working-set trace (50 ms sampling of RSS/private/threads, 4 rounds per mode; run `51317419133`/`51317884101`).
- Numbers:
  - Before (run `51303268605`, 3 rounds) → after (run `51314989826`, 20 rounds; old after in parentheses): pacing p95 hybrid 58.78 → 34.55 ms (old 35.82, CI new-old −2.54..−0.47), stills 58.49 → 34.96 (old 35.72, −0.98..−0.08); first frame hybrid 103.06 → 64.76 (old 113.99, −70.7 CI), tiled 104.61 → 77.21 (old 77.53, noise), classic 96.70 → 64.05 (old 63.82, noise), stills 92.10 → 63.54 (old 65.71, noise); first still stills 330.74 → 247.73 (old 264.33, −16.1), hybrid 294.66 → 199.88 (old 209.72, −9.4); peak memory hybrid 284.46 → 228.39 MB (old 231.45, −2.96), stills 237.25 → 188.20 (old 190.30, −2.32). Perf stages explain it: `t0.vp` 8.8→3.7 ms, `set.encode` 16.1→11.3 ms, hybrid scaled `t100.total` 81.7→28.4, `cap.still` 2.3→0, `still.read/png` 0.0.
  - Remaining real (small, below 3 % gate floor): steady memory hybrid +2.21 MB (CI +1.98..+4.52, floor 6.35), stills +1.73 (CI +0.65..+2.73, floor 5.15); classic/tiled peak/steady +0.5–0.75 MB. Trace: new engine enters ready at 10.64 MB RSS / 11.2 MB private vs old 8.66 / 1.9 (+1.98 MB; executable 3.08 vs 2.57 MB, extra MSVCP140/VCRUNTIME140_1 imports and one more thread); RSS is flat after the first second through 4.5 s, no growth/leak; old transient still buffers explain its 7–15 MB higher peak. A local `--opt s --lto full` build is 2.59 MB (vs 3.08 MB). Residual pacing: tiled p95 +0.24 ms (within old/old CI), hybrid p50 +0.05 ms; fps within 0.04.
  - 60 fps scripted (`caret_spinner`): p50/p95/p99 16.63/17.36/18.04 ms classic, 16.62/17.45/18.02 tiled, 16.62/17.53/18.84 hybrid, 16.62/17.54/18.18 stills; ~60.9 active fps. `mix`: classic 14.45/24.14/35.75, tiled 15.36/29.17/33.42, hybrid 17.00/30.79/52.75 and 48.3 active fps, stills 14.73/24.24/36.30 (WARP software H.264; source stops at tick 144, so full-4s fps is not meaningful). Old Rust fake source is fixed to 30 Hz + pause; it cannot run the scripted source, so an old/new 60 fps row is not available without altering old.
- Verdict: **KEPT** (GPU field fix in package; `port/bench-ab` changes removed all major losses; residual steady working-set delta is startup footprint, not a leak; no Blood engine change made).
- Commit/branch: `port/win-losses` (`9bdcbcb`, `63ae073`, `0421372`, `e561be3`; package artifact `17652924808`).
- Why: the old-vs-new losses in the `313f680` engine were already fixed by streamed PNG stills, lazy scaled encoders, early bind/identity cache, software-adapter probe skip and smaller working set in `port/bench-ab`; the 60 fps scripted source confirms pacing was hidden by the old 30 Hz fake source; steady memory is static binary/CRT/thread working set and stays flat.

### 2026-12-23: latency lab — closed loop, model check and real-tablet judge
- Hypothesis: a simulated tablet speaking the real protocol, decoding the real payloads and using measured stage constants can score the real engine per workload/link; the device can calibrate the model and then judge changes.
- Method: `tools/latency_lab.py`, `tools/lab_scene.py`, `tools/lab_model.py`, `docs/latency-lab.md`, scripted scenes in `engine/lab_scene.blood`. Offers hybrid + zstd regions + PNG stills; decodes zstd/lz4/raw REGION, PNG stills and H.264 with PyAV; verifies pixels and the 48-cell pixel timestamp against a scene mirror; models the 120 Hz tablet (8.6 ms serialized P decode, region upload floor, 4.5 ms video compose, 12.33 ms SF + vsync scan-out) and FIFO links (USB 36 MB/s 2.4 ms RTT, Wi-Fi 11.1 MB/s 9.2/13 ms + 110 stalls/min, bad Wi-Fi 7 MB/s 16/54 ms + 170 stalls/min). ACKs and PONGs return at modeled times so pacing and link meters stay closed loop. `--compare A B` interleaves builds with paired confidence intervals; `--device` runs the real tablet under the harness locks and `--device-all` locks per run.
- Numbers:
  - Full default set (10 workloads x 3 links, 3.4 s, seed 1): 146 s; USB visible p50 23.8-48.1 ms on 60 fps motion (typing 25.0/27.0, caret_spinner 23.8/28.5, page_scroll 39.8/45.3, window_drag 29.2/33.1, video_window 41.9/44.0, fullvideo 40.4/46.6, app_switch 48.1/53.6, long_still 89.7, mix 41.6/47.7); Wi-Fi tails 48-224 ms; bad Wi-Fi 34-431 ms. Exact after motion stops 24-41 ms lossless, 148-206 ms for video/scroll/mix. Engine CPU 1.7-4.5 ms per shown update on 60 fps workloads (0.3-35 on sparse ones, includes startup).
  - Model vs `night-0607-final` USB 120 Hz measured glass p50/p95: typing 23.9/28.4 vs 24.3/32.0; caret_spinner 23.9/28.2 vs 18.2/18.7; page_scroll 41.3/44.4 vs 41.4/49.2; window_drag 28.5/32.5 vs 36.2/52.5; video_window 40.2/44.0 vs 38.9/47.1; fullvideo 39.7/45.9 vs 37.0/45.7. Model overestimates small lossless regions (+5.7 ms spinner) and underestimates drag/tails; no OS/WindowServer jitter beyond link/panel.
  - Real tablet, same engine/content, content->present (swap) sim/device p50: typing 7.6/5.0, caret_spinner 7.7/8.5, page_scroll 23.7/25.0, window_drag 12.6/9.4, video_window 24.0/28.3, fullvideo 23.9/23.8. Device p95 tails video_window 114.6 vs 30.3, fullvideo 50.9 vs 29.9 ms; device skips 5-8 video updates vs 1-2. Screenshot MAE 0.007-0.01%, bad blocks 0.33% (edge pill). Exact after stop device 148-169 ms on scroll/video (sim 158-206); typing 4.8 ms present. Same-seed typing repeat p50 24.52/24.01 ms.
- Verdict: **KEPT** (lab; model tails marked OPEN / needs device).
- Commit/branch: `port/latency-lab`.
- Why: largest avoidable waits ranked by the lab: (1) 100-220 ms lossless convergence after motion stops (100 ms settle/timer + 25 ms poll, final skip not retried); (2) fixed tablet present pipeline (swap->scan-out ~16-17 ms + upload/compose 4-6 ms); (3) video decode/encode 8.6+4.6 ms and device queue tails; (4) 3-unacked pacing loses 1-4 fps and causes tabletBehind skips; (5) capture->encode start 1.2-1.9 ms; (6) startup/keyframe 50-110 ms; (7) big lossless region decode 7.5-8.6 ms.

### 2026-12-23: scripted fake source at 60/120 fps with reused surfaces
- Hypothesis: the old fake source delivered ~24 fps nominal because it copied a 15 MB BGRA frame per step and slept a full interval after the work; pre-rendered scenes updated into reused frame surfaces with absolute deadlines will deliver 60/120 fps at ~0.1-0.8 ms source cost.
- Method: `engine/lab_scene.blood` (ten deterministic scenes; 48-bit pixel timestamp plus per-block tick stripe cells so every bar block changes every content change), `engine/fake_source.blood` (`run_lab_capture`, 8-slot frame ring, dirty-rect catch-up from a 16-batch history using new `st_frame_update_bgra`/`st_frame_refs`), macOS `engine/native/mac/frame.m` (refs also count CVPixelBuffer retains by async encoders), Windows `engine/native/win/frame.cpp`, `engine/session_pipeline.blood` env `SIDETAB_FAKE_SCENARIO`/`SIDETAB_FAKE_SEED`; old pattern unchanged. Absolute tick deadlines from start clock; generator updates only dirty rectangles from pre-rendered pages/tiles.
- Numbers: caret_spinner 2 s: 59.98 fps at 60 Hz, 120.19 fps at 120 Hz; source overhead (stamp to frame post) p50/p95 116/154 us at 60 and 116/129 us at 120. 3.4 s workloads USB: fullvideo 58.3 fps (source overhead p95 <1 ms), page_scroll 60.0, typing 7.9 keys/s, all scenes verified pixel-exact lossless and H.264 timestamp exact (0 errors after counting CVPixelBuffer retains and FIFO link arrivals in the lab).
- Verdict: **KEPT** (`0927787` on `port/latency-lab`).
- Why: the old pattern is retained for existing tests; scripted content is deterministic from tick/seed and costs ~0.2-0.8 ms per frame; frame reuse needed the CVPixelBuffer retain check so async H.264 encodes never read a rewritten surface.

### 2026-12-22: Swift and Rust research prototypes retired; region corpus benchmark in Blood
- Hypothesis: the architecture-review prototypes answered their questions and their code can be
  recovered from git; only the corpus codec benchmark stays useful for future measurements.
- Method: removed `research/metal-diff/diff.swift`, `research/still-shadow/compare.swift`, and the
  Rust `research/region-codec` (`Cargo.toml`, `Cargo.lock`, `src/main.rs`); ported the corpus
  benchmark to `tools/region_codec/` (Blood, using `sidetab.region_codec` and
  `sidetab.region_decode` from `core/`) and moved the corpus sources and renderer to
  `tools/region_codec/{corpus-src,render_corpus.sh}`. `research/decode-lab/run.sh` now builds the
  Blood tool for `android-arm64` instead of Cargo.
- Numbers:
  - Still-shadow diagnostic: 146–148 of 950 blocks differ, max 215; `captureSampleBuffer` matches
    the SCStream (0 diff). Fix is in the engine; full evidence in
    `research/results/shadow-ring-2026-12-06.md` and the 2026-12-06 entry below.
  - Metal diff prototype: pooled surfaces p50 0.959 / p95 1.033 ms, new surface every frame p50
    1.154 / p95 1.589 ms at 2400×1600 (600 diffs, commit+wait+readback); full file
    `research/results/metal-diff-m5.txt`. Production uses the Metal diff; the CPU prototype is
    superseded.
  - Region codec corpus (same rendered corpus, M5): Blood tool reproduces dirty area and raw
    packed bytes exactly (9 rows; e.g. typing 0.001/0.002 Mpx and 3.0/4.5 KB; pagescroll40
    1.543/1.609 Mpx and 4520.2/4713.0 KB). Blood `lz4 KB / zstd KB` p50 vs Rust one-shot payload
    p50: typing 0.6/0.4 vs 0.5/0.4; hover 5.8/3.9 vs 5.2/4.0; drag 6.3/3.3 vs 5.2/3.7;
    codescroll 279.4/165.0 vs 232.5/144.8; codescroll-scroll 7.3/4.7 vs 6.4/4.7; pagescroll8
    520.9/284.4 vs 424.0/220.5; pagescroll8-scroll 5.3/3.7 vs 4.7/3.7; pagescroll40
    511.0/284.5 vs 418.0/224.6; pagescroll40-scroll 17.0/9.8 vs 14.1/10.3. The scroll win is
    unchanged: pagescroll40 zstd 284.5→9.8 KB, lz4 511.0→17.0 KB. Blood sizes are full production
    REGION messages chunked at `HOST_CHUNK_RAW` = 256 KiB, so large frames pay chunk restarts and
    headers (and Blood's own LZ4/zstd encoders differ from `lz4_flex`/libzstd); ratios and the
    codec ranking agree. The tool keeps the study's 16 px dirty grid, finer than the 64 px wire
    grid, so its decode run calls `region_decode.decompress_chunks` + the reference blit rather
    than the wire parser. Blood `decode` timings (p50 ms, LZ4/zstd): pagescroll40 ~2.9/2.1,
    pagescroll40-scroll ~0.10/0.08; Rust decode was 2.19/5.58 and 0.09/0.41 ms (its zstd was
    ruzstd). QOI/PNG/xor/zstd-3 study
    codecs were not ported: the result already showed PNG 2–4× larger than zstd-1 and slower, QOI
    no advantage, XOR not worth a mode, and zstd-3 not used in the product.
- Verdict: **KEPT** (findings in production; corpus benchmark ported to Blood).
- Commit/branch: original Rust `research/region-codec` last at `cebaa66`; metal-diff
  `research/metal-diff/diff.swift` last at `cebaa66`; still-shadow
  `research/still-shadow/compare.swift` last at `75f99a0`. Results stay in
  `research/results/{region-encode-m5.md,region-decode-m5.md,metal-diff-m5.txt,shadow-ring-2026-12-06.md}`.
- Why: Swift/Rust port cleanup; the corpus benchmark remains useful for evaluating new UI
  corpora and codec settings against the production core.

### 2026-12-07: Stage 7 validation — Wi-Fi 5 GHz link budget and rung governor (spec 05 §9)
- Hypothesis: spec 05's link meter, token bucket, chunked settles, progressive refresh and rung governor stop Wi-Fi collapse on `youtube`, `scroll`, `drag` and `fullvideo`.
- Method: `night-0607` (`c2b4559`), real 5 GHz Wi-Fi (5220 MHz, 120 Hz panel, `ADB=/usr/bin/false` + `adb reverse --remove-all`), all 6 workloads back to back, plus post-restart SF glass check on `typing` and `youtube`.
- Numbers (vs `0d52673` Wi-Fi regions ON):
  - `youtube`: uFPS `23.0 → 46.5` (beats regions-off 45.5), max backlog `7.6 MB → 15.1 KB`, backlog skips `366 → 0`, max glass `2.25 s → 265.6 ms` (p50/p95 `48.7/90.2 ms`, target ≤ 300 ms max), settle max `7,385 KB → 268.9 KB`; post-youtube recovery settled 950 blocks (`894.8 KB`) in 9 chunks over `424.9 ms` with 0 backlog skips.
  - `scroll`: `46.8 → 50.4 uFPS` (`39.5 → 14.4 Mbps`, maxBL `37.3 KB`, settles `60.7/121.7/150.9 KB`); `drag`: `38.4 → 40.9 uFPS` (`25.9 → 5.4 Mbps`, 0 split captures vs 78%, maxBL `133.2 KB`, settles `5.6/22.7/268.8 KB`); `video`: `54.0 → 55.8 uFPS` (`2.8 KB`); `fullvideo`: `39.2 → 50.7 uFPS` (`6.0 KB`); `typing`: glass `32.5/58.3 ms` (`100% r`, 0 skips, MAE `0.3970%` pill-only).
  - Bugs found: `LinkMeter` (`LinkBudget.swift`) got no `waited` samples from `NWConnection` and idle-grew to the `300.0 Mbps` ceiling within ~20 s (`backlogLimit = 1,465 KB`, `encMbps = 50 Mbps`, `overflow = 0`); `RungGovernor` stayed at rung 0 (`rungs = []`) because `Session.swift:3048` only feeds `onSkip` in `skipScaled`, missing all 394 `tabletBehind` skips in `processRegionFrame` (`Session.swift:2332-2339`).
- Verdict: **OPEN** (chunked settles + `exclusive` **KEPT**: Wi-Fi collapse is gone; meter ceiling & `processRegionFrame` skip wiring need fixes).
- Commit/branch: `night-0607` (validation on `c2b4559`).
- Why: chunked settles and `exclusive` eliminated the 7.4 MB settle spikes and 7.6 MB backlog, but the link meter and rung governor never actually governed the encoder or video rung.

### 2026-12-07: Stage 6 validation — front buffer (spec 02)
- Hypothesis: offscreen `canvasFbo` + scissored damage-rect copy in `EGL_SINGLE_BUFFER` eliminates Neon's UBWC tile-2 typing duplication and cuts typing glass p50 by ≥ 8 ms with `FRONT_GPU` p95 ≤ 2 ms.
- Method: `night-0607` (`c2b4559`), USB 120 Hz, temporarily enabled `front_buffer: true` (`present:"front"`, `copy=damage`, `renderBuffer=0x3085`), ran `typing --crispness`, `drag`, `scroll`, `youtube`, inspected mid/idle screencaps and `SidetabStages`, then restored `front_buffer: false` (`present:"queue"`). Also fixed 4-channel RGBA PNG slice bug in `tools/frontdup_test.py:224`.
- Numbers (queue → front):
  - Duplication: **0** Tile-2 duplication in live `typing_mid.png` / `typing_idle_tab.png` (`MAE=0.3970%`, `badBlocks>16=3/950` pill-only, identical to queue). `frontdup_test.py` (`--es selftest frontdup`) cannot run on the release APK (`DebugHooks.kt:46` is debug-only; R8 strips `FrontDupSelfTest`).
  - Latency & GPU: `FRONT_GPU` = `11.84/12.03 ms` on `typing`, `12–21 ms` on motion (target ≤ 2 ms); `typing` glass `24.2/31.8 → Glass* 28.2/33.6 ms` (+4.0/+1.8 ms, E2E `10.5 → 21.9 ms`); `drag` `42.7/51.6 → 47.9/59.0 ms` (`42.4 uFPS`, skips `2 → 71`); `scroll` `47.6/59.2 → 52.9/61.0 ms` (`49.8 uFPS`, skips `54 → 187`); `youtube` `46.1/55.5 → 48.2/60.5 ms` (`45.4 uFPS`, skips `207 → 424`).
  - Teardown bug: `CanvasCompositor.kt:482-486` calls `eglDestroySurface` without `FrontBuffer.apply(..., false)`, leaving SurfaceView stuck in 120 Hz auto-refresh across reconnects in `queue` mode until `MainActivity` restarts.
- Verdict: **OPEN** (keep default OFF; duplication fixed, but `CanvasCompositor.kt:612-614` still renders full 2400×1600 `drawBase`/`drawStill` into `canvasFbo` every frame and teardown leaves auto-refresh sticky).
- Commit/branch: `night-0607` (validation on `c2b4559`).
- Why: full-canvas offscreen FBO composition (~11.8 ms on Adreno 613) plus fence wait delays `PRESENTED_ACK`, starving host pacing and offsetting the SF queue bypass.

### 2026-12-07: Stage 5 validation — adaptive 120 Hz capture (spec 03)
- Hypothesis: 120 Hz virtual display with `RateGovernor` cuts typing input glass by ≥ 6 ms without regressing `drag` or `video`.
- Method: `night-0607` (`c2b4559`), USB 120 Hz, back-to-back `high_refresh: true` (`displayHz:120, adaptive:true`) vs `false` (`displayHz:60`) on `typing`, `drag`, `video`.
- Numbers (60 Hz → 120 Hz adaptive):
  - `typing`: input glass `49.3/56.3 → 45.1/55.6 ms` (−4.2/−0.7 ms, misses −6 ms target); `disp->scan` glass `24.2/31.8 → 32.6/40.5 ms` (+8.4/+8.7 ms, `diffUs 1.50 → 5.01 ms`); **2 spurious `slow` switches** (`why="hot"`).
  - `drag`: glass `42.7/51.6 → 48.1/64.1 ms` (+5.4/+12.5 ms), E2E `28.5/37.2 → 40.3/49.4 ms`, `44.3 → 59.2 uFPS`, `tabletBehind` skips `2 → 188` (+140 `coalesced`), `packUs 1.33 → 5.41 ms`, `cap->enc p95 0.09 → 8.30 ms`.
  - `video`: glass `40.2/48.7 → 46.5/62.8 ms`, `57.7 → 52.4 uFPS`, `cap->enc p95 16.13 ms`.
- Verdict: **OPEN** (keep default OFF; regresses `drag` and `video`, typing triggers `hot` switches).
- Commit/branch: `night-0607` (validation on `c2b4559`).
- Why: frame-count `hotMin=5` (`RegionPlanner`) trips `Session.swift:2663` (`regionMotion`) on 5 keystrokes in one block; `deferredRegionFrame` queueing + 120 Hz WindowServer GPU contention + pushing lossless `drag` to 59.2 fps overload the tablet.

### 2026-12-07: Stage 4 validation — region COPY for scroll and move (spec 04)
- Hypothesis: Metal shift detection + GPU COPY keeps `scroll`/`hscroll`/`drag` lossless (`compBytes < 20 KB` scroll, `≤ 50 KB` drag) without regressing glass.
- Method: `night-0607` (`c2b4559`), USB 120 Hz, `scroll`, `hscroll`, `drag` back-to-back COPY ON vs `SIDETAB_REGION_COPY=0`, plus `--check-region-copy` and live integer-pixel / static-window / zero-gap `CGImage` scroll probes.
- Numbers (COPY OFF → COPY ON):
  - `scroll`: glass `43.7/47.4 → 47.6/59.2 ms` (+3.9/+11.8 ms), `58.5 → 56.7 uFPS`, skips `17 → 54`, `cap->enc 3.4/5.3 → 8.9/12.0 ms`, `99.7% s0`, **0 copies**.
  - `hscroll`: glass `42.0/50.7 → 45.4/62.1 ms` (+3.4/+11.4 ms), `50.2 → 48.1 uFPS`, `cap->enc 2.0/4.9 → 6.5/10.4 ms`, **0 copies**.
  - `drag`: glass `37.1/53.3 → 43.7/52.7 ms` (+6.6 ms p50), `compBytes 125.1 → 117.8 KB` (`43.3 Mbps` vs `61.5` baseline), **0 copies** (`detectUs 1.73/4.19 ms` wasted on 908 frames, 601 `verifies=1`).
  - Live zero-gap `CGImage` probe (`clean-3`): **1 copy** (`2.96 Mpx`, `shift=(0,32)`) on frame 1, then **0 copies** and 154 `s0` frames.
- Verdict: **OPEN** (regression; `--check-region-copy` passes synthetically, live COPY fails and adds +4.5–6.7 ms/frame overhead).
- Commit/branch: `night-0607` (validation on `c2b4559`).
- Why: (1) `RegionCopyDetect.swift:96-97` skips `voteProbes` when `previous.ratio >= 0.8` even after `verify(previous.shift)` fails; (2) `RegionCopy.swift:198-205` + `RegionCopyDetect.swift:62` exclude unchanged blank rows between text lines with `gapRows: 0` and return `nil` above 64 rects; (3) `Session.swift:2401` runs COPY detection on already video-owned frames; (4) `Workloads.swift:635, 670` use fractional sub-pixel float scroll offsets.

### 2026-12-07: Stage 3 validation — typing crispness with a spinner (`stickyMin = 16`)
- Hypothesis: `stickyMin = 16` releases small continuously-animating regions (spinner/caret) from sticky video ownership after an app switch so typing stays 100% lossless.
- Method: `night-0607` (`c2b4559`), USB 120 Hz, standalone `typing` (20 s) plus new `typing-spinner` workload (`tools/bench/Sources/sidetab-bench/Workloads.swift`: warmup full-canvas flash forcing `s0` video, then 60 Hz 2-block corner spinner + 120 ms typing).
- Numbers:
  - `typing-spinner`: warmup flash forced 5 `s0` frames (`118→105 KB`); `stickyMin=16` released on frame 1 after flash; measurement window **100.0% lossless** (`1,154/1,154` captures `rep r`, **160/160 keystrokes lossless**, 0 `s0`, 0 skips), glass **`17.8/25.9 ms`**, `decode 0.21/0.45 ms`.
  - Standalone `typing`: **100.0% lossless** (`162/162`), glass `27.1/32.2 ms` (baseline `24.5/32.8 ms`), input glass `50.2/57.0 ms` (baseline `49.0/57.5 ms`), `badBlocks>16 = 3/950` (pill-only).
- Verdict: **KEPT.**
- Commit/branch: `night-0607` (validation on `c2b4559`).
- Why: completely breaks the `exclusive` + sticky video latch on real hardware.

### 2026-12-07: Stage 2 validation — shadow ring and stills after window move & settle
- Hypothesis: `captureSampleBuffer` stills and lossless REGION settle leave zero drop-shadow ring after moving windows settle.
- Method: `night-0607` (`c2b4559`), USB 120 Hz: `drag` (15 s → 1.5 s settle, regions ON) plus a moving-then-settling titled shadowed `NSPanel` over macOS wallpaper (4 s drag → 1.8 s settle), comparing Mac `screencapture -x` vs tablet `adb screencap` per 64 px block in both regions ON and `regions: false` (stills) modes.
- Numbers (ring max diff before → after): `215` → **`2`** (`drag` idle, 174 ring blks, `>16=0`), **`7`** (titled window over wallpaper, regions ON, 180 ring blks, `>16=0`, 0 stills), **`9`** (titled window over wallpaper, regions OFF, 15 `captureSampleBuffer` PNG stills, 180 ring blks, `>16=0`). Non-ring diffs only Android edge pill (`81–82`) and blinking text caret (`37`).
- Verdict: **KEPT.**
- Commit/branch: `night-0607` (validation on `c2b4559`).
- Why: both regions settle and fallback PNG stills match the Mac's native window shadows and rims after motion.

### 2026-12-07: Stage 1 validation — V1A-3 checkerboard (`exclusive`) on USB
- Hypothesis: one-capture-one-path (`exclusive`) eliminates 64×64 two-frame checkerboard tearing in `fullvideo`, `video` and `youtube`.
- Method: `night-0607` (`c2b4559`), USB 120 Hz, `fullvideo` (20 s), `video` (20 s), `youtube` (30 s) with traces and mid-motion screencaps; verified vertical bar alignment across all 25 64 px row bands and block diff map on `video_mid`.
- Numbers (vs `0d52673` USB regions ON):
  - Two-frame 64×64 mismatches: **0/25** vertical bar bands in `fullvideo_mid.png` (all 4 boxes `#607`, bar `x=594..595` top to bottom); **0** dual-emitted captures (`blocksL>0 & blocksV>0`) across all 3 workloads (was 96% `fullvideo`, 78% `youtube`); **0** unexpected static blocks in `video_mid`.
  - `fullvideo`: `43.9 → 52.1 uFPS`, glass `35.1/51.9 → 37.7/54.1 ms`, skips `346 → 234`, maxBL `8.1 KB`.
  - `video`: `57.4 → 57.7 uFPS`, glass `44.1/45.1 → 40.2/48.7 ms`, maxBL `60.3 KB`.
  - `youtube`: `50.8 → 51.3 uFPS`, maxBL `3.7 MB → 20.6 KB`, glass `36.8/53.4 → 46.1/55.5 ms` (+9.3 ms p50 partly from Stage 4 `cap->encStart 8.9 ms` COPY-detect overhead and absence of fast dual-emit `r` samples).
  - Remaining pacing issue: `regionSettleTick` (`Session.swift:2748`) fires 534 times in `fullvideo` and 386 times in `youtube` during active playback, consuming `maxUnackedSingle` pacing slots (234 / 207 `tabletBehind` skips, capping uFPS at ~51–52 vs 59 regions-off).
- Verdict: **KEPT** (V1A-3 checkerboard fixed; mid-video settle pacing + COPY-detect overhead tracked OPEN).
- Commit/branch: `night-0607` (validation on `c2b4559`).
- Why: frame coherence is restored on USB; remaining uFPS gap vs regions-off is caused by `regionSettleTick` competing for pacing slots during active video.

### 2026-12-06: Windows perf round 2 (Neon, `windows-perf2`)
- Scope: 2400×1600 as 2×2 tiles plus lossless stills, `tools/probe.py`, RTX 2070 SUPER. Branch
  `windows-perf2`: 6 commits on `56255e4`, then review fixes `2f0754d`.
- Base → final, 120 Hz: scroll `set.encode` 5.9/7.5 → 3.9/4.7 ms (CPU 32.9% → 11.8%); drag
  `kr` 24.1 → 4.7 ms (CPU 37.5% → 13.2%); `still.read` 5.8–7.7 → 0.6–1.4 ms. Every workload is under
  5 ms `set.encode` p95.
- Glass-to-glass on the tablet: not measured yet. **OPEN** for the device loop.

### 2026-12-06: per-app NVIDIA DRS "Prefer Maximum Performance" (Windows OS tuning)
- Hypothesis: the GPU idles at P5 while streaming a low-3D desktop and NVENC slows with it.
- Method: DRS profile "Sidetab Engine" (`sidetab-engine.exe`, `PREFERRED_PSTATE_ID 0x1057EB71 → 1`)
  set through `nvapi64.dll`, no elevation.
- Numbers (60 Hz, `daedc54`, P5 615 MHz → P0 1485 MHz): scroll `set.encode` 5.95/6.50 →
  3.85/4.55 ms; drag 5.40/9.15 → 2.20/3.50 ms; video 6.50/7.80 → 3.50/3.75 ms. Idle 17.04 W →
  16.93–17.14 W 8 s after disconnect.
- Verdict: **KEPT** (OS setting; the installer should set it).
- Scope: operating system only.
- Why: largest steady-state win of the round, with no idle power cost.

### 2026-12-06: Windows CPU power plan A/B and OS sub-settings
- Method: 60 Hz scroll/drag/video under `Hexframe Quiet`, `High performance`, and Quiet with USB
  selective suspend 0, PCIe ASPM 0 and Game Mode off.
- Numbers: `set.encode` 5.2–6.5 ms on all three plans (GPU still at P5); ASPM 0 cut the scroll max
  spike 24.3 → 9.7 ms.
- Verdict: **KEPT** for the sub-settings (USB SS 0, ASPM 0, Game Mode off); the plan stays with
  `pc-tune`. HAGS was already off; `HighResTimer` holds 1 ms while streaming.
- Pending, not run: `windows-os-tuning-elevated.ps1` (I219-V EEE/ULP/interrupt moderation off, DWM
  MPO off; needs a reboot; has `-Revert`). The user decides.

### 2026-12-06: direct NVENC SDK encoder (`nvEncodeAPI64.dll`, P1 ULL, ARGB input)
- Hypothesis: skipping the MFT and the BGRA→NV12 VideoProcessor pass (1.0–1.3 ms VP + 2.6–3.5 ms
  MFT per tile) cuts encode and keyframe time.
- Method: `windows/src/win/nvenc.rs` + `docs/windows-nvenc.md`: runtime-loaded DLL, NVENC API
  v11.1 with hand-written struct offsets (no SDK headers vendored), P1 + ULTRA_LOW_LATENCY, CBR with
  a 1-frame VBV, BT.709 VUI, `CopySubresourceRegion` into two pre-registered ARGB textures. It falls
  back to the MFT when the adapter is not NVIDIA (AMD, Intel), the DLL is missing, or the session
  fails to open. Pixel parity vs the MFT path: mean_abs 0.15, p95 0.
- Numbers (`ff74269` MFT → `f15d50a`, before DRS): 120 Hz scroll `set.encode` 5.20/6.65 →
  4.85/6.05 ms, `kr` 5.6 → 4.0 ms; 120 Hz drag `kr` 16.9 → 5.2 ms, CPU 27.9% → 13.2%; 60 Hz drag
  `set.key` 11.1 → 3.9 ms.
- Verdict: **KEPT**.
- Commit/branch: `f15d50a` on `windows-perf2`. Review fixes in `2f0754d`: System32-only DLL load,
  a bounds check on CPU-frame upload, and a boxed still readback.
- Why: keyframes are 3–4× faster and engine CPU is halved.

### 2026-12-06: CAVLC entropy coding in direct NVENC
- Method: `entropyCodingMode = CAVLC` in `nvenc.rs`.
- Numbers (60 Hz, matched P5 615 MHz, 26 Mb/s): video `set.encode` 7.55/8.00 → 6.60/7.35 ms;
  scroll 6.55/7.35 → 6.15/6.70 ms.
- Verdict: **KEPT** (`daedc54`). Bitrate headroom at 12.5 Mb/s per tile absorbs CAVLC's cost.

### 2026-12-06: one TCP `write_all` per set (Windows)
- Method: seal `DIRTY` + `TILE`/`FRAME` into one reusable buffer, then one `write_all`
  (`windows/src/server.rs`).
- Numbers: `send.write` p95 0.95 → 0.35 ms (60 Hz); 0.20/0.40 → 0.10/0.30 ms (120 Hz).
- Verdict: **KEPT** (`5bcd617`).

### 2026-12-06: sub-region readback and shared-handle cache for Windows stills
- Method: copy only the dirty bounding box into a cached staging texture; cache opened shared
  textures per ring slot (`stills.rs`, `win/capture.rs`, `session.rs`).
- Numbers (`still.read` p50/p95): 60 Hz drag 7.30/7.85 → 1.35/3.10 ms; 120 Hz drag 6.00/8.30 →
  0.65/2.05 ms; notepad 7.5–7.7 → 0.60 ms.
- Verdict: **KEPT** (`848d216`).

### 2026-12-06: per-tile D3D11 devices, cached VP input views, 2-slot NV12 ring (MFT path)
- Method: `windows/src/win/encoder.rs`; this is the fallback for AMD and Intel GPUs or when NVENC
  sessions run out.
- Numbers: 120 Hz scroll `set.encode` 5.90/7.45 → 5.20/6.65 ms, CPU 32.9% → 16.3%; 120 Hz drag
  `kr` 24.1 → 14.3 ms.
- Verdict: **KEPT** (`ff74269`).

### 2026-12-06: shared D3D11 device across the four direct NVENC sessions
- Method: one `enc_device` for all four `NvEncH264Encoder`s (not committed).
- Numbers (60 Hz scroll): `t0.vp` p95 0.00 → 4.35–4.65 ms; `set.encode` 6.15/6.70 → 8.75 ms.
- Verdict: **REVERTED**. `nvEncEncodePicture` holds the device mutex (see hard facts).

### 2026-12-06: adaptive pacing grace (`arrival_dt < 0.75/fps`, Windows)
- Method: a tighter pacing grace in `windows/src/session.rs` (not committed).
- Numbers (120 Hz): scroll `slot` p50 0 → 3.10 ms (`set.e2e` 5.05 → 8.25 ms); drag `slot` p50 0 →
  2.65 ms.
- Verdict: **REVERTED**. The 144 Hz primary (6.94 ms) is slower than 0.75/120 (6.25 ms), so frames
  were held back falsely.

### 2026-12-06: MFT `LowDelayVBR` + CABAC off
- Numbers: 60 Hz video `set.encode` 6.90 → 5.75 ms on the MFT.
- Verdict: **REVERTED**: a real win, but direct NVENC superseded it (3.50/3.60 ms).

### 2026-12-06: cross-device `ID3D11Fence` GPU sync and 1-copy capture (Windows)
- Method: `ctx4.Wait` on the encoder device, and separately `SetEventOnCompletion` on capture (not
  committed).
- Numbers: `ctx4.Wait` took `cap.sync` 1.2 → 0 ms but `set.encode` regressed (scroll 5.9 → 8.6,
  drag 5.4 → 8.0, video 7.4 → 8.8 ms). `SetEventOnCompletion` woke slower (`cap.sync` 1.5–1.9 vs
  1.2–1.8 ms).
- Verdict: **DEAD END**: the WDDM cross-device fence stalls NVENC far more than the CPU sync costs.

### 2026-12-07: Wi-Fi LinkMeter stops treating an app-limited stream as idle (spec 06 R4b)
- Hypothesis: the meter climbs to its ceiling on Wi-Fi because the only evidence paths are
  waited sends (the kernel buffer absorbs everything, `sampleMbps` stayed null all run) and idle
  growth, which cannot tell an app-limited stream from a free link.
- Method: `LinkMeter` also counts every completion (waited or not) into a 40-window goodput
  ring; growth without a waited sample is capped at `max(initialBps, 1.5 × peakGoodput)`, and an
  estimate above that cap falls to it at the first app-limited window close. Ceiling 300 → 150 Mb/s.
  `ceilingBps` also became optional in the vector reader, so the "ceiling is 150 Mb/s" case checks
  the shipped default, not just the value in the JSON. Python `tools/link_budget.py`, Swift
  `LinkBudget.swift`, `Session.emitLinkLine` (`goodputMbps`, `capMbps`), `tools/flight/SPEC.md`,
  spec 05 §3. Branch `linkmeter-fix`.
- Numbers: 4 link-meter vectors replaced/added. All four fail on `night-0607` (Python reference:
  3, 11, 23 and 3 steps off) and pass now; the five kept cases are unchanged. With no demand L
  holds 5 MB/s (40 Mb/s) instead of growing; with 8 MB/s delivered it grows to 12 MB/s and stops;
  with 0.4 MB/s delivered an inflated 14 MB/s falls to 5 MB/s at the next app-limited close.
  With 3.8 Mb/s of demand that is `backlogLimit` 200 KB, `R` 34 Mb/s, `videoTarget` 20 Mb/s.
  `swift build -c release`, `--check-region-vectors`, `--check-policy-vectors`, `--check-region-gpu`,
  `--check-region-copy`, `gen_region_vectors.py --check`, Android `testDebugUnitTest` 147/147.
  Device bench (`linkmeter-fix` @ `25f4ca5`, 5 GHz Wi-Fi, 120 Hz panel, 158 s continuous flight):
  - Across all 158 `link` lines (idle + `youtube` 30 s + `scroll` 20 s + `drag` 20 s + `typing` 20 s):
    `linkMbps = 40.0` (never climbed, never approached 150 vs pinned at 300 before), `capMbps = 40.0`,
    `backlogLimit = 200 KB` (was 1.46 MB), `encMbps = 20.0`, `rateMbps = 18.2–34.0`, `overflow = 0`,
    `sampleMbps = null` (0 waited completions), 0 violations of `linkMbps ≤ max(40, 1.5 × peak goodput)`.
  - `youtube` (30 s): 46.6 uFPS (target ≥ 46), glass 42.7/67.5 ms, E2E 38.0/62.3 ms, `goodputMbps`
    1.9–7.4, maxBL 15 KB (≤ 64 KB), 0 backlog skips (`tabletBehind=372`), **0 `rung` changes** (R4a
    clean-link check ≤ 2 PASS).
  - `scroll` (20 s): 51.5 uFPS, 15.3 Mbps (`goodputMbps` 14.1–16.8), glass 44.5/61.3 ms, maxBL 0 KB, 0 rungs.
  - `drag` (20 s): 40.1 uFPS, 5.2 Mbps (`goodputMbps` 4.2–7.6, 59.1% `s0` / 40.9% `r`), glass 47.2/64.0 ms,
    maxBL 32 KB, 0 rungs.
  - `typing` (20 s): glass 30.0/39.1 ms, input glass 53.7/66.5 ms, 100% `r`, 0 skips, `goodputMbps` 0.0–0.1.
  - USB check: 0 `link` lines emitted on USB.
  - Note: on Wi-Fi `scroll` (~16 Mbps) and `drag` (~5.5 Mbps, switches to `s0`) stay below 26.7 Mbps
    (`40 / 1.5`), so `cap = max(40, 1.5 × peakGoodput)` holds `linkMbps = 40.0` by design (the spec's
    `0.67×..1.5× goodput` check assumed >26.7 Mbps). AirDrop Everyone throttle test was not run
    (requires Mac GUI focus toggle, skipped under stealth rules).
- Verdict: **KEPT** (fixes the 300 Mb/s runaway climb cleanly, keeps sane 200 KB `backlogLimit` and
  20 Mb/s `encMbps`, meets `youtube` uFPS/backlog/0-rung gates and USB 0-`link` gate).
- Commit/branch: `linkmeter-fix` (`25f4ca5`).
- Why: growth with no demand behind it is not evidence; the fix is the BBR app-limited rule at
  the meter. Deviation from the brief's numbers: growth of 10 %/s reaches 1.5× 8 MB/s at about
  11.2 s, so that vector runs 12 s of sends, not 6 s. The "created at a large uptime" case is
  dropped: the goodput cap makes a wall-clock jump impossible, so it can no longer fail.
### 2026-12-07: adaptive 120 Hz slow mode drops a capture instead of delaying it (spec 06 R2-B)
- Hypothesis: on a steady 120 Hz stream, deferring each capture to `last + 14.67 ms` delays every
  capture by ~6.3 ms and processes all of them, because the next capture always arrives after
  the deferral deadline. Deferral should guard the trailing frame only.
- Method: `RateGovernor.admit(frameUs:nowUs:)` defers a capture that comes too soon in slow mode
  to `max(last + spacing, now + captureIntervalUs + marginUs)`, past the next capture's arrival,
  so the next capture replaces and drops it. `handleRegionFrame` clears the stored frame when a
  capture is processed. `captureIntervalUs` (1e6/displayHz) is set in `startPipeline`. Python
  `RateGovernor.admit(frame_us, now_us=None)` mirrors the integer math. Vectors gain a `fire` op
  for the deferred timer and a `stream` generator op (capture timeline with arrivals);
  `check_drag` and its deadlines are regenerated under the new formula. Branch `adaptive-fix`
  off `night-0607-specs`.
- Numbers: Python reference, 25 captures on an 8.33 ms grid, arrival lag 1.5 ms. Before:
  25/25 processed, every one 4,834 µs after its arrival (6,334 µs after its display time).
  After: 13/25 processed, every one at its arrival (0 added delay), 12 dropped. Trailing
  capture: processed once at `arrival + 8,333 + 2,000`.
  Device bench (`adaptive-fix` @ `7da4f2f`, USB 120 Hz panel, back-to-back `high_refresh` OFF vs ON,
  20 s each):
  - `typing`: input glass 50.1/54.4 (OFF) → 42.5/55.5 ms (ON, −7.6/+1.1 ms), `disp->scan` 26.5/30.8 →
    30.8/39.4 ms, 0 `why="hot"` switches (only warmup `area`), 100% `r`, `cb-disp` −0.86/2.20 (OFF) vs
    +0.04/4.69 ms (ON), `diffUs` 1.37 → 3.19 ms.
  - `drag`: OFF = glass 41.2/50.4 ms, E2E 25.9/37.7, 47.5 uFPS, 4 `tabletBehind` skips; ON = glass
    50.3/59.0 ms (+9.1/+8.6 ms), E2E 35.9/45.5 ms (+10.0/+7.8 ms), 59.7 uFPS, 29 `tabletBehind` (+4
    coalesced) skips, `cap->enc` p95 = 0.11 ms (fixed from 8.30), `packUs` = 0.35 ms (fixed from 5.41),
    `decimated` = 1,039 captures dropped cleanly.
  - `video`: OFF = glass 36.5/44.8 ms, E2E 34.8/42.3, 58.2 uFPS, 29 skips (`cb-disp` −10.98/−4.55 ms);
    ON = glass 45.1/45.7 ms (+8.6/+0.9 ms, largely from `cb-disp` shifting to −3.63/−1.37 ms), E2E
    34.1/42.1 ms, 59.1 uFPS, 34 skips (`cap->enc` p95 4.15 ms).
- Verdict: **REVERTED** for default-on (`high_refresh` stays OFF; fails spec 06 §R2 acceptance: `drag`
  regressed +9.1/+8.6 ms glass and +10.0/+7.8 ms E2E with 29 `tabletBehind` skips > 20 limit; `video`
  glass p50 +8.6 ms; `typing` input glass p95 +1.1 ms). Note: the governor fix itself strictly fixes
  the deferral bug over `night-0607-specs` (`cap->enc` p95 8.30 → 0.11 ms, `packUs` 5.41 → 0.35 ms,
  1,039 decimated).
- Commit/branch: `adaptive-fix` (`7da4f2f`).
- Why: even with clean 120 → 60 Hz decimation and zero deferral delay, a 120 Hz virtual display hands
  off 59.7 fps of ~124 KB lossless drag frames vs 47.5 fps at 60 Hz; that extra ~12 fps saturates the
  tablet's decode/present pipe (`tabletBehind` 4 → 29) and adds +10 ms of E2E/glass queuing. Per spec
  06 §R2(c), `highRefresh` remains OFF by default.
- Tests: engine release build; REGION VECTORS, POLICY VECTORS (16 cases, 332 expectations),
  REGION COPY, REGION GPU, FRONT BUFFER OK; `gen_region_vectors --check` ok; flight 8/8 (unittest,
  pytest not installed); Android `testDebugUnitTest` 147/147. Both new rate cases and the drag
  deadlines fail on the old `last + spacing` rule.

### 2026-12-07: night-0607 regressions root-caused (spec 06); COPY opt-in; three small fixes
- Hypothesis: Neon's `night-0607` regressions (COPY slows scroll/drag; 120 Hz adaptive capture
  slows drag/video; front buffer is slower than queue; Wi-Fi meter/rung bugs; video capped at
  ~52 uFPS) each have a single code cause.
- Method: compare the code against the seven validation runs above.
- Numbers (Neon, before): COPY on vs off scroll +3.9/+11.8 ms, drag +6.6 ms p50, 0 copies;
  120 Hz drag 42.7/51.6 → 48.1/64.1 ms with 188 `tabletBehind` skips; front typing FRONT_GPU 11.8 ms;
  fullvideo/youtube 52.1/51.3 uFPS with 534/386 mid-video settles; Wi-Fi meter pinned at 300 Mb/s.
- Findings:
  - COPY detection runs before the ownership check (sync GPU on every video-owned capture);
    `lastWasStrong` stops probing after one speed change; the matched set has holes at unchanged
    rows, so `copyRects` exceeds 64; the bench scrolls sub-pixel.
  - 120 Hz slow mode never decimates: `lastProcessedUs` takes the deferred frame's own time, so
    on an 8.33 ms grid every capture is processed, each ~6.3 ms late. This corrects Neon's
    "GPU contention" as the main cause. Typing went slow because any hot block counted as motion.
  - Front mode redraws the whole canvas into `canvasFbo` each frame (3–4 full passes); only the
    copy is scissored.
  - `LinkMeter` treats an app-limited stream as idle and grows to the ceiling.
  - Every 25 ms settle mid-video takes one of 3 unacked slots.
- Verdict: **OPEN** (fixes not yet benched). Committed: COPY opt-in `SIDETAB_REGION_COPY=1`
  (`0a602fd`), front auto-refresh teardown (`aadf699`), motion needs ≥ 16 hot blocks
  (`727520c`), region skips feed the rung governor with a 100 ms age gate (`a10d9cc`).
- Commit/branch: `night-0607-specs`.
- Why: do not feed every `tabletBehind` skip to the rung governor before settles are paced (R5).
  It would ratchet video to the smallest rung for skips a smaller picture cannot fix.
  Bench `scroll`/`hscroll` can never show a COPY until they scroll by whole device pixels.
### 2026-12-07: merge app-v2 (desktop UI v2) into the regions/hybrid engine
- Hypothesis: the trap behind the "regions off" entry below is a branch split, not a bug.
  `app-v2` forked at `b349e04`, before regions/hybrid landed, so any `.app` built from it
  bundles an engine with no hybrid code. The tablet then silently runs the legacy tiles
  path, and nothing in the UI says so. One branch with both fixes it.
- Method: `night-0607-app-v2` = `night-0607` (`c2b4559`) + `app-v2` (`7beac65`). Conflicts
  in only two files. `app/src/view.rs`: kept v2 (no streaming card on Home), and the test
  now asserts the engine switches are not on Home. `app/src/view/settings.rs`: kept v2's
  Connection group. night-0607's four engine switches (dynamic resolution, exact UI
  updates/regions, low-latency present/front buffer, 120 Hz) moved to a new **Advanced**
  group on Settings, between General and About. Priority and idle refresh stay removed, as
  the v2 spec says. The app exposes no link-budget or governor switch. `engine/` is
  byte-identical to night-0607.
- Numbers: app tests 93 pass (66 night-0607 + v2's + 1 new Advanced toggle test). Engine
  `swift build -c release` 2,394,208 B (night-0607 ~2.39 MB), with `HybridPlan`/`hybridPlan`
  symbols present. REGION VECTORS / POLICY VECTORS (16 cases) / REGION GPU / REGION COPY /
  FRONT BUFFER / STILL IMAGE OK; `gen_region_vectors --check` ok; `frontdup_test
  --self-check` OK. Not installed and not run on the device (another bench was running).
- Verdict: **OPEN** until an `.app` built from this branch shows HELLO `hybrid=true` on the
  tablet.
- Commit/branch: `night-0607-app-v2` (merge commit).
- Why: before you install a `.app`, check that its engine has hybrid (`strings
  sidetab-engine | grep -i hybrid`, size ~2.39 MB). Build only from branches that contain
  night-0607.

### 2026-12-07: regions were off because the installed Mac engine had no regions; device check
- Hypothesis: the tablet ran tiles 2x2 + PNG stills (no hybrid/regions) because of (a) the
  sticky `hybridDisabled` pref or (b) a decoder profile with no 60 fps scaled rung.
- Method: flight `hello` lines, the installed binaries, logcat. Then built `night-0607`
  (stage1-integration + shadow-ring-fix + HybridGate) for both devices.
- Numbers:
  - **Root cause: neither.** Flight `hello` up to 20:31 on 2026-12-06 had `"hybrid":true`,
    rungs 1632x1088/1440x960/1200x800, with the same APK (17:10 install). At 20:31
    `~/Applications/Sidetab.app` was rebuilt from `~/dev/sidetab` on branch `app-v2`
    (`7beac65`, UI v2). Its engine has no hybrid/regions code at all (0 `hybrid` matches in
    `engine/`; 1.13 MB vs 2.39 MB). Its CONFIG never carries hybrid, so the tablet takes
    the legacy path. The decoder profile is probed from MediaCodecInfo on every launch (nothing
    persisted): `scaled=1632x1088@60,1440x960@60,1200x800@60`. After the reinstall the HELLO log
    reads `hybrid=true rungs=3 compositorFailures=0 regions=true`, so (b) is ruled out. (a) is
    unknown for the old install, because the reinstall resets the stamp.
  - Sticky flag fixed anyway (`a203a2f`, `HybridGate`): 3 compositor failures in a row on one
    build stamp (lastUpdateTime + Build.FINGERPRINT) before hybrid is withheld; reinstall, OS
    update or a successful start resets it. HELLO log now prints hybrid/rungs/failures/regions.
    Android tests 142 → 147.
  - On device, USB, new build: engine flight `hello` `"hybrid":true`, 3 rungs; tablet
    `canvas compositor 2400x1600`; first ~1.5 min: 44 REGION, 0 still, all 44 non-settle
    lossless (`blocksS` 0, e.g. 1–2 `blocksL`, zstd).
  - Shadow ring (TextEdit over the wallpaper, `screencapture -x -D 2` vs `adb exec-out screencap`,
    64 px blocks): ring blocks (243 around the window) max diff **7** (was 215; 3 blocks > 4, at
    the window's top corners); outside the ring only the Android edge pill (x=0, y 384–575, 81–82).
    Mac vs Mac 2 s later: 0.
- Verdict: **KEPT** (HybridGate, shadow-ring-fix on device). Regions active on both devices.
- Commit/branch: `night-0607` (`97d3cc1` merge, `a203a2f`).
- Why: before trusting a regions bench, check that the flight `hello` has `"hybrid":true` and
  that the installed engine came from the branch under test. A UI branch built from the main
  checkout silently drops every stage-1 feature.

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

### 2026-12-06: Wi-Fi video rung governor (spec 05 §5.5)
- Hypothesis: the region video path can pick its H.264 rung from the measured link instead
  of pinning s0, so video stops saturating a Wi-Fi link and starving the lossless updates.
- Method: `rung-governor` off `link-budget` (`78156f1`). Pure `RungGovernor` (Python
  `tools/link_budget.py`, Swift `LinkBudget.swift`) over `rung[]` vectors in
  `docs/test-vectors/regions-v1.json`, checked by `--check-region-vectors`. Target rung from
  `videoTargetBps` (0 at ≥ 20 Mb/s, 1 at ≥ 12 Mb/s, else the last rung). A worse target moves
  the rung down at once (`why:"link"`); > 10 scaled video skips (`tabletBehind`/`backlog`) in
  500 ms or `blBytes` above `backlogLimit` for 500 ms step it down one rung
  (`why:"skips"`/`"backlog"`); a better target steps it up one rung after a 3 s clean dwell
  (`why:"up"`). Session feeds skips from `skipScaled`, samples backlog on the 25 ms link
  tick, and submits region video frames at the governor's rung, so the existing scaled
  switching sends one IDR and sets `tabletScaledRung`. USB and `SIDETAB_LINK_BUDGET=0` keep
  rung 0. New `rung` flight line.
- Numbers: none yet (no device work): vectors and release builds only. Baseline, before:
  video pinned s0 at 50 Mb/s (Neon: `scroll` 39.5 Mbps / 46.8 uFPS, `youtube` 7.6 MB
  backlog / 2.25 s max glass). After: unmeasured.
- Verdict: **OPEN** until the §9 Wi-Fi bench.
- Commit/branch: `rung-governor`.
- Why: Neon's blocker 2 is the fixed rung; the governor is the smallest fix that keeps the
  video inside the link while lossless updates keep their budget (spec 05 §4). Down fast,
  up slow: a rung change costs one IDR, and climbing too early re-creates the backlog.
  Deviation from the §5.5 text: the link target alone moves the rung down at once (that is
  `why:"link"`); the 500 ms rules only add a step when the target did not move.

### 2026-12-06: stage 1 integration: COPY + front buffer on one branch
- Hypothesis: spec 04 (COPY) and spec 02 (front buffer) compose without behaviour changes,
  given front damage for copy destinations.
- Method: `stage1-integration` = `regions-copy` (`e92f12e`) merged with `front-buffer`
  (`b1add42`). Both feature sets kept (HELLO/CONFIG, engine flags, probe, flight). Fixes:
  copy destinations add front damage; one shared `copyProg`/`COPY_FRAGMENT_SHADER` (both
  branches added an identical one); the front FBO also needs the fence waiter, because COPY
  builds `copyProg` lazily and `copyProg != null` no longer means "front-capable"; StageStats
  `COPY = 7`, `FRONT_GPU = 8`.
- Numbers: unit tests 130 (`regions-copy`) → 142, 0 failures; debug + release APK build;
  engine self-checks REGION VECTORS / REGION COPY / FRONT BUFFER / REGION GPU OK;
  `gen_region_vectors --check` ok; `frontdup_test --self-check` OK. No bench (tablet and
  Mac on hold).
- Verdict: **OPEN** until benched (spec 02 and 04 acceptance on the device).
- Commit/branch: `stage1-integration` `948eb79`. `link-budget`/`rung-governor` not merged yet.
- Why: both stages touch `CanvasCompositor.applyRegion`; without the copy damage a front
  present would leave scrolled content stale on screen until the next full damage.

### 2026-12-06: Stage 1A independent validation (Neon, `0d52673`)
- Hypothesis: regions can ship default-on.
- Method: detached `0d52673`, all six workloads regions off vs on, USB and real Wi-Fi, panel
  120 Hz; 656 s mixed soak; true unique capture fps (uFPS) from flight `capUs`.
- Numbers (USB glass p50/p95 ms, off → on): typing 43.8/52.1 → 24.5/32.8 (input glass
  67.5/76.1 → 49.0/57.5); scroll 63.5/80.0 → 43.3/51.3 (58.6 uFPS); drag 48.9/57.9 →
  41.8/50.6 (46.4 → 44.4 uFPS, 6.8× Mbps); video 67.9/77.0 → 44.1/45.1; fullvideo 59.1 →
  43.9 uFPS (checkerboard); youtube 59.0 → 50.8 uFPS. Wi-Fi: typing 48.9/65.5 → 27.0/43.7,
  video 57.0/81.6 → 39.4/55.7, scroll/drag/fullvideo/youtube regress (entries below).
  Soak: 0 switches, stills, drops, errors or refresh storms; Mac and tablet memory flat; 20/20
  at-rest captures identical (MAE 0.2736%, only the Android edge pill differs).
- Verdict: **OPEN** — NO-GO for default-on until the checkerboard fix is benched (USB);
  Wi-Fi needs spec 05 or a USB-only default. Soak and at-rest correctness: **KEPT**.
- Commit/branch: fixes on `regions-fix` (`ce14c5c`, `d684a65`, `a17cebf`); `link-budget`.
- Why: big latency wins everywhere on USB, but dual emit broke frame coherence and pacing.

### 2026-12-06: Wi-Fi with regions collapses (Neon, `0d52673`)
- Hypothesis: regions on Wi-Fi behave like USB.
- Method: Neon's Wi-Fi runs (120 Hz panel), flight log
  `flight-20261206-172917.jsonl`.
- Numbers: `youtube` max glass 2.25 s, 7.6 MB backlog, ~23 unique fps; `scroll` 46.8 fps;
  `drag` 38.4 fps with 78% of frames split `r+s0`. Settle REGIONs up to 7,385 KB; refresh
  0.8–1.5 MB; REGION traffic 64–78 Mb/s during scroll/drag beside ~48 Mb/s video.
- Verdict: **OPEN.** Spec 05 (link-aware budget: meter, token bucket, chunked settle,
  progressive refresh, video bitrate from the link, and since Neon's report a Wi-Fi video
  rung governor, §5.5) written; implementation on `link-budget`.
- Commit/branch: spec `25b6ea0` on `regions`; `link-budget` `78156f1` (§3–§5.4, reviewed;
  review fixed a meter that jumped to its 300 Mb/s ceiling on the first tick because its
  timestamps started at 0 against host uptime); §5.5 rung governor on `rung-governor`
  (in progress). Not benched.
- Why: settle and refresh REGIONs were unbudgeted, the 64 KB budget was per update not per
  second, the 1.5 MB backlog limit is ~300 ms of Wi-Fi queue, and the region video path is
  pinned at rung 0 (1632×1088, `regionVideoRung = 0`) with no downshift (Neon).

### 2026-12-06: static area beside `video` shows 78.78% diffPx (Neon)
- Hypothesis: stale or wrong content in the static area.
- Method: per-64-block diff map of the Mac and tablet screencaps (`video_mid_*`).
- Numbers: every static block max channel diff ≤ 3 (text edges included); 9.9% of pixels
  exact, 50.4% off by exactly 1. Regions off shows 72%.
- Verdict: **DEAD END** (measurement artifact). Bench now also prints `diffPx>4` and
  `badBlocks>16`.
- Commit/branch: `d684a65` on `regions-fix`.
- Why: a global ±1–3 colour shift on the tablet while video plays; H.264 or stale content
  would show large errors at edges.
- Correction (Neon's full report): the **diffPx** figure is the colour noise above, but the
  **0.44% static MAE** comes from a real **64 px halo**: blocks straddling the video edge are
  video-owned (upscaled s0) for their whole 64 px, blurring the static text inside them
  (MAE 2.0–3.5%, maxDiff 185 in those strips; static UI away from the video 0.11%,
  maxDiff 2). OPEN idea: segment-level (row-precise) ownership like spec 04's segments, or a
  per-block sub-rect mask, so only the moving pixels go video.

### 2026-12-06: fullvideo checkerboard: one capture, one path
- Hypothesis: REGION updates get ahead of SCALED_FRAME for the same capture.
- Method: planner rule `exclusive`: if any block of a capture goes video, all its changed
  blocks do (`tools/region_planner.py`, `RegionPlanner.swift`, `Session.swift`; new vector
  case).
- Numbers: Neon's screencap mixed frames #608/#610 in a 64×64 checkerboard; dual emit on 96%
  of `fullvideo` captures (840/876), 78% of `youtube` (1289/1648) and Wi-Fi `drag`
  (610/786); `fullvideo` 59.1 → 43.9 uFPS with 346 tabletBehind skips, `youtube` 59.0 →
  50.8. Neon traced it to `decide` checking `hotBlocksMax` against `hotNew` only. Planner
  simulation (Python reference, 600 frames, split captures): full-canvas animation —
  `0d52673` 596, Neon's `count(sticky ∪ hotNew) > hotBlocksMax` 17, `exclusive` 0;
  windowed video (300 blocks, under the cap) beside UI changes — `0d52673` 599, union cap
  599, `exclusive` 0. Vectors pass; not yet benched on the tablet.
- Verdict: **KEPT** (pending bench).
- Commit/branch: `ce14c5c` on `regions-fix` (was `ac8bdb0` before a rebase).
- Why: the tablet applies a REGION at its next draw but shows video only after decode, so a
  split capture shows capture N beside video of capture N−2. The union cap only covers
  full-canvas motion; any video beside a lossless change splits, so the rule has to be per
  capture. Cost: a UI change next to playing video goes video and sharpens at settle
  (100 ms USB). Stage 1B will need a tablet barrier instead (spec 01). Bench fps now counts
  unique captures (`a17cebf`), so dual emit no longer inflates it (Neon saw 91–95 "fps").

### 2026-12-06: region COPY for scroll and move (spec 04, stage 1C)
- Hypothesis: shift detection plus a GPU copy makes full-page scroll < 20 KB/frame and
  region decode < 1 ms.
- Method: Metal probe-hash shift vote + per-pixel verification, COPY ops in REGION,
  row-precise fine rects. Python reference `tools/region_copy.py`, vectors.
- Numbers: lab (M5 corpus) pagescroll40 zstd 225 KB → 10 KB with scroll detection; tablet
  decode 20 ms → 1.2 ms. Mac end-to-end self-test (`--check-region-copy`, M5, 2400×1600,
  p50): vertical scroll 37 px 16.8 KB/frame (max 19.9 KB), horizontal −52 px 66.6 KB, window
  move 52 B (copy only), not-a-shift 132 KB with no copy; segment diff 0.6–0.9 ms, detection
  0.6–1.7 ms, `applyCopies` 0.24–0.64 ms (target 0.5, borderline). Not benched on the tablet.
- Verdict: **OPEN** (implemented, reviewed, merged; tablet bench pending).
- Commit/branch: `regions-copy` `e92f12e` = Mac + `regions-copy-android` + `regions-fix`,
  with the one-capture-one-path amendment (a capture with video sends no REGION; copied blocks
  join the video). Engine checks and 130 Android tests pass.
- Dead ends inside the stage: SCK move rects (do not exist); probing uniform windows flooded
  the 65,536-entry match buffer with zero votes, so uniform and duplicate-hash probes are
  filtered before the search; fine-rect validation must follow negotiation, not the message's
  copy bit (a pixel-only REGION may carry fine rects).
- Why: full-page changes are only affordable lossless with scroll detection.

### 2026-12-06: Stage 1A hot-area cap (`hotBlocksMax`)
- Hypothesis: full-screen animation goes lossless because it compresses to ~30 B/block, and
  the tablet can't decode + upload the full canvas every frame.
- Method: a hot set larger than 40% of the canvas (380 of 950 blocks) goes video.
- Numbers: fullvideo glass 87.7 / 107.2 ms, 33.2 fps → 36.8 / 53.4 ms. Drag (232–245 hot
  blocks) stays lossless.
- Verdict: **KEPT.**
- Commit/branch: `31c8d87` on `regions` (`research/results/stage1a-device.md`).
- Why: tablet cost is per block (zstd ~8 ms + upload ~9 ms for a full canvas), not per byte.

### 2026-12-06: Stage 1A lossless regions
- Hypothesis: sending changed 64 px blocks lossless (Metal diff, zstd, REGION `0x8E`) beats
  any H.264 path for UI updates, since the HW decoder costs ~8.5 ms flat.
- Method: spec 01 stage 1A. the Android region decoder caps a REGION's raw size at the 4096×4096
  protocol maximum, not the TCL canvas (`103b032`), so larger canvases still decode.
- Numbers (USB, glass p50/p95 ms, off → on): typing 40.1/45.1 → 27.3/35.2 (input glass
  63.8/72.2 → 51.0/59.6, 100% `r`, MAE 0.0108%); scroll 63.3/68.1 → 42.4/50.8; drag
  48.5/57.9 → 40.6/56.3; video 64.4/72.2 → 39.2/47.4; fullvideo 65.9/73.5 → 36.8/53.4;
  youtube 67.5/83.7 → 38.1/54.9. Region decode 0.28 / 0.45 ms on typing.
- Verdict: **KEPT** (default on). Wi-Fi is OPEN (entry above).
- Commit/branch: `regions` up to `0d52673`.
- Why: removes the decoder's fixed cost from every UI update.

### 2026-12-06: 120 Hz Mac virtual display (run D)
- Hypothesis: a 120 Hz virtual display halves the Mac composite wait.
- Method: `SIDETAB_DISPLAY_HZ=120`, `SIDETAB_CAPTURE_FPS=120`.
- Numbers: typing input glass, regions off 64.9/72.0 → 57.4/65.7; regions on 51.0/59.6 →
  42.3/53.1 (−7–9 ms). Motion overloads the tablet: regions drag 40.6 → 48.2 ms p50 with
  1147 tabletBehind skips; hybrid drag 56.7 → 73.9 ms, 1935 skips.
- Verdict: **OPEN** as spec 03 adaptive capture (120 while updates are small, 60 on motion),
  behind `highRefresh` (default false).
- Commit/branch: `adaptive-capture` (`cca7110`).
- Why: the typing gain is real, but the tablet can't absorb 120 motion frames/s.

### 2026-12-06: present-lab upload (run B)
- Hypothesis: a PBO upload is cheaper than direct `glTexSubImage2D`.
- Numbers: see Hard facts; PBO 13.0 vs direct 8.7 ms at 2400×1600.
- Verdict: **DEAD END** (direct upload stays).
- Why: a per-call sync floor of ~3.5 ms dominates; PBO adds a copy.

### 2026-12-06: tablet present experiments (Neon round 4)
- Hypothesis: the ~16.5 ms swap → scan-out can be cut on the tablet.
- Method and numbers (all against the same baseline, `sf_r2s` 15.7–17.9 ms p50):
  - omit `eglPresentationTimeANDROID`: 16.0 ms, no glass win. **REVERTED.**
  - `Choreographer.postVsyncCallback` + `setFrameTimeline`: fullvideo `sf_r2s` 17.7 → 20.2,
    glass 49.2/57.7 → 50.8/67.6. **REVERTED.**
  - `EGL_IMG_context_priority` HIGH: 0 ms change. **REVERTED.**
  - ADPF `PerformanceHintManager`: 0 ms change. **REVERTED.**
  - front buffer (`EGL_KHR_mutable_render_buffer` + auto-refresh), partial tile redraw:
    activates (1 buffer), `glFinish` 12.4 → 4.65 ms with 1-tile redraw, est. −10–12 ms glass;
    but partial redraw on `RGBX_8888_UBWC` **duplicated typing text into tile 2**, a full
    `glFinish` costs 12.4 ms, tearing is unverifiable over adb, SF fences stop logging.
    **REVERTED.**
- Verdict: the front buffer is **OPEN** as spec 02 (offscreen canvas FBO, copy only damaged
  rects, fence-waiter thread instead of `glFinish`, screencap duplication test), default off.
- Commit/branch: `front-buffer` `b1add42` (implemented and reviewed; unit tests, engine
  check and `frontdup_test.py --self-check` pass; device pass pending: whether the TCL grants
  `EGL_SINGLE_BUFFER` in the app, the `damage` vs `full` duplication verdict, cross-thread
  `eglClientWaitSync`, and a queue-mode bench against the pre-branch build, because a device
  whose probe passed now always uses the mutable-render-buffer EGL config).
- Why: SF's 12.33 ms queue is the largest single tablet stage; the only bypass is a front
  buffer.

### 2026-12-06: crisp-first policy, in-cutter tile skip, bench typing fix (round 4)
- Hypothesis: native should be the default; leave it only for sustained large motion.
- Method: `1b4b973` policy (≥ 500 ms, ≥ 20 frames, area ≥ 0.5, native can't sustain it;
  3 s dwell); `bd0caf0` memcmp of each tile against the previous buffer inside the cutter;
  `e6f8b51` typing line inside tile 0.
- Numbers: switches 12/min → 0; typing 49% n → 100% n, glass 50.3/158.5 → 43.2/51.4;
  video static MAE 2.97% → 0.43%; drag 44.3/51.8 (s2) → 49.0/57.9 (n).
- Verdict: **KEPT** (all three).
- Commit/branch: `1b4b973`, `bd0caf0`, `e6f8b51`.
- Why: matches the user's crisp-first decision; the memcmp runs on an already-locked buffer,
  so it costs nothing extra.

### 2026-12-06: exact tile diff on whole-window claims (round 3)
- Hypothesis: diffing tiles on SCK's whole-window claims makes typing go native.
- Method: full-frame tile diff before encode.
- Numbers: 3–9 ms per frame on SCK surfaces (0.35 ms on fresh IOSurfaces); drag glass p95
  39.3 → 43.9 ms; typing still didn't go native.
- Verdict: **REVERTED.** (Superseded by the in-cutter memcmp and later the Metal diff.)
- Why: first-touch mapping of each new SCK surface; cold native decoders after a scaled
  stretch poisoned the cost cells.

### 2026-12-06: per-block frame diff to narrow SCK rects (hybrid B2)
- Hypothesis: narrowing SCK's whole-canvas dirty rects lets stills flow during motion.
- Numbers: video static MAE 2.97% → 0.42%, but ~3 ms CPU per frame, compositor hold 4 →
  8–10 ms, drag glass p95 41 → 50.5, video 39.6 → 48.6; typing unchanged.
- Verdict: **REVERTED.**
- Why: CPU reads of capture surfaces are slow, and PNG stills during motion overloaded the
  tablet compositor.

### 2026-12-06: luma content probe for SCK claims
- Hypothesis: SCK's whole-window claims are mostly false.
- Method: compare a luma grid on claimed full-screen updates; `976534c` checks only at an
  onset. The first probe version fell back to "all changed" (bug, fixed).
- Numbers: 5 of 5 claimed full-screen updates had 0 changed blocks; still-screen onsets
  24/min → 0.
- Verdict: **KEPT.**
- Commit/branch: `976534c`.
- Why: SCK dirty rects lie (Hard facts).

### 2026-12-06: near-native policy and rung tweaks (round 2)
- `3fd450c` stay native within 3 ms of the rung: typing glass p95 50.0 → 38.1, drag 55.9 →
  46.0. **KEPT.** "Near" never fired while scaled (SCK claims p=4).
- "Rung near the smallest" rule: **REVERTED** before measuring (s1 predicted ~6 ms over s2).
- Encoding only probed tiles + probing sparse frames in scaled mode: typing stayed 94% s2.
  **REVERTED.**
- Policy forced to s0: drag glass 42.4/46.3 vs 34–37/41–43 at s2. **REVERTED.**
- 2×1 portrait rung: slower than S0, **not added.**

### 2026-12-06: hybrid motion stream (B2)
- Hypothesis: one scaled decoder during motion beats 2×2 tiles.
- Numbers: USB drag glass 56.8/65.3 → 34.1/42.4; video 56.7/70.9 → 31.3/39.6; typing worse
  (s2 51%, p95 162 ms) until the round 2–4 policy work.
- Verdict: **KEPT** (with the crisp-first policy on top).
- Why: one decoder instance avoids VPU serialization.

### Undated (earlier rounds, `benchmarks.md` run log)
- VideoToolbox buffered 1–2 frames (20–45 ms encode); fixed with low-latency encode. **KEPT.**
- App Nap off, `.userInteractive` QoS, parallel cut, per-tile encode queues: drag 38.8 → 59.3
  fps, E2E p50 81.8 → 58.5. **KEPT.**
- One `NWConnection.send` per set (DIRTY + tiles): E2E p50 → 49.3. **KEPT.**
- StillOverlay skips already-clear blocks (176k → 598 clears/5 s on scroll). **KEPT.**
- Per-tile decoder feed threads + URGENT_DISPLAY: E2E p95 61.7, max 83. **KEPT.**
- Panel 120 Hz: glass 82.2 → 77.8. **KEPT.**
- GL compositor into one SurfaceView (3b): glass 78.3/96.0 → 64.3/87.5. **KEPT.**
- Constrained High profile: latency-neutral, kept for no reorder buffering. **KEPT.**
- `TCP_QUICKACK` on the tablet socket: wire p95 18.7 → 4.0, glass p95 → 77.7. **KEPT.**
- Staggered safety keyframes (one tile per 2.5 s): largest set 421 → 172 KB. **KEPT.**
- SCK `minimumFrameInterval` 1/66: 57 → 60 fps, glass p95 78.8 → 64.2. **KEPT.**
- PRESENTED_ACK pacing, ≤ 4 sets in flight: Wi-Fi no-pacing E2E p95 1828 ms → ~91 ms. 5 in
  flight queued for good; 3 lost fps. **KEPT** (4).
- Standard rate control + `MaxFrameDelayCount` 0 + speed priority: no faster, sets twice as
  big. **REVERTED.**
- GPU (Metal) tile cut: no E2E change; the wait is WindowServer's composite. **REVERTED.**
- VT pixel-transfer crop for tile cut: not exact (chroma filtered). **DEAD END.**
- Driving the bench from CVDisplayLink: no change. **DEAD END.**
- Low-latency Wi-Fi lock on the tablet: within noise, kept as practice. **KEPT.**
- Client-side cursor: move → scan-out 83.7/100.0 → 35.8/44.4. **KEPT.**
- `requestUnbufferedDispatch` + historical touch samples: oldest sample age 7.4 → 2.2 ms.
  **KEPT.**
- Untiled 1632×1088 single stream: glass 37.2/44.6 vs 78.5/87.0 for 2×2 (decision led to the
  hybrid stream).

## 2026-12-07 night-0607-final: what shipped from the night's fix round

- **Hypothesis:** of the five regressions found on `night-0607`, the ones with a safe fix improve the default build; the others are better off default-off.
- **Method:** Neon A/B'd each fix branch against `night-0607-specs` (078f8f3) on USB at 120 Hz, and R4b on Wi-Fi 5 GHz.
- **Numbers / verdicts:**

  | Fix | Verdict | Numbers |
  |---|---|---|
  | COPY default-off (0a602fd) | KEPT | Turning it off gave the round-2 baseline: typing 21.9/30.1, scroll 39.4/47.7 @58.8, drag 34.3/50.4 @58.5, fullvideo 31.4/40.0 @57.9 uFPS (was 37.7/54.1 @52.1) |
  | R4b LinkMeter (25f4ca5) | KEPT, merged | Wi-Fi link steady at 40 Mbps (was stuck at 300). youtube 46.6 uFPS, 0 backlog skips |
  | R2 slow-mode drop (7da4f2f) | Code KEPT and merged; `high_refresh` stays default-off | Removes the deferral: cap->enc p95 8.30 → 0.11 ms; video at 120 Hz 52.4 → 59.1 uFPS. Drag at 120 Hz is still +9 ms glass, because lossless drag frames at 120 fps queue on the tablet |
  | R1 copy-fix (ccbce41) | Not merged | COPY stays off. Scroll 0% copies; drag 11.9% copies with p95 +7.5 ms; tooManyRects on 54% of frames. Branch kept for later |
  | R5 settle pacing (97dd67a) | REVERTED | Settles cut 8–16x but uFPS unchanged (56.5–57.6 vs 57.9) and s0 glass +2–4 ms. The remaining cap is s0 decode plus TilePresenter hold |
  | Front buffer (spec 02) | Default-off | The full-canvas FBO costs 12–21 ms of FRONT_GPU. Brief in spec 06 R3 |

- **Also merged:** app-v2 UI (8b5fdde). Engine size and hybrid symbols verified, so the app-v2 engine trap is closed.
- **USB 120 Hz sanity pass (`82d95e0`, 7 workloads vs Step A `078f8f3`):**
  - `typing` 24.3/32.0 ms (input glass 48.6/56.0, 100% `r`, 0 skips, MAE 0.3970% `3/950` pill-only);
  - `typing-spinner` 18.2/18.7 ms @ 59.7 uFPS (100% `r`, 0 skips, via `night-0607` bench);
  - `scroll` 41.4/49.2 ms @ 58.6 uFPS (`cap->enc` 4.3/5.5 ms, 18 skips);
  - `drag` 36.2/52.5 ms (E2E 25.5/38.0) @ 48.1 uFPS (100% `r`, 5 skips, `compBytes` 122 KB; matches normal 60 Hz SCK drag 45–48 fps);
  - `video` 38.9/47.1 ms @ 58.1 uFPS (31 skips, 26 settles);
  - `fullvideo` 37.0/45.7 ms (`s0` 37.4/46.0 vs 38.9/47.3 Step A) @ 56.2 uFPS (121 skips, 550 settles);
  - `youtube` 36.1/47.3 ms @ 55.8 uFPS (96 skips, 411 settles, maxBL 16.7 KB).
  - App-v2 UI bypassed onboarding cleanly on existing install (`settings.json` migrated with `"onboarded": true`, `regions: true`, `front_buffer: false`, `high_refresh: false`); 0 USB `link` lines, 0 `copy_fields`, 0 non-settle dual-emit captures, 0 `rung` changes. All within normal variance.
- **Verdict:** KEPT as the build for the user (sanity pass **PASS**).
- **Commit:** night-0607-final.

## 2026-12-07 Round 3 (R2b, R6): both REVERTED

- **R6 step 0:** branch S2, ack-limited. fullvideo captured 60.0 fps but sent and presented 56.5; youtube 58.5 → 52.8. Skips are about 100% `tabletBehind`; tablet swap p95 is 4.5–9.8 ms. M, S1 and T are ruled out. The frames are lost on the Mac because the tablet acks late.
- **R6-S2** (`r6-s2-redraw-cap` 1de83e9: at most one full-canvas redraw per 16 ms while s0 is live): **REVERTED.**
  - Delaying redraws delays settle-REGION acks, so `tabletBehind` went from 135 to 253 and fullvideo dropped from 56.5 to 50.7 uFPS.
  - Swap p95 roughly doubled (4.5–5.2 → 9.8–11.0 ms) because REGION uploads got bundled into the s0 draw.
  - Lesson: do not delay draws to save GPU. The next idea is to decouple PRESENTED_ACK for REGIONs from the swap, or to skip redundant full-canvas passes rather than postpone them. Log: ec6e7e0 on the branch.
- **R2b** (`r2b-heavy-inflight` b61c244: hold a slow-mode capture while ≥128 KB of REGIONs are unacked): **REVERTED.**
  - Firing the deferred capture on ack adds 8.5–11.5 ms to cap->enc p95.
  - Drag at 120 Hz is worse at every threshold: 64 KB, 128 KB, 192 KB.
  - Typing input glass improved only 3.1 ms; the target was 5.
  - Control (gate 0 = R2 code alone, at 120 Hz): drag 36.3/52.4 vs 37.6/49.7 at 60 Hz, video 59.6 uFPS, so 120 Hz is closer to breaking even than round 2 suggested.
  - `high_refresh` stays default off. Log: 283dff9 on the branch.

## 2026-12-23: macOS region capture to socket

### 2026-12-23: region encode stage accounting
- Hypothesis: the `encode` stage misses diff, pack and message build, so region latency is misattributed.
- Method: set `RegionInfo.encDoneUs` after the message is built (diff, pack, compression and message build included) and take `encStartUs` before packing; flight `encode = encDoneUs - cutDoneUs`. Updates `engine/session_regions.blood`, `engine/session.blood`, flight SPEC.
- Numbers: before, region `encode` equalled only the `packUs + compUs` slice and `enc -> write` absorbed the rest (typing example: encode 0.38 ms vs diff 0.65 ms + pack 0.27 ms + comp 0.08 ms); after, stages sum to `encode` and `enc -> write` is socket write only (~0.07 ms p50 typing, 0.14 ms drag).
- Verdict: **KEPT.**
- Commit/branch: `1d3f167`, `port/mac-capture`.
- Why: the true end of encoding is needed to compare stage gains.

### 2026-12-23: where the lossless diff wait goes
- Hypothesis: the ~3 ms lossless diff wait is a hidden pre-kernel fence or CPU handoff.
- Method: real and instrumented runs, split around Metal command commits and kernel timestamps; also logged ScreenCaptureKit dirty claims for ten frames per workload.
- Numbers: CPU precommit ~55 us; kernel timestamps ~45 us; GPUStart -> GPUEnd p50 0.7-1.3 ms typing, 2.7-2.8 ms drag, 0.6-1.3 ms fullvideo/scroll; p95 4.8-7.4 ms; GPUEnd -> handler ~55 us; handler -> wait return ~10 us; CPU wake ~65 us; no pre-kernel WindowServer fence. Idle ramp only appeared with 300 ms gaps.
- Verdict: **DEAD END** for CPU-side wait hiding.
- Commit/branch: none (`port/mac-capture`).
- Why: the wait is GPU execution plus contention in the command buffer, not a fence that can be removed. Do not spend time on spin waits.

### 2026-12-23: gate diff on ScreenCaptureKit dirty claims
- Hypothesis: SCK dirty rects can bound the diff area.
- Method: compared SCK claims with the Metal diff mask on real frames of all six workloads.
- Numbers: SCK claimed the full display on every captured frame of typing, drag, video and fullvideo; one youtube frame had 6 changed blocks outside the claimed area.
- Verdict: **REJECTED.**
- Commit/branch: none (`port/mac-capture`).
- Why: claims are not trustworthy enough for pixel identity; narrowing the diff would lose updates.

### 2026-12-23: block diff that also commits the reference
- Hypothesis: one command buffer can diff and copy changed pixels into the reference, avoiding a later reference copy.
- Method: `regionBlockDiffCommit` compute shader writes changed pixels into a `ShaderWrite` reference and returns the block mask; session uses it instead of segment diff plus pack commit.
- Numbers: test masks matched pure diff over 1500 random frames; single real run drag engine CPU 3.98 s vs 3.82 s for the old engine (and 3.19 s after making the reference read-only, below); glass drag p50 27.5 vs 30.2 ms.
- Verdict: **REVERTED** (superseded by the read-only diff below).
- Commit/branch: `116318d` then `b9ea6b2`, `port/mac-capture`.
- Why: `MTLTextureUsageShaderWrite` on the reference made every reference read slower on drag; a read-only reference plus existing blit commit costs less CPU.

### 2026-12-23: skip pack and compression for video-owned blocks
- Hypothesis: when exclusive video owns every changed block, packing and compressing lossless bytes is wasted work.
- Method: non-copy path skips pack, compression and REGION build when sticky blocks are non-empty (`skip_pack`), submits video with the changed mask, and commits those blocks to the reference with one `commit`; failure invalidates and forces dirty. Tests cover fallback and settle edit.
- Numbers: single real round vs `new`: video `cap -> encodeStart` p50 3-4 ms -> 0.03 ms; drag E2E 24.2/36.6 -> 22.1/31.6 ms, glass 30.2/30.5 -> 27.5/27.8 ms; fullvideo E2E 29.4/32.9 -> 26.0/29.2 ms; scroll E2E 32.4/34.8 -> 29.5/32.9 ms; typing flat. All 3601 real frames had zero mask mismatches before the early-submit change.
- Verdict: **KEPT.**
- Commit/branch: `e34a94c`, `port/mac-capture`.
- Why: removes lossless work from frames that only need video, with no extra drops.

### 2026-12-23: early video submit when sticky blocks remain
- Hypothesis: submitting the scaled frame before diff hides the diff wait on the video-owned path.
- Method: if the previous capture ended video-owned and sticky blocks still exist, save scaled encoder state and submit video before diff with an empty dirty mask; discard and restore if sticky is empty, otherwise attach `decision.video` as its dirty mask. Tests cover keep, discard and video-to-lossless settle.
- Numbers: single round with early submit kept fullvideo E2E 26.0/29.2 ms; `cap -> encStart` p95 fullvideo still 12.8 ms (tail from the first changed frame), p50 0.04 ms. Detailed A/B in the final entry below.
- Verdict: **KEPT.**
- Commit/branch: `0fb6404`, `port/mac-capture`.
- Why: removes diff from the critical path when video owns the frame; restores state cleanly when lossless takes over.

### 2026-12-23: warp-voted segment and block diff kernels
- Hypothesis: one atomic per changed pixel serializes dense changes; one atomic per changed warp is faster.
- Method: `regionSegmentDiff` first tried one threadgroup per 64 px block with threadgroup barriers; replaced by one thread per pixel, `simd_any` vote, lane 0 writes one bit. `regionBlockDiff` uses the same vote for block bits. Third-party frame check compares both masks over random frames.
- Numbers: Metal microbench 2400x1600 sparse diff (old per-pixel atomic -> warp vote): p50 889 -> 538 us, p95 1814 -> 751 us; dense p50 ~444 -> 450 us; random mask equality test 1500 frames passes; targeted region tests 13/13.
- Verdict: **KEPT** (barrier version **REVERTED**).
- Commit/branch: `f8cf552` (barrier version) then `b9ea6b2`, `port/mac-capture`.
- Why: fewer atomics without threadgroup barriers.

### 2026-12-23: session-wide LZ4 for lossless regions
- Hypothesis: faster compression lowers drag engine CPU.
- Method: force LZ4 for regions with the normal USB budget (262144) and with a 1 MiB budget to stop drag frames overflowing into video.
- Numbers: normal budget: drag frames 262-309 KB, 66.5% of drag captures became video (crispness fail). 1 MiB budget: wire p50/p95 8.36/18.56 ms, E2E 25.7/37.2 ms, glass 30.4/47.2 ms, engine CPU 2.48 s vs 3.98 s.
- Verdict: **REVERTED.**
- Commit/branch: none (`port/mac-capture`).
- Why: CPU drops, but 1 MiB LZ4 frames make wire and latency worse; normal budget loses lossless drag.

### 2026-12-23: drag CPU profile and zstd chunk size
- Hypothesis: Blood zstd is slower per byte than the old Swift libzstd; a 128 KiB host chunk hits its hlog16 fast path and helps.
- Method: sampled drag profile; tried `HOST_CHUNK_RAW = 131072` with the grid block diff (`mc-z128`).
- Numbers: profile: compression ~86% of engine CPU (session thread + 3 workers); Blood zstd ~1.4-2x CPU per byte vs old Swift libzstd. 128 KiB chunk, real drag 8 s: engine CPU 3.95 s (no gain), E2E 20.1/29.2 ms, glass 24.6/33.0 ms, encode p50/p95 5.12/8.59 ms.
- Verdict: **REVERTED.**
- Commit/branch: none (`port/mac-capture`).
- Why: no CPU gain; keeps the protocol's 262144 host chunk constant.

### 2026-12-23: read-only reference and blit commits
- Hypothesis: the `ShaderWrite` reference usage is the drag regression; keeping the reference read-only and using blit commits restores drag CPU.
- Method: diff kernels only compare; reference descriptor uses `ShaderRead`; session updates the reference through `pack_and_commit`, or one `commit` for video-owned skipped-pack blocks. Real-frame verification with temporary `diffcheck` telemetry compared segment and block masks on every frame.
- Numbers: real verification: 3709 frames, 1,631,191 changed blocks, 0 mismatches. Single run drag: CPU 3.98 -> 3.19 s; E2E 22.1/31.6 -> 20.6/27.3 ms. Final interleaved A/B below.
- Verdict: **KEPT.**
- Commit/branch: `b9ea6b2`, `port/mac-capture`.
- Why: lower drag CPU and no lossless regressions.

### 2026-12-23: final A/B (partial: tablet locked during rounds 2-4)
- Hypothesis: the read-only diff, warp-vote kernels, skip-pack and early video submit improve the real app path against the accounting-fixed base (`1d3f167`).
- Method: 4 planned interleaved rounds of `mc-base` (`1d3f167`) and `mc-final` (`b9ea6b2`) through `app.sh`, all six workloads, 8 s each, with a watcher recording `bench -w <workload>` windows for flight `sendDoneUs - capUs`. Vars: `mc-base` and `mc-final` signed into the fixed app path by the shared harness.
- Numbers (valid runs only: 1 base round `ab1base`; 2 final rounds `ab1final`, `ab2final`; `cap->sent`, glass, E2E in ms p50/p95/p99; CPU in s; RSS in MB):
  - typing: base skips 0, cap->sent 1.8/3.3/16.6, glass 15.3/23.6/23.7, e2e 7.3/9.8/14.9, 8.4 fps, 0.46 s, 110 MB; final skips 0,0, cap->sent 2.3/5.8/7.5, glass 14.5/22.9/27.1, e2e 7.8/12.9/15.8, 8.4 fps, 0.44 s, 116 MB.
  - drag: base skips 0, cap->sent 3.9/7.5/13.3, glass 31.0/31.2/47.6, e2e 20.1/36.7/42.8, 59.8 fps, 3.37 s, 110 MB; final skips 0,0, cap->sent 3.8/8.2/12.8, glass 26.2/34.6/38.8, e2e 19.4/26.5/29.1, 58.7 fps, 3.15 s, 118 MB.
  - scroll: base skips 2 (tabletBehind=2), cap->sent 9.1/12.5/15.6, glass 38.8/39.0/47.0, e2e 32.3/35.4/40.6, 59.6 fps, 1.61 s, 113 MB; final skips 0,0, cap->sent 7.1/10.3/12.7, glass 38.0/42.3/46.2, e2e 28.5/35.1/39.4, 59.2 fps, 1.25 s, 118 MB.
  - video: base skips 2, cap->sent 7.9/11.7/22.1, glass 34.0/42.2/50.3, e2e 27.2/42.9/45.6, 59.6 fps, 1.49 s, 117 MB; final skips 2,0, cap->sent 7.0/9.6/18.1, glass 33.0/37.4/41.5, e2e 24.2/32.1/35.0, 59.1 fps, 1.29 s, 118 MB.
  - fullvideo: base skips 1, cap->sent 8.9/14.8/18.1, glass 33.1/41.4/49.6, e2e 24.4/30.4/32.8, 60.0 fps, 1.71 s, 116 MB; final skips 1,1, cap->sent 7.2/15.1/17.4, glass 32.3/40.8/40.9, e2e 21.1/29.2/32.4, 59.1 fps, 1.27 s, 119 MB.
  - youtube: base skips 1, cap->sent 9.6/14.3/19.4, glass 32.4/40.5/40.5, e2e 26.4/36.1/36.9, 59.9 fps, 1.99 s, 119 MB; final skips 1,2, cap->sent 7.2/12.4/18.6, glass 35.6/35.8/44.2, e2e 25.6/31.5/32.5, 58.5 fps, 1.65 s, 120 MB.
- Invalid runs: `ab2base`, `ab3base`, `ab3final`, `ab4final`, `ab4base` printed `NOT STREAMING` (tablet behind its pattern lock, `deviceLocked=1`); no bench data, not counted. The A/B wrapper continued because its echo check had a wrong log path. Stop real-capture runs while the tablet is locked.
- Verdict: **OPEN** for full 4-round claim; directionally **KEPT** for code.
- Commit/branch: `b9ea6b2`, `port/mac-capture`.
- Why: valid rounds show lower drag CPU and latency, scroll p50 down and no scroll skips, fewer fullvideo/youtube skips except one youtube skip; 1 base + 2 final rounds is not the required 4 per variant. Rerun only after the tablet is unlocked.

### 2026-12-23: merge and post-merge verification
- Method: merged `blood-port` (`75f967d`) into `port/mac-capture` (`d658a59`), resolved no conflicts; the video-owned region test now creates a real scaled queue and rung encoder through `create_scaled_path` (`d582284`), since lazy scaled encoders reject a placeholder 0 handle.
- Numbers:
  - `blood check` on macOS and `BLOOD_TARGET=x86_64-pc-windows-msvc`: both ok.
  - `blood test --release`: 496 executed, 496 passed.
  - `tools/stage_compare/run.py --gate --verify` after merge: 53 pass, 2 inconclusive (`region_diff_1200`, `copy_detect_probe_1200`), 0 fail, every digest ok, PNG pixel verify identical for all stills and cursor stages.
  - Stream checks from `.github/workflows/blood-macos.yml`: 22/22 pass, including regions, regions-copy, all resize/size-change and idle wake checks.
  - Real-frame pixel mask check (pre-merge engine, unchanged region code after merge): 3709 frames, 1,631,191 blocks, 0 mismatches.
- Tablet lock: `tablet.lock` released; no real-capture runs while `deviceLocked=1`. Invalid A/B runs `ab2base`, `ab3base`, `ab3final`, `ab4final`, `ab4base` excluded; valid rounds remain 1 base + 2 final.
- Verdict: **READY** except the 4-round A/B claim (requires 2 more valid final and 3 more valid base rounds once the tablet is unlocked).
- Commit/branch: `d658a59`, `d582284`, `port/mac-capture`.

### 2026-12-23: early video frame must stay in the H.264 reference chain
- Hypothesis: dropping an already encoded early frame (diff found nothing for video) breaks the tablet's reference chain.
- Method: new lab scene `video_pause` and `tools/lab_chain_test.py` check `frame_num` order, decode and picture error; unit test for a quiet capture. Both failed first (2 `h264_frame_gap` in every `video_pause` run). Fix: the frame is still sent, flagged PRIME (decoded, not shown, no ack), queued after the lossless set. Alternative measured: force a key frame after each discard.
- Numbers: chain test 24/24 with no errors (`video_pause`, `mix`, `video_window`, `fullvideo` x USB, Wi-Fi x 3 seeds). Forced key frame vs PRIME, 3 seeds: p50 +2.1 to +3.4 ms USB, +41 to +42 ms Wi-Fi, p95 +4 to +20 ms, fps median -4.6.
- Verdict: PRIME **KEPT**; forced key frame **REJECTED**.
- Commit/branch: `eb8c27c`, `6d40a6f`, `port/mac-capture`.
- Why: the encoder already uses the frame as a reference.
- Note: a later run of the same test gave one `stamp_mismatch` on `mix` USB seed 3. 20 reruns per build: base 4 runs, branch 3. In those runs a settle refresh took a wall-clock pts, so the next video pts was more than 5 ms past its pixel stamp.

### 2026-12-23: diff kernels for any SIMD layout
- Hypothesis: the warp vote (lane 0 writes one bit) loses changes when a SIMD group spans two segments or blocks.
- Method: edge tests over threadgroups 32x8, 16x8, 20x8 and 48x4. The old kernel fails them, also on the shipped 32x8 at the right edge (widths not multiple of 32). New kernel: one atomic per SIMD group only when all lanes share the index, else one per changed lane. Metal microbench 2400x1600, GPU time.
- Numbers (p50, 16 ms between dispatches): sparse 396 vs 397 us, dense 429 vs 398 us (+31 us loss; a repeat gave 428 vs 398). Back to back: 238-239 us for all variants. A `simd_min`/`simd_max` variant was +30 us sparse, +44 us dense.
- Verdict: **KEPT.** The 889 -> 538 us gain in the warp-vote entry above does **not reproduce**.
- Commit/branch: `d1d91e5`, `port/mac-capture`.
- Why: correct on every layout.

### 2026-12-23: a failed video submit must still be settled
- Method: test with a failed submit on a mixed frame; it failed first. The planner now records the video blocks also when the submit fails, so settle sends them without a new capture. A successful mixed frame already became exact before.
- Verdict: **KEPT.**
- Commit/branch: `5390b59`, `port/mac-capture`.

### 2026-12-23: typing p95 loss in the partial A/B
- Hypothesis: the branch adds typing latency (partial A/B: capture->sent p95 3.3 -> 5.8 ms, 1 base round vs 2 final).
- Method: lab `typing` USB, 48 interleaved runs per build, 864 frames each, bootstrap over runs. Measured while another benchmark could overlap (two lock files); both builds saw the same load.
- Numbers: capture->sent p50 1.282 vs 1.277 ms, p95 4.313 vs 4.330 ms (difference 95% CI -0.81 to +0.88).
- Verdict: **does not reproduce.**

### 2026-12-23: how long encoder output and acks wait for the session loop
- Hypothesis: diff, GPU waits and compression run in `session_loop`, so a finished video frame waits for them; a region worker would help.
- Method: `loopWait` telemetry (post time in the native queue, or in the client reader for acks; take time in the loop). Step timing lines only in a lab build. Lab `video_window` and `mix`, USB and Wi-Fi, 8 seeds, base and branch interleaved.
- Numbers (branch / base, quiet Mac): encoder output p95 0.014-0.015 / 0.014 ms, p99 at most 0.042 ms, over 1 ms 0.0-0.2% / 0.0%. Ack p95 0.047-0.076 / 0.028-0.030 ms, p99 about 1.27 / 1.08-1.27 ms. Waits over 1 ms were mostly behind the diff.
- Loaded Mac (load average about 9): p99 4-6 ms and 2-3% over 1 ms. Do not use those numbers.
- Real tablet, 3 interleaved rounds (scroll, video, fullvideo): encoder output p95 0.022-0.024 ms on both builds, over 1 ms 0.0-0.4%. Ack p95 1.7-4.7 ms, base and branch alike (base 1.8-4.7, branch 1.7-3.5). These builds have no step lines, so the step that holds an ack is not known.
- Verdict: **idea dead for encoder output** (p95 far below 1 ms). No region worker. **OPEN** for acks on the real tablet.
- Commit/branch: `f91e735`, `port/mac-capture`.

### 2026-12-23: control path: reader-thread input, adaptive cursor, SurfaceControl pointer
- Hypothesis: Handling tablet input on the connection reader thread, sending urgent writer
  messages ahead of video, polling the cursor faster after movement, and moving the cursor on a
  SurfaceControl layer removes the engine-loop hop and the window redraw from the pointer path.
- Method: `engine/client.blood` reader-direct input with shared trust/target/fake/trace state
  and stop-on-disconnect release; `engine/session_cursor.blood` 1 ms poll for 150 ms after a
  move and `send_urgent` for cursor position/shape; `android/.../CursorLayer.kt` API 31+ layer
  with View fallback; `tools/control_bench.py` local before/after; `tools/device_control_bench.py`
  interleaved View vs layer on the tablet.
- Numbers: Local 120 Hz pointer rx->ap p95 1.167 -> 0.005 ms, scroll p95 0.024 -> 0.006 ms;
  all 240/240 applied, no missing/duplicate/out-of-order. Tablet 120 Hz idle pointer
  sample->apply p50 1.89 -> 1.09 ms, p95 8.92 -> 1.73 ms. Interleaved five-round tables for
  60/120/240 Hz idle and full-motion video are in `benchmarks.md`; all conditions improved
  `sample->apply` p50/p95 and tablet CPU fell 5-12 points. View at 240 Hz coalesced about 40%
  of positions; layer applied all.
- Corrected: the earlier 29.8 -> 4.4 ms SF number compared a View present fence with a layer
  transaction commit time and is withdrawn. The API 35 `TransactionStats.getPresentFence()`
  callback returns an invalid fence (`latch=-1`, `isValid=false`) for position-only layer
  transactions on this Android 16 tablet; no layer scan-out number is claimed.
- Verdict: KEPT (engine reader input, adaptive cursor, urgent writer, Android layer). OPEN:
  tablet touch sender (first run disconnected on UI-thread socket writes; fixed and measured in
  the 2026-12-23 touch entry below), optional prediction (default-off, unmeasured), layer SF
  scan-out time (present fence invalid for position-only transactions).
- Commit/branch: `5a2d042`, `0b74a64`, `4f7aa4a`, merge `68d5046` on `port/control-path`.
- Why: removes the engine-loop hop and window redraw on the measured pointer path with no loss
  of input samples and lower tablet CPU; the View fallback stays for older Android and failures.

### 2026-12-23: Mac pixel scroll accumulator and zero-scroll skip
- Hypothesis: Rounding each accumulated Mac scroll message loses fractions and emits zero
  actions that still cost a call; keeping the fractional remainder and skipping zero deltas
  smooths small scrolls.
- Method: `core/input_math.blood` `PixelScrollAccumulator`; `engine/input.blood` uses it on Mac
  only, Windows `ScrollAccumulator` unchanged. Checked against the old Swift engine
  (`git show a7f1934:engine/Sources/sidetab-engine/Input.swift`), which sent
  `CGEventCreateScrollWheelEvent(nil, .pixel, 2, vertical, horizontal)` after rounding each
  message separately.
- Swift comparison: a local AppKit probe (`CGEventCreateScrollWheelEvent` -> `NSEvent`) showed
  that pixel-unit events already report `kCGScrollWheelEventIsContinuous=1`,
  `hasPreciseScrollingDeltas=true`, `scrollingDeltaY=wheel1` and `deltaY=wheel1/10`; setting
  the continuous field explicitly changed nothing, so that line was removed. Apps therefore
  receive precise pixel deltas (no line snapping) exactly as with the Swift engine. The
  accumulator fixes an old rounding edge: at factor 0.5, repeated 1 px messages round 0.5 up
  every time (10 messages -> 10 px with the Swift per-message rounding); keeping the
  remainder sends 1/0 alternating (10 messages -> 5 px exact). A unit test now asserts that
  ten 1 px messages at factor 0.5 total 5 px and never exceed 1 px each.
- Numbers: Unit tests cover 0.8 increments (0 then 1), negative/clamped deltas, NaN, zero video
  height and the 10x1px total. Local scroll rx->ap p95 0.024 -> 0.006 ms at 120 Hz; zero
  scroll actions are skipped.
- Verdict: KEPT (accumulator); explicit `kCGScrollWheelEventIsContinuous` line removed as
  redundant.
- Commit/branch: `5a2d042`, `port/control-path`.
- Why: keeps fractional pixels across samples, removes empty calls and avoids the old 2x
  round-half-up error without changing event class or line behavior; no Windows behavior
  change.

### 2026-12-23: Windows tablet-drawn pointer tests and capture rule
- Hypothesis: The Windows engine's cursor shape and pointer-excluded capture paths need
  regression tests; a pointer-only move must not encode a frame when the tablet draws the
  pointer.
- Method: Extracted `cursor_shape_from_icon` and test hooks in `engine/native/win/input.cpp`;
  added `exercise_cursor_shapes` and hidden/mono/color/mask/animated checks; extracted
  `capture_should_emit` in `capture_compose.h`; added `tools/cursor_check.py` to the Windows
  end-to-end CI job.
- Numbers: Native self-test compile verified for the four changed files with the Windows SDK
  headers (clang-cl); runtime self-test is left to the Windows CI job. `cursor_check.py` passed
  locally against the fake-source engine (3 cursor positions, 1 56x80 cursor shape).
- Verdict: KEPT; runtime Windows native self-test not run on this machine.
- Commit/branch: `4f7aa4a`, `port/control-path`.
- Why: covers cursor shape variants and makes pointer-only captures a pure decision unit test.


### 2026-12-23: tablet touch input sender thread, device touch test and latency
- Hypothesis: Writing input directly on the UI thread caused `NetworkOnMainThreadException`
  (socket closed, tablet disconnected). A dedicated urgent-display sender thread with a small
  merge/order queue keeps the UI responsive, preserves every down/up/right click/scroll sum in
  order, merges only adjacent moves when the sender is behind and adjacent scroll totals, and
  keeps the cipher counter order by sealing and writing under the same lock. Input is woken by a
  condition, not polling, and reuses payload/frame buffers. See the prior entry for pointer/work
  context; this entry records the touch proof.
- Method: `android/.../InputQueue.kt` (primitive ring queue), sender thread in
  `ConnectionManager.kt`, `TouchInput` passes event times and sends UP on cancel,
  `tools/device_touch_test.py` device test (no disconnect, no NetworkOnMainThread/FATAL, every
  down has an up, no stuck button, positions within 1 px, counts match, two-finger scroll,
  long press, fast taps, full-motion video, 3 s engine SIGSTOP then SIGCONT),
  `InputQueueTest.kt` unit tests, and `tools/device_control_bench.py --action touch` for
  interleaved old/new latency with the instrumented old app.
- Numbers: `blood check`, Windows-target `blood check` and `blood test --release` passed (497
  tests). Android `testDebugUnitTest` passed (including InputQueue tests) and the signed release
  APK built. Real tablet, both locks, TCL TAB A1 Plus, fake-source engine: 10 idle and 10
  full-motion rounds passed; per round 1 connection, 0 disconnects, 0 FATAL/NetworkOnMainThread;
  every down matched an up and no button stayed down; positions within 1 px; action counts
  matched; during SIGSTOP the tablet logged touch handling and the host received the complete
  sequence after SIGCONT. Touch latency old vs new (2 interleaved runs per load, 1,032 matched
  samples per app/load): idle event->recorder p50 3.080 -> 3.012 ms, p95 3.761 -> 3.648; motion
  p50 3.113 -> 3.159 ms (95% CI of median diff -0.009 to +0.089), p95 4.234 -> 4.352. Event->
  socket write unchanged (idle p50 2.056 -> 2.062; motion 2.195 -> 2.172). Tablet app CPU fell
  from 41.2% to 27.7% idle and 59.8% to 48.0% motion.
- Verdict: KEPT for correctness and CPU (fixes the touch disconnect, zero lost/reordered events,
  latency-neutral); not claimed as a latency speed win. Open: pointer SF end points (present
  fence invalid for position-only layer transactions), optional prediction, cursor polling CPU.
- Commit/branch: touch sender commit and device test commit on `port/control-path`.
- Why: UI thread must never write to the socket; queue + thread make the input path reliable
  under video load and network stalls without measurable latency cost.

### 2026-12-23: control path review fixes and pointer polling rate
- Hypothesis: review of the control path found test hooks open to any app, a pointer hidden by the
  stats overlay, merged drag samples, a release injected outside the input lock, a slow
  Accessibility grant and a 1 ms poll with no measured benefit.
- Method: `DebugHooks` split plus a `bench` build type (release code, test hooks); layer hidden
  only behind the computer list and switch overlay; `InputQueue` merges moves only when 32 events
  wait; releases injected under the input lock; the reader asks the OS again while untrusted.
  `tools/device_cursor_visual.py`, `tools/device_touch_test.py --release-apk`,
  `tools/device_control_bench.py --load video`.
- Numbers: Pointer rate and View/layer tables in `benchmarks.md`. Screenshots: position, size and
  single pointer correct at four corners, over stats, after overlays, rotation, resume and at half
  stream size; none behind the computer list, switch overlay, home screen or after disconnect.
  An Accessibility grant now applies on the first event after it (before: up to 5 s). A revoke
  reaches the engine flag within 5 s; the macOS input call refuses it at once. Both were tested
  with a scripted probe, not by changing the real permission. Windows always reports input as
  permitted. The new test for the release under the lock fails without the fix.
- Verdict: KEPT; 1 ms polling DEAD (150% tablet CPU at 1000 messages a second, later apply).
  OPEN: a moving pointer raises late video frames from about 1% to 5-11%, with the View pointer
  too. No scan-out time for the layer.
- Commit/branch: `port/control-path`.
- Why: every pointer move is one more composition on the tablet; above the panel rate it only
  adds CPU.


### 2026-12-23: how much could a second connection for small messages win?
- Hypothesis: cursor messages pass video in our own queue but not video already in the shared TCP
  connection, so a second small connection (cursor, acks, ping, key frame requests) could cut
  their delay. Measure the upper limit before building anything.
- Method: `tools/cursor_link_delay.py`: latency-lab client and link model (one FIFO link), this
  branch's engine, 250 scripted cursor positions a second, engine send time -> modeled arrival,
  `endlessvideo` against a static picture, 5 seeds of 8 s per link, about 8,600 samples per cell.
- Numbers (ms, p50 / p95 / p99):

  | Link | With video | No video | Difference | Video Mbps |
  |---|---|---|---|---|
  | usb | 1.27 / 3.92 / 8.92 | 1.25 / 1.71 / 6.61 | 0.01 / 2.22 / 2.31 | 50.5 |
  | wifi | 6.85 / 15.88 / 32.62 | 4.66 / 10.09 / 29.73 | 2.20 / 5.80 / 2.89 | 48.7 |
  | badwifi | 20.38 / 54.03 / 78.04 | 10.58 / 47.65 / 72.51 | 9.80 / 6.37 / 5.53 | 33.7 |

  p95 difference per seed: usb 2.1-2.3, wifi 3.4-9.0, badwifi 2.7-11.4.
- Verdict: OPEN, not dead. The p95 difference is above 2 ms on wifi (5.8) and just above on usb
  (2.2). badwifi: 6.4 ms p95, 9.8 ms p50. Nothing built.
- Why: these are upper limits from a model, not a tablet. The model counts all queued video
  ahead of a cursor message and has no socket backpressure. A second connection would still
  share the same cable or radio, so the real gain should be smaller.


### 2026-12-23: count what the Windows kernel still holds in the Wi-Fi backlog
- Numbers (p95 capture to arrival, old -> new): 1.2 Mbit/s page scroll 4512 -> 3225 ms, full video
  7028 -> 3429; but 5 Mbit/s page scroll 277 -> 647 and full video 495 -> 718, fps 28.5 -> 4.9.
- Verdict: DEAD as built (`port/win-backlog` `dbe06b5`). The queue itself is real: 250-450 KB at 1.2 Mbit/s.
- Next: the link meter cannot go below 8 Mbit/s nor the video target below 6, both above such a link.

### 2026-12-23: the speed gate is gone
- Identical engines passed a full gate run on hosted machines in only 4 or 5 of 10 tries, and hosted Macs never did.
- `./dev bench` runs old and new side by side on this Mac instead. One pair at a time: the same engine twice
  gave 1 false difference in 32 rows. Five runs at once gave 6. The Wi-Fi tail limit was raised after that.
- The "slower start" of the Windows engine was the probe: a refused connect takes about 11 ms on Windows.
  With a new connect every 1 ms the new engine answers in 31.1 ms and the old one in 37.2.
### 2026-12-23: real tablet A/B, region path fixes (3 rounds)
- Method: base (`1d3f167` + `75f967d` + loop-wait timer) and branch (`49f2c6f`), interleaved through `app.sh`, 6 workloads, 8 s each. Medians of rounds.
- Numbers (glass p50/p95 ms, engine CPU s, base -> branch): typing 13.9/19.9 -> 16.2/22.6, 0.45 -> 0.46; drag 29.7/32.5 -> 30.1/32.1, 3.54 -> 3.48; scroll 37.3/40.1 -> 39.5/39.7, 1.60 -> 1.39; video 34.1/36.7 -> 31.2/38.9, 1.52 -> 1.43; fullvideo 33.4/38.4 -> 30.6/38.2, 1.66 -> 1.44; youtube 35.0/37.8 -> 37.3/38.2, 2.03 -> 1.75. RSS +1 to +7 MB. Typing capture->sent p95 6.1 -> 5.8 ms. Unseen early frames: 28 in 3 branch rounds.
- Verdict: **KEPT.** Glass p50 and p95 per round overlap between builds; CPU is lower on scroll, video, fullvideo and youtube.
- Commit/branch: `49f2c6f`, `port/mac-capture`.

### 2026-12-23: why a moving pointer made video frames late
- Hypothesis: one of GPU composition, the second layer, app CPU, the `CURSOR_SHOWN` reply, clock
  speed, or pointer transactions taking the video's refresh.
- Method: Perfetto traces (SurfaceFlinger, GPU fences, scheduling) over `endlessvideo`; a still
  visible pointer; a build that handled each move but never applied the transaction.
- Numbers: every layer stayed on a hardware overlay (0 GPU-composited frames). A still visible
  pointer: 1 late frame of 487. Moving, 10 s: 36 late of 486, 49 video buffers deferred. Moving,
  not applied: 4 of 489, none deferred, with the same app work and replies.
- Why: SurfaceFlinger latches a buffer the GPU is still drawing only when it is the sole layer of
  its transaction and the first transaction of the refresh (`LatchUnsignaledConfig::AutoSingleLayer`,
  AOSP `shouldLatchUnsignaled` and `applyUnsignaledBufferTransaction`). The GPU took about 4 ms a
  picture, so a pointer transaction in the same refresh cost the video one refresh.
- Verdict: cause found. Clock speed could not be read on this tablet; it is not needed to explain
  the loss.

### 2026-12-23: pointer pacing against video
- Method: apply the pointer once per refresh, 1.5 ms before the frame deadline, and skip a refresh
  whose video picture is still on the GPU (`PointerPacer`, `VideoInFlight`).
- Tried: once per refresh without the skip (6.9% late against 10.2% before): DEAD. 0.5 ms before
  the deadline: often missed the wake and waited a whole refresh: DEAD. Skipping for as long as the
  GPU was busy: fine on `endlessvideo`, but with real capture the GPU took 6.5 ms p50 and 23 ms p90
  and the pointer fell to 31 updates a second: DEAD. Pointer inside the video's transaction: not
  built, two layers in one transaction cannot latch early.
- Numbers: "Pointer pacing against video" in `benchmarks.md`.
- Verdict: **KEPT**, never skipping two refreshes in a row. Costs: pointer age p95 rises 6 ms
  (p50 1.6-2.1 ms), and in a real-capture drag the pointer updates about 60 times a second instead
  of up to 120. 125 Hz apply p50 rises 4.3 ms, just over half a refresh.
- Commit/branch: `port/pointer-pacing`.

