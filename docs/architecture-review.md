# Sidetab architecture review (2026-12-06)

This review asks whether the end-to-end design is right before anyone tunes it further. It
starts from the hardware: a MacBook Pro M5, a TCL TAB A1 Plus (SM4450 "parrot": 2× Cortex-A78 at
2.2 GHz, 6× A55 at 1.96 GHz, Adreno GPU, Venus/iris VPU, Android 16), and USB 2.0 or Wi-Fi. It
uses the measurements in [benchmarks.md](benchmarks.md) (rounds 1–3), the flight recordings
from 2026-12-06, and the new prototypes under `research/`.

**Verdict.** The pipeline has been tuned close to the limits of the H.264 design. The design
itself makes the two largest costs unavoidable:

1. **Every update, even a 1-pixel caret blink, goes through the hardware decoder.** On this
   tablet the decoder costs a fixed ~8.5 ms per frame, whatever the frame size (measured below).
   Tiles make it worse, because the instances run one after another.
2. **Every picture waits in SurfaceFlinger's queue.** At 120 Hz SurfaceFlinger latches 12.3 ms
   before the vsync it targets, so a swapped buffer waits ~14.5 ms on average before scan-out.

Desktop UI is mostly small, exact, compressible changes. It should not go through a video codec
at all: send lossless rectangles straight into a GPU canvas, and keep H.264 for regions that
behave like video. Then present that canvas through a front buffer instead of the
SurfaceFlinger queue. On paper (prototypes below), measured glass for typing and UI updates
(display composite → present fence) drops from ~38 ms (p50) to ~9 ms. App draw → photons drops
from ~55–60 ms to ~20 ms, with exact pixels and no settle pass. Video improves by ~15 ms
through the present path and the 120 Hz virtual display.

## 1. Latency budget, from first principles

The path runs from "an app draws on the Mac" to "photons on the tablet". "Today" is s2 motion
on USB with the panel at 120 Hz, p50, from the flight recordings (17 k frames,
`flight-20261206-14*.jsonl`) and round 3. "Floor" means the best this hardware can do for that
stage.

| # | Stage | Today p50 (p95) | Floor on this hardware | Why the gap exists |
|---|---|---|---|---|
| 1 | App draw → WindowServer composites the virtual display | ~8.3 (unmeasured; mean half of a 60 Hz refresh) | ~4.2 at 120 Hz | `CGVirtualDisplay` runs at the stream rate, 60 Hz. |
| 2 | Composite → SCK callback | 1–2.6 | ~1 | At the floor. |
| 3 | Wait for WindowServer's GPU composite + cut/scale | 2.1 (7.8) scale; tile cut 6–7 when native | ~0.5 (GPU work only) | Any reader of the surface waits behind the composite (benchmarks, tile-cut notes). VTPixelTransfer scale on top of that. |
| 4 | Change detection | SCK dirty rects (wrong: whole window claimed); CPU exact diff 3–9 ms, reverted | **0.45–0.96 ms** (Metal, measured) | The CPU diff paid for first-touch mapping of SCK surfaces. The GPU reads IOSurfaces without that. |
| 5 | Encode | 5.6 (11.4) s2 H.264 | **0.01–1.8 ms** lossless (LZ4/zstd-1, measured); ~3 ms H.264 | VT low-latency H.264 per frame, plus scaling. |
| 6 | Send + wire (USB) | 2.9 (5.6) | ~1.5 | RTT/2 + bytes / 35 MB/s. Near the floor since step 6a. |
| 7 | Tablet input wait | 0.5 (3.2) | ~0 | — |
| 8 | Decode | **8.5 (10.7) fixed**, any size; 2 native tiles 17.9 | **~0.05 ms** typing, ~1–5 ms full-page rewrite (lossless, CPU; tablet numbers pending) | Fixed Codec2/VPU pipeline latency. See §2.2. |
| 9 | Release → eglSwap (compositor) | 4.8 (11.3): release 1.2, avail 0.9, updateTexImage 0.6, wait 0.8, full-canvas draw 1.6–2.7, swap 1.0–1.6 | ~1 (sub-rect upload + damaged-region draw) | BufferQueue hop from the decoder, then a full 2400×1600 redraw for every frame. |
| 10 | Swap → present fence (SurfaceFlinger) | ~12–16 (measured: glass minus E2E; step 3b 16.4) | **~0** with a front buffer; 12.3 minimum through the queue | `dumpsys SurfaceFlinger`: 120 Hz, SF duration 12.33 ms, app duration 11.67 ms. A buffer waits U(0, 8.3) for the next SF wake, plus 12.3. |
| 11 | Present fence → photons | ~4.2 scan-out to mid-panel + LCD response (~5–8, unmeasured) | same | Physics. The panel is natively portrait and scans along the 2400 px axis. |
| | **App draw → photons, UI update** | **~55–60 ms** (telemetry glass, stages 2–10: 35/39 drag, ~38/52 typing) | **~15–18 ms** + LCD | Stages 1, 5, 8, 9 and 10 are design choices, not physics. |
| | **App draw → photons, video region** | ~55 ms | ~30 ms + LCD | H.264 stays for video (stage 8 ≈ 8.5–11 ms), with the gains from stages 1, 9 and 10. |

What the table says:

- **The two largest stages (8 and 10, ~23 ms together) come from a choice of mechanism, not
  from the amount of work.** A keystroke is ~400 bytes of lossless data, which the tablet
  could decompress in microseconds.
- **Per-millisecond tuning has hit the floor everywhere else.** The wire, capLag, encode flags,
  threads and vendor keys have all been optimised already.

## 2. Critique of the design choices

### 2.1 Is H.264 the right primitive for desktop UI? No, not on its own.

Every mature desktop remoting system classifies screen content and codes text/UI differently
from video:

| System | UI/text path | Video path | Notes |
|---|---|---|---|
| RDP GFX (RemoteFX, AVC420/AVC444) | Planar/ClearCodec/RemoteFX Progressive lossless/progressive tiles; SurfaceToSurface copies for scrolls; cache-to-surface for repeats | AVC420 for video regions, AVC444 for full-chroma | "Mixed mode": region classification on the host. This is what we propose. |
| VNC / Tight | Per-rect zlib with palette/gradient filters; CopyRect for moved content; client cursor | JPEG for photo-like rects | Byte-efficient and exact; no temporal prediction. |
| Parsec, Moonlight/Sunshine | Video codec only | H.264/HEVC/AV1, HW decode | Built for games: every pixel moves, so the fixed decoder latency is amortised. |
| scrcpy | Video only | MediaCodec H.264/H.265 | Mirroring; not pixel-exact. |
| Apple Sidecar | HEVC end to end | HEVC | Apple controls both decoders, which have low fixed latency. |
| Duet | H.264 | H.264 | Astropad measured 85–95 ms. |
| Luna Display (LIQUID) | Proprietary, region based | — | 11–16 ms USB in Astropad's test, the best published. |
| Spacedesk | Dirty-rect updates (Desktop Duplication), JPEG/H.264 options | H.264 | Region updates on Windows. |

Our content is the RDP case, not the Parsec case:

- typing, cursor-adjacent edits, hovers, menus;
- Figma panels;
- scrolling text;
- occasionally a video.

The hybrid design spends a lot of machinery fighting H.264's limits: native tiles, a scaled
motion stream, a motion policy with EWMA cost tables, a still tracker, settle sets, PNG stills,
cold-decoder keyframes and the 1920×1088 decoder cap. A region codec makes most of that
unnecessary.

**Measured (prototype `tools/region_codec`, originally Rust `research/region-codec` at `cebaa66`;
real Chrome renders at 2400×1600, M5 single thread; full table in
`research/results/region-encode-m5.md`):**

| Workload (per frame) | Exact dirty area | zstd-1 | LZ4 | H.264 VT tile P-frame (lossy) | Encode (zstd-1) | Decode + canvas copy, M5 (LZ4) |
|---|---|---|---|---|---|---|
| Typing in a code editor | 1.0 kpx | **0.4 KB** | 0.5 KB | 1.1 KB | 0.01 ms | 0.004 ms |
| Hover through a layers list (Figma-like) | 61 kpx | 4.0 KB | 5.2 KB | 0.7 KB | 0.03 ms | 0.04 ms |
| Drag a button with a selection box | 14 kpx | 3.7 KB | 5.2 KB | — | 0.02 ms | 0.01 ms |
| Code-editor line scroll, no scroll detection | 0.79 Mpx | 145 KB | 233 KB | 5.7 KB | 1.0 ms | 1.1 ms |
| Same, with vertical-shift detection | 38 kpx | 4.7 KB | 6.4 KB | — | 0.02 ms | 0.04 ms |
| Web page scroll, 40 px/frame, no detection | 1.54 Mpx | 225 KB | 418 KB | — | 1.8 ms | 1.8 ms |
| Same, with vertical-shift detection | 70 kpx | 10 KB | 14 KB | — | 0.04 ms | 0.07 ms |

USB 2.0 carries ~35 MB/s, which is ~580 KB per 60 Hz frame or ~290 KB at 120 Hz.

- Even the worst text case without scroll detection (225 KB) fits at 60 fps: 13.5 MB/s.
- With scroll detection every UI workload is under 15 KB per frame. That also suits Wi-Fi
  (11 MB/s, ~180 KB per frame).
- PNG, the current stills format, is 2–4× larger than zstd-1 and slower. QOI sits between LZ4
  and zstd for size, with no advantage.
- XOR against the previous frame only helps hover-type changes; not worth a mode.

Lossless does **not** work for natural video or photos in motion: each frame would cost
several MB. These stay on H.264 (§3). The host decides per frame from the measured compressed
size, which is cheap because LZ4 runs at GB/s on the M5:

- compressed rects under a byte budget → lossless;
- otherwise, or for a region that changes every frame for more than ~200 ms → video region.

### 2.2 Hardware decode on Qualcomm Codec2: a fixed pipeline cost, not a throughput limit

From 17,000 recorded frames, decode time as a function of frame size:

| Frame bytes | s2 (1200×800) decode p50 / p95 | Native 2-tile set decode p50 |
|---|---|---|
| < 2 KB | **8.5 / 15.0 ms** | 17.9 ms |
| 2–5 KB | 8.5 / 11.1 | 18.8 |
| 5–10 KB | 8.4 / 10.3 | 19.5 |
| 10–20 KB | 8.3 / 9.9 | 17.9 |
| 20–50 KB | 8.5 / 10.7 | 19.0 |
| > 50 KB | 9.4 / 11.9 | 24.4 |

- **The latency is flat.** It is the depth of the Codec2 pipeline: input copy into an ION
  buffer, HAL IPC to `media.codec`, the firmware queue, output through a BufferQueue. It is not
  macroblock work.
- The same frames decode in software on the M5 in **0.19–0.23 ms** (libavcodec, one thread,
  `research/swdecode`; IDR 1.3–6 ms). An A78 is roughly 3–4× slower per core, so expect
  ~0.6–0.9 ms for a keystroke P-frame. The tablet run is pending (§4).
- **Instances serialize:** a 2-tile set costs twice one tile. More and smaller tiles therefore
  *add* latency for partial updates. Recommendation 10 in the earlier latency-floor note is
  wrong for this SoC.
- **NDK `AMediaCodec` async API:** it uses the same Codec2 path, so it has the same fixed cost.
  No gain is expected. The earlier note reached the same conclusion for the Java callback.
- **Intra refresh:** it spreads keyframe bytes, but it doesn't touch the fixed per-frame cost.
  It is useful only for wire spikes, which USB no longer has.
- **HEVC:** the SoC has `c2.qti.hevc.decoder.low_latency` (also capped at 1920×1088). CTS
  rates are ~2.2× AVC at 1080p, but that is throughput. Whether the *fixed* latency is lower is
  measured by `research/decode-lab` (pending).
- **AV1:** software only (`c2.android.av1.decoder`, "slow-cpu"). Not an option.
- **"Rewrite the decoder in Rust", honestly:**
  - The VPU is fixed-function, and its Codec2 HAL is vendor code. The tablet isn't rooted
    (`ro.debuggable=0`), so it can't be patched or replaced.
  - What *can* be replaced is the decision to use it. The lossless region decoder is ~200 lines
    of Rust (`lz4_flex`/zstd), already cross-compiled as a static aarch64 binary. In production
    it would be a small JNI library.
  - A software H.264 path (libavc through `c2.android.avc.decoder`, or openh264/ffmpeg linked
    through the NDK) is the middle option for small *lossy* regions. It is measured in the same
    lab run.
  - Rust-native H.264 decoders aren't production quality. If one is needed, wrap openh264 or
    ffmpeg.

### 2.3 Tablet display path: the SurfaceFlinger queue is the largest single stage

- **Today:** decoders → SurfaceTexture → GL compositor → `eglSwapBuffers` (interval 0, present
  time "now") on one SurfaceView. SurfaceFlinger shows it as a DEVICE layer (good: no GPU
  composition, pre-rotated). Then it waits in the queue: SF duration 12.33 ms plus up to one
  8.3 ms period until the next SF wake.
- **Front-buffered rendering is supported here.** The device EGL exports
  `EGL_KHR_mutable_render_buffer` and `EGL_ANDROID_front_buffer_auto_refresh`, the mechanism
  behind Android's low-latency stylus path. androidx `GLFrontBufferedRenderer` uses it on
  older releases and `SurfaceControl` front buffers on 13+.
  - An EGL window surface switched to `EGL_SINGLE_BUFFER` with auto-refresh is re-latched by SF
    every vsync, while the app draws into the buffer that is on screen.
  - A change shows up at the next scan-out of its rows: mean ~4 ms instead of ~14.5. The
    expected gain is **~10–14 ms on every frame**, video included.
- **Costs and risks of the front buffer:**
  - **Tearing.** A write that lands mid-scan shows half old, half new for one 8 ms refresh.
    Small UI rects rarely tear visibly. For large motion we can switch the surface back to
    double buffering per frame (the extension allows that), or beam-race: scan-out runs along
    the panel's long axis at a known rate from the vsync timestamp, so a rect can be written
    when the beam is elsewhere.
  - **Composition.** HWC must keep the shared buffer as a DEVICE layer. GPU composition every
    vsync would put SF's duration back. `research/present-lab` checks this.
- **SurfaceView per decoder (HWC overlays) instead of GL:** this removes ~4.8 ms of compositor
  hop for video. But the panel is natively portrait, so landscape YUV layers need the single
  rotator (round 1 measured GPU fallback), and stills/canvas composition gets harder. Not
  recommended. A GL canvas that is the source of truth is the better primitive.
- **`SurfaceControl` direct with `setFrameTimeline`/ADPF:** atomic and lets us aim at a vsync,
  but it is still SF-latched (floor 12.3 ms). Useful for the video path's double-buffered
  presents, but no substitute for the front buffer.
- **Buffer counts:** more buffers only add queueing. The production surface needs one shared
  buffer (front) and at most two for the double-buffered fallback.

### 2.4 Mac side

- **120 Hz virtual display.** Ask `CGVirtualDisplayMode` for 120 Hz and keep capturing every
  composite. This halves stage 1 (−~4 ms) and lets Mac apps animate at 120. A UI-region path
  has no fixed decode cost, so sending at up to 120 Hz is cheap for small changes. It needs a
  Mac-display slot to verify that SCK keeps up and that dirty reporting stays sane.
- **Capture API.** Keep ScreenCaptureKit; `CGDisplayStream` is deprecated. There is no public
  way to read the virtual display's IOSurface sooner. The ~3–5 ms WindowServer composite wait
  is real work that any reader waits for.
- **Change detection on Metal, measured:** exact per-16 px block flags plus per-row hashes over
  2400×1600, including commit, wait and readback.
  - **0.45–0.96 ms p50** with pooled IOSurfaces (as SCK delivers them);
  - 1.1 ms worst case, with a new surface every frame;
  - the reverted CPU diff cost 3–9 ms (Metal prototype, `research/results/metal-diff-m5.txt`,
    code at `cebaa66`).
  - This replaces SCK's unreliable dirty rects, the root cause of most wrong policy switches
    in the flight recordings. The row hashes feed scroll detection; the prototype's CPU scroll
    match (19 ms) is a reference implementation only.
- **Scaling the video region:** do it on Metal in the same pass instead of VTPixelTransfer
  (2.1 ms p50 / 7.8 p95 today).

### 2.5 Parallelism and buffering

- **Buffers don't help on their own.** Every queue in this pipeline adds latency. The ack pacer
  already exists because queues hurt. "Buffer more on RAM" helps only as a cache, not as a
  queue:
  - The tablet keeps the whole desktop as a RAM/GPU-resident canvas texture (15 MB). A
    content-addressed block cache (RDP's cache-to-surface), with a few hundred MB on the
    tablet, would make tab switches and window re-exposures cost a hash, not pixels.
- **What parallelism works:**
  - CPU cores on the tablet: decompress large updates in bands across the 2 A78s and 6 A55s.
  - GPU on both sides: diff and scale on Metal; upload and composite on Adreno.
- **What doesn't:**
  - more decoder instances (they serialize on the VPU, §2.2);
  - pipelining tiles through stages, which only helped because decode was slow.
- **Warm decoders:** with the video path used only for video regions, one warm H.264 decoder
  at the largest video size is enough. The cold-decoder 55 ms disappears from UI updates
  because they never touch a decoder.

## 3. Proposed target architecture

```text
Mac (Swift engine; the same design for the Windows Rust engine with DXGI dirty rects + D3D11 compute)
  CGVirtualDisplay @120 Hz → SCK (IOSurface, every composite)
    → Metal pass: exact 16 px dirty blocks + row hashes (+ scaled copy of video regions)
    → classifier per region:
        scroll/move  → COPY(src rect, dst point)           (tiny)
        UI/text      → RECT(x,y,w,h, zstd-1|LZ4 RGB/RGBA)   (exact, ≤ budget)
        video-like   → VIDEO(region, H.264/HEVC frame)      (one warm HW encoder, ≤1920×1088)
        cursor       → CURSOR_POS / CURSOR_SHAPE           (already exists)
    → one ordered, ack-paced TCP stream (existing crypto/framing)
Tablet (Kotlin + Rust JNI)
  reader → region decoder (Rust, multi-core for large updates) → glTexSubImage2D into the canvas texture
         → video decoder (one warm MediaCodec → SurfaceTexture) → drawn into its region of the canvas
  canvas = source of truth (RAM/GPU), damage-tracked
  present: front buffer (EGL single-buffer + auto-refresh) for UI damage;
           double-buffered swap for large motion or when tearing would show; per-frame choice
```

What this removes:

- the 2×2 native tiles and their 1920×1088 workaround;
- the scaled motion ladder for UI;
- the motion policy's EWMA tables;
- PNG stills, the still tracker and settle sets, because UI is exact on the first frame;
- idle-refresh keyframes;
- cold-decoder keyframes on the UI path.

What stays: framing, crypto, pairing, ack pacing, client cursor, input.

Full-screen video stays scaled at ≤1632×1088. YouTube/Twitch sources are ≤1080p, so little
detail is lost, and one decoder instance avoids the serialization.

## 4. What still needs measuring (exclusive tablet time)

Everything below is prepared and builds. None of it has run on the tablet, because the tablet
belongs to perf round 4.

| Run | Command | Time | What it settles |
|---|---|---|---|
| A. Decode lab | `research/decode-lab/run.sh <corpus> <payloads>` | ~10 min, no screen use, adb push ~80 MB | Per-frame queue→output on the tablet: HW AVC (Surface vs ByteBuffer), SW `c2.android.avc.decoder`, HW HEVC LL, on typing/hover/scroll tile streams. Plus lossless LZ4/zstd/QOI decode + canvas copy on one A78. |
| B. Present lab | `research/present-lab/` (APK; install a separate package `com.andresmarpz.sidetab.presentlab`, uninstall afterwards) | ~20 min, owns the screen | Whether the single-buffer switch takes effect (`EGL_RENDER_BUFFER`). `dumpsys SurfaceFlinger` composition of the shared buffer (must stay DEVICE). Swap → present for double-buffered mode. glTexSubImage2D upload cost (64² … 2400×1600, direct vs PBO). |
| C. Glass check | present-lab `--es trigger touch` + a 240 fps phone camera | ~10 min with the user | Touch → photon, double vs single buffer: the real size of the front-buffer gain. |
| D. Mac 120 Hz VD | a 120 Hz `CGVirtualDisplayMode` in a test build | ~15 min of the Mac display | SCK delivery at 120, stage 1 halved, dirty sanity. |

How each result changes the plan:

- **If A shows LZ4 decode of a 1.5 Mpx rewrite above ~5 ms on one A78:** split large updates
  into bands across cores, or keep H.264 for full-page rewrites without a scroll match.
- **If B shows the shared buffer drops to GPU composition:** fall back to aiming
  double-buffered presents at the SF deadline (`SurfaceControl` + frame timeline), which is
  worth a few ms, not 10+.

## 5. Ranked recommendations

| # | Change | Expected gain (p50) | Cost | Risk | Evidence |
|---|---|---|---|---|---|
| 1 | **Lossless region path for UI** (Metal diff + zstd-1/LZ4 rects + COPY for scrolls → glTexSubImage2D into a canvas). H.264 only for video-like regions. | Typing/UI: −8.5 decode, −5.6 encode, −2 scale, −1–3 compositor; exact pixels on the first frame (no settle, no stills). **~−17 ms**, and p95 gains more (no cold decoders, no policy flips). | L (protocol v4 message types, Swift + Rust + Kotlin/JNI) | Medium: classifier quality on photo-heavy UI; bytes for big non-scroll rewrites (225 KB/frame measured, fits USB at 60). | §2.1 table; flight decode-vs-bytes; SW decode 0.2 ms vs HW 8.5. |
| 2 | **Front-buffered present** (EGL mutable render buffer + auto-refresh; per-frame fallback to double buffering for large motion). | **−10–14 ms** on every frame, video too. | M | Medium: tearing; HWC must keep the layer DEVICE. Run B decides. | Extensions present on this device; SF 12.33 ms duration measured. |
| 3 | **120 Hz virtual display**, capture every composite. | −4 ms (stage 1); 120 Hz UI motion. | S | Medium (private API) | Arithmetic; the latency-floor note. |
| 4 | **Metal change detection + scaling** (replaces SCK dirty rects and VTPixelTransfer). | −2 ms scale, correct dirty info (fewer wrong switches) | S–M | Low | 0.45–0.96 ms measured. |
| 5 | **Partial redraw in the compositor** (damage-only uploads and draws, `EGL_KHR_partial_update` / scissor). | −1–3 ms stage 9 | S | Low | Stage timings: full-canvas draw 1.6–2.7 ms, swap 1–1.6. |
| 6 | **Video region path: one warm decoder, region-sized**, HEVC if run A shows lower fixed latency. | Video: keeps 8.5 ms; HEVC maybe −2–4 | M | Low–medium | CTS rates; run A. |
| 7 | **Block cache** (content-addressed, tablet RAM). | Big re-exposures go from KB to bytes | M | Low | RDP practice; not measured. |
| — | **Don't:** more/smaller tiles, an async/NDK MediaCodec, more buffers, AV1, patching Codec2. | 0 or negative | | | §2.2 |

## 6. Migration plan (shippable at every step)

1. **Measure (now).** Runs A–D. Kill or confirm recommendations 1–2 and 6 before building.
2. **Front buffer behind a flag** (tablet only, no protocol change). The GL compositor already
   owns the only SurfaceView. Add the single-buffer switch, damage-only draw and a
   double-buffer fallback. Ship it if glass p50 drops ≥8 ms with acceptable tearing.
3. **Metal diff on the Mac** (host only). It feeds today's policy and stills with exact dirty
   blocks, which removes the whole-window false claims. 120 Hz virtual display behind a flag.
4. **Protocol: RECT/COPY messages, negotiated in HELLO** (`"regions":["zstd","lz4"]`).
   - The tablet uploads into its existing canvas texture. The host first uses them only where
     stills go today, for settled blocks; this replaces PNG with lossless rects at a fraction
     of the bytes.
   - Then for small live changes under the byte budget: typing and hovers go exact and skip
     the decoder.
5. **Classifier takes over motion.** Scroll detection gives COPY plus the exposed band.
   Video-like regions use the warm video decoder. The scaled ladder, the motion policy tables
   and the settle sets retire once the flight recorder shows them unused.
6. **Windows engine** follows with DXGI Desktop Duplication dirty/move rects (which already
   provide COPY) and D3D11 compute for the diff.

## Prototypes and data

- `tools/region_codec/`: corpus renderer (headless Chrome, offscreen) and the Blood
  encode/decode study (uses `core/` codecs). `research/results/region-*.md` are the M5 numbers;
  the original Rust study is in commit `cebaa66`.
- `research/swdecode/`: libavcodec per-frame decode timer. `research/results/swdecode-m5.txt`.
- `research/metal-diff/` (removed): Metal exact block diff + row hashes.
  `research/results/metal-diff-m5.txt`; code in commit `cebaa66`.
- `research/decode-lab/`: on-device decode matrix (run A).
- `research/present-lab/`: front-buffer vs double-buffer present and upload test APK (runs B, C).
- Tablet facts (read-only, 2026-12-06):
  - `dumpsys SurfaceFlinger`: 120 Hz, app/SF durations 11.67/12.33 ms, the Sidetab SurfaceView
    as a DEVICE layer, pre-rotated. EGL extensions include `EGL_KHR_mutable_render_buffer` and
    `EGL_ANDROID_front_buffer_auto_refresh`.
  - Media codecs: AVC/HEVC/VP9 hardware (low-latency variants) capped at 1920×1088. AV1 and
    HEVC software only. `c2.android.avc.decoder` up to 2048×2048.
