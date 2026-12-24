# Latency lab

Closed-loop benchmark: the real engine with `--fake-source`, a simulated tablet that speaks
protocol v3 and decodes the payloads, and a model of the measured tablet and links. One honest
score per workload and transport, short enough to run on every change.

## Run

`./dev bench` is the quick way: it compares the current source with the baseline commit. For one
engine or a special case, use the lab directly:

```sh
python tools/latency_lab.py --engine build/sidetab-engine                  # all workloads x 3 links
python tools/latency_lab.py --engine build/sidetab-engine --scenario typing --links usb
python tools/latency_lab.py --engine build/sidetab-engine --validate       # check model vs notes
python tools/latency_lab.py --engine A --compare B --scenario page_scroll --links usb --seeds 1,2
```

The full 10 workloads x 3 links run takes about 2.5 minutes (seed 1, 3.4 s per run). The Python
venv needs `cryptography`, `zstandard`, `lz4`, `av` and `pillow`. Lint and release builds run in
the quiet lock; the lab starts an engine per run and uses loopback sockets.

### Fake source workloads

Each scene is deterministic from its tick and seed (`SIDETAB_FAKE_SEED`). Content changes at
60 Hz unless a keystroke cadence says otherwise. `SIDETAB_CAPTURE_FPS` sets 60 or 120.

```sh
SIDETAB_FAKE_SCENARIO=typing SIDETAB_FAKE_SEED=1 SIDETAB_CAPTURE_FPS=60 \
  build/sidetab-engine --fake-source --no-bonjour --control-stdio --port 7940 --data-dir /tmp/lab
```

Replace the scenario with any name below; the lab adds the matching `--fake-source` flags.

| Workload | What changes | Stops at tick |
|---|---|---|
| `typing` | text editor, one key every 8 ticks, caret moves | 144 |
| `caret_spinner` | 64 px corner spinner every tick + typing every 8 ticks + caret blink | 144 |
| `code_scroll` | code window scrolls 4 px/tick, whole pixels | 144 |
| `page_scroll` | full page scrolls 8 px/tick, whole pixels | 144 |
| `window_drag` | 900x600 text window bounces in whole pixels from tick 6 | 144 |
| `video_window` | 2 px noise video in a window beside static chat text | 144 |
| `fullvideo` | 8 px noise video fills the canvas below the bar | 144 |
| `app_switch` | three full-canvas layouts switch at ticks 0, 60 and 120 | 120 |
| `long_still` | one static report window, no later frames | 0 |
| `mix` | typing, code scroll, drag and video window overlapping; video runs throughout | 144 |
| `real_drag` | 960x640 window with screenshot text and photos, shadow and round corners, dragged over a wallpaper with changing speed and direction | 144 |

`real_drag` is as hard to compress as a tablet drag (166 KB a frame with copy off; the tablet
runs show 165 KB). `tools/drag_picture.py` builds its picture into `build/lab/` from the macOS
wallpaper and a local Chrome screenshot. The picture is not committed and the scene is not in
the default rows: run it with `--scenario real_drag`.

The old (unscripted) fake pattern is untouched and still runs when `SIDETAB_FAKE_SCENARIO` is
unset.

### Timestamp in pixels

The top 64 px band is 48 data cells (24x64 px each): cells 0-15 carry the low 16 bits of the
tick; cells 16-47 carry the low 32 bits of the content creation time in microseconds (engine
clock, `CLOCK_UPTIME_RAW`). Twenty-nine cells to their right carry low tick bits in vertical
stripes; each block covering the bar changes on every content change, so every capture REGION
carries all 48 data cells and a partial region can be stamped too. Decoders read the bar from
full pixels (REGION/STILL) or the scaled H.264 picture; creation time is unwrapped against the
arrival time. The bar is metadata and is excluded from picture-error comparison.

## Model

All hardware and link numbers live in `tools/lab_model.py` with their source in
`docs/research-log.md` ("Hard facts about the hardware") and `docs/benchmarks.md`. The modeled
tablet pipeline is:

- decode: serialized H.264 decoder: 8.6 ms P-frame, 35 ms scaled IDR, 105 ms tile IDR,
  4.5 ms per tile P; REGION decompress + RGBA expand at codec speed (0.05 ms floor), PNG still;
- compose: one GPU queue: region upload 3.5 ms floor + 5.2 ms full-canvas share + 0.7 ms draw,
  video 4.5 ms release/update/draw/swap;
- present: 120 Hz panel vsync grid, swap to scan-out = SF 12.33 ms then the next vsync
  (median 16.7 ms, 16-18 ms measured);
- ACK after swap (PRESENTED_ACK), paced through the modeled link back to the host;
- startup: the client asks for a keyframe when CONFIG arrives, as the tablet app does once its
  sink exists; the host holds capture until that request (120 ms cap), and with lossless regions
  the opening refresh REGION is submitted before the hidden prime so its first picture does not
  wait behind the prime's first-encode warm-up;
- link: FIFO serialization at 36 MB/s USB (2.4/3.3 ms RTT), 11.1 MB/s Wi-Fi (9.2/13 ms RTT,
  110 stalls/min), 7 MB/s bad Wi-Fi (16/54 ms RTT, 170 stalls/min); propagation plus seeded
  tail jitter and receive stalls. HOST_PING/PONG RTT is modeled so the engine's link meter sees
  the link class.

The simulator is the real protocol client: v3 commit-reveal handshake and pairing, encrypted
frames, HELLO offering hybrid rungs, zstd/lz4/raw REGION and PNG stills. It decodes every
REGION (zstd/lz4/raw), STILL (PNG) and H.264 frame (PyAV), checks every lossless byte and
H.264 timestamp against the Python mirror of the scene (`tools/lab_scene.py`), tracks lossless
block ownership (DIRTY), and reports verification errors. `dual_emit` counts a content tick
that sent both a stamped REGION and video. Offline verification runs after the real-time run;
the live loop only models timing and schedules ACKs.

### Score meanings

- **visible p50/p95/p99/max**: content creation (pixel stamp) to modeled scan-out.
- **present p50/p95**: content creation to modeled swap (what the tablet reports in PRESENTED).
- **FPS**: unique content changes shown over the motion window (tick0 excluded when there are
  later changes; `long_still` is n/a).
- **interval p99**, **repeated/dropped**: unique-frame present intervals; 120 Hz refresh slots
  during motion that show the same picture vs updates superseded before a slot.
- **exact after motion stops**: first visible time after the last content change when every
  block below the timestamp bar is covered by verified lossless pixels matching the final
  picture.
- **MAE %**: decoded H.264 base picture vs scaled true content, sampled every 3rd frame,
  timestamp bar excluded (lossless updates are verified exact, error 0).
- **Mbps / CPU ms per frame / skips**: wire bytes over the run; engine process CPU delta over
  shown changes; missing change ticks and engine telemetry skip reasons (`pendingSets`,
  `tabletBehind`, `backlog`).
- **stages**: median content -> engine wire arrival -> modeled link -> tablet decode/compose ->
  swap -> scan-out, plus engine telemetry stages (`source_build`, `cap->enc`, `encode`).

## Model against the measured tablet (old notes)

`--validate` replays the matching workloads on USB and compares with the
`night-0607-final` sanity pass (`docs/benchmarks.md`). Measured glass is display time to
scan-out; model visible is content creation to scan-out, so it omits the app composite wait
and SCK callback but includes the fake source.

| Workload | Measured p50/p95 | Model p50/p95 | Delta p50/p95 | Measured FPS | Model FPS |
|---|---|---|---|---|---|
| typing | 24.3 / 32.0 | 23.9 / 28.4 | -0.4 / -3.6 | 8.3 | 7.9 |
| caret_spinner | 18.2 / 18.7 | 23.9 / 28.2 | +5.7 / +9.5 | 59.7 | 59.6 |
| page_scroll | 41.4 / 49.2 | 41.3 / 44.4 | -0.1 / -4.8 | 58.6 | 60.0 |
| window_drag | 36.2 / 52.5 | 28.5 / 32.5 | -7.7 / -20.0 | 48.1 | 60.0 |
| video_window | 38.9 / 47.1 | 40.2 / 44.0 | +1.4 / -3.1 | 58.1 | 59.2 |
| fullvideo | 37.0 / 45.7 | 39.7 / 45.9 | +2.7 / +0.2 | 56.2 | 58.3 |

Where it is off: `caret_spinner` is overestimated (the model charges 3.5 ms upload floor plus
4.4 ms compose for a tiny region; the real tablet path is cheaper); `window_drag` is
underestimated because the synthetic drag is lossless in the model while the real bench drag
has more region/video mixing and tail; the old notes also differ in app/scene cadence. The
H.264 and scroll stages line up within a few ms. p95 is systematically slightly low: the
model has no file-cache/WindowServer/OS jitter beyond link stalls and vsync quantization.

## Real tablet calibration and device judge

The lab can drive the real paired tablet with the same engine and scripted content. Hold both
locks per run, released between runs:

```sh
lockf -k "$TMPDIR/opencode/tablet.lock" lockf -k "$TMPDIR/opencode/quiet.lock" \
  python tools/latency_lab.py --device --engine build/sidetab-engine --scenario typing --seconds 3.0
python tools/latency_lab.py --device-all --engine build/sidetab-engine
```

`--device` starts the engine with the harness data copy, runs the app over adb reverse, reads
telemetry (`sent`, `pres`, `sync`, `region`, `skip`), maps tablet clock to host with RTT-synced
samples, takes a final screenshot and compares it to the final reference scene. `--device` first
runs `adb shell dumpsys trust` and exits 3 with `TABLET LOCKED: stop, no measurement, tell the
lead` when `deviceLocked=1`; `--device-all` stops on the same status. Device latency is content
creation to tablet present (swap); the simulated comparison is `present_ms`
(visible adds the modeled SF scan-out wait). Screenshot MAE is 0.01% and 0.33% bad blocks
(the Android edge pill only).

| Workload | Sim present p50/p95 | Device present p50/p95 | Sim visible p50/p95 | Device FPS | Sim FPS | Device exact | Device MAE % |
|---|---|---|---|---|---|---|---|
| typing | 7.6 / 9.2 | 5.0 / 10.4 | 24.1 / 28.0 | 7.5 | 7.9 | 4.8 | 0.01 |
| caret_spinner | 7.7 / 9.5 | 8.5 / 14.7 | 23.4 / 28.5 | 58.2 | 59.6 | 8.8 | 0.007 |
| page_scroll | 23.7 / 25.7 | 25.0 / 30.4 | 41.6 / 44.1 | 57.8 | 60.0 | 148.0 | 0.009 |
| window_drag | 12.6 / 13.9 | 9.4 / 17.2 | 27.4 / 33.2 | 60.0 | 60.0 | 8.2 | 0.007 |
| video_window | 24.0 / 30.3 | 28.3 / 114.6 | 40.1 / 46.5 | 57.4 | 58.8 | 163.2 | 0.007 |
| fullvideo | 23.9 / 29.9 | 23.8 / 50.9 | 39.9 / 45.8 | 55.4 | 58.3 | 169.1 | 0.007 |

Where the model is still off against the device: video tails on the tablet are much larger
(`video_window` p95 114.6 vs 30.3 ms, `fullvideo` 50.9 vs 29.9 ms) because the model's decoder
is a fixed 8.6 ms and has no occasional real decode/queue hiccup; the device also skips 5-8
video updates vs 1-2 modeled. p50 stage costs and exactness convergence (148-169 ms device vs
150-200 ms modeled) agree. The 120 Hz panel phase and OS jitter add run-to-run p95 movement
(~1-3 ms); same-seed repeat p50 differs by 0.5 ms on typing.

## Baseline (seed 1, 3.4 s per run, 146 s total for 30 runs)

### Baseline: visible p50/p95/p99/max ms, FPS, refresh slots, exact, error, bytes, CPU, skips
| Workload | Link | Visible p50/p95/p99/max ms | FPS | Interval p99 | Rep/Drop | Exact ms | MAE % | Mbps | CPU ms/f | Skips |
|---|---|---|---|---|---|---|---|---|---|---|
| typing | usb | 25.0/26.98/33.87/33.87 | 7.88 | 141.67 | 255/0 | 24.09 | - | 0.11 | 2.778 | 0 |
| typing | wifi | 29.51/60.83/63.3/63.3 | 7.88 | 166.67 | 251/0 | 31.26 | - | 0.11 | 2.778 | 0 |
| typing | badwifi | 31.87/36.25/73.45/73.45 | 7.88 | 175.0 | 255/0 | 34.96 | - | 0.11 | 2.222 | 0 |
| caret_spinner | usb | 23.78/28.47/42.28/77.08 | 59.58 | 25.0 | 139/1 | 26.33 | - | 0.78 | 0.769 | 1 (pendingSets:1) |
| caret_spinner | wifi | 27.18/47.99/61.18/66.78 | 59.17 | 50.0 | 151/7 | - | - | 0.78 | 0.845 | 2 (pendingSets:1, tabletBehind:1) |
| caret_spinner | badwifi | 34.27/61.18/83.83/88.11 | 56.67 | 66.67 | 157/13 | 28.3 | - | 0.75 | 1.029 | 8 (pendingSets:1, tabletBehind:7) |
| code_scroll | usb | 36.62/40.67/41.06/42.94 | 60.0 | 25.0 | 140/0 | 40.54 | - | 32.24 | 4.46 | 0 |
| code_scroll | wifi | 47.34/64.56/80.39/81.43 | 57.84 | 50.0 | 144/3 | - | - | 31.13 | 4.03 | 5 (tabletBehind:5) |
| code_scroll | badwifi | 58.11/92.12/108.0/114.2 | 43.17 | 66.67 | 179/5 | 56.4 | - | 23.46 | 4.3 | 39 (tabletBehind:39) |
| page_scroll | usb | 39.8/45.34/51.78/52.21 | 60.0 | 25.0 | 139/0 | 187.01 | 3.298 | 37.98 | 2.086 | 0 |
| page_scroll | wifi | 50.08/90.96/107.66/109.48 | 54.82 | 50.0 | 143/0 | 209.5 | 3.289 | 35.55 | 2.283 | 12 (tabletBehind:12) |
| page_scroll | badwifi | 64.43/209.3/289.78/295.09 | 36.69 | 75.0 | 177/0 | 206.16 | 3.219 | 25.3 | 2.941 | 54 (tabletBehind:54) |
| window_drag | usb | 29.2/33.08/37.13/37.71 | 60.0 | 25.0 | 138/0 | 29.74 | - | 7.77 | 2.086 | 0 |
| window_drag | wifi | 33.61/48.48/66.52/70.65 | 58.71 | 41.67 | 145/5 | - | - | 7.58 | 1.985 | 3 (tabletBehind:3) |
| window_drag | badwifi | 40.09/73.43/81.09/88.93 | 52.66 | 66.67 | 165/8 | 56.25 | - | 6.77 | 2.049 | 17 (tabletBehind:17) |
| video_window | usb | 41.87/44.03/76.72/120.86 | 58.75 | 25.0 | 137/0 | 151.6 | 4.201 | 37.26 | 1.702 | 3 (pendingSets:2, tabletBehind:1) |
| video_window | wifi | 50.45/114.92/174.6/200.27 | 54.58 | 50.0 | 138/2 | 170.69 | 4.202 | 35.28 | 1.832 | 13 (pendingSets:1, tabletBehind:12) |
| video_window | badwifi | 63.04/222.69/246.22/254.95 | 38.75 | 66.67 | 170/0 | 183.38 | 4.204 | 26.1 | 2.258 | 51 (pendingSets:1, tabletBehind:50) |
| fullvideo | usb | 40.38/46.6/98.72/133.12 | 58.33 | 25.0 | 137/1 | 205.76 | 9.339 | 37.85 | 2.0 | 4 (pendingSets:2, tabletBehind:2) |
| fullvideo | wifi | 51.03/224.06/242.34/244.07 | 51.25 | 50.0 | 142/0 | 223.77 | 9.231 | 36.02 | 2.114 | 21 (pendingSets:2, tabletBehind:19) |
| fullvideo | badwifi | 64.84/430.66/437.68/439.16 | 34.58 | 66.67 | 170/0 | 263.05 | 9.155 | 26.72 | 2.892 | 61 (pendingSets:2, tabletBehind:59) |
| app_switch | usb | 48.11/53.63/53.63/53.63 | 1.97 | 1008.33 | 120/0 | 53.63 | - | 0.86 | 35.0 | 0 |
| app_switch | wifi | 58.3/59.49/59.49/59.49 | 1.97 | 1008.33 | 120/0 | 59.49 | - | 0.86 | 35.0 | 0 |
| app_switch | badwifi | 61.21/75.18/75.18/75.18 | 1.97 | 1016.67 | 121/0 | 75.18 | - | 0.86 | 30.0 | 0 |
| long_still | usb | 89.71/89.71/89.71/89.71 | 0.0 | - | 0/0 | 89.71 | - | 0.34 | 30.0 | 0 |
| long_still | wifi | 97.59/97.59/97.59/97.59 | 0.0 | - | 0/0 | 97.59 | - | 0.34 | 20.0 | 0 |
| long_still | badwifi | 111.49/111.49/111.49/111.49 | 0.0 | - | 0/0 | 111.49 | - | 0.34 | 20.0 | 0 |
| mix | usb | 41.58/47.7/91.26/117.45 | 58.75 | 25.0 | 136/0 | 163.21 | 4.618 | 36.95 | 2.27 | 3 (pendingSets:1, tabletBehind:2) |
| mix | wifi | 50.73/127.76/167.6/192.55 | 48.33 | 50.0 | 153/0 | - | 4.607 | 31.75 | 2.5 | 28 (pendingSets:1, tabletBehind:27) |
| mix | badwifi | 65.31/222.16/239.01/247.27 | 36.25 | 83.33 | 178/0 | 210.43 | 4.626 | 24.51 | 3.103 | 57 (pendingSets:1, tabletBehind:56) |

## Where the time goes (USB medians, ms)

| Workload | Engine | Link | Tablet | Decode | Compose | Swap->visible | Source build | Cap->enc | Encode |
|---|---|---|---|---|---|---|---|---|---|
| typing | 1.6 | 1.25 | 22.15 | 0.68 | 4.37 | 17.1 | 0.2 | 0.01 | 0.59 |
| caret_spinner | 1.34 | 1.26 | 21.24 | 0.68 | 4.37 | 16.1 | 0.2 | 0.01 | 0.51 |
| code_scroll | 2.91 | 3.86 | 29.76 | 7.53 | 6.22 | 16.01 | 0.71 | 0.02 | 1.32 |
| page_scroll | 6.47 | 4.15 | 29.26 | 8.6 | 4.5 | 16.06 | 0.46 | 1.19 | 4.66 |
| window_drag | 2.03 | 1.88 | 25.29 | 3.55 | 5.15 | 16.83 | 0.56 | 0.01 | 0.68 |
| video_window | 6.52 | 4.12 | 31.24 | 8.6 | 4.5 | 18.14 | 0.54 | 1.19 | 4.58 |
| fullvideo | 6.95 | 3.79 | 29.63 | 8.6 | 4.5 | 16.5 | 0.45 | 1.67 | 4.65 |
| app_switch | 4.19 | 4.05 | 45.4 | 19.07 | 9.35 | 16.97 | 1.6 | 0.02 | 3.33 |
| long_still | 40.02 | 5.13 | 44.56 | 19.25 | 9.4 | 15.91 | 1.62 | 0.04 | 38.15 |
| mix | 6.7 | 4.02 | 31.01 | 8.6 | 4.5 | 17.67 | 0.76 | 1.24 | 4.59 |

## Largest avoidable waits, ranked

1. Exactness after motion stops: 150-220 ms after the last content change on scroll/video/mix,
   while the lossless settle timer is 100 ms and the settle poll is 25 ms; final updates can
   still be skipped (`pendingSets`, `tabletBehind`) and never retried once motion stops.
2. Tablet presentation floor: SF swap -> scan-out ~16-17 ms and region upload/compose
   ~4-6 ms per update; the biggest fixed component for every workload. Device present median
   5-25 ms shows the table's present path; scan-out adds the modeled 16-17 ms.
3. Video decode/encode: 8.6 ms serialized decode + ~4.6 ms encode + 1.2-1.9 ms capture->encode
   start; device tails (50-115 ms p95) are driven by occasional decode/queue stalls, not p50.
4. Pacing with 3 unacked frames: fullvideo/video_window reach 58-59 FPS USB and 51-55 FPS
   Wi-Fi with `tabletBehind` skips 1-12 (USB/Wi-Fi) and 50-59 (bad Wi-Fi); the ack window does
   not account for measured link + decode time.
5. Capture-to-encode start: 0.45-0.76 ms source build plus 1.2-1.9 ms capture->encode and
   4.6 ms encode; parallel diff/scale/pack and starting the encoder before the whole frame is
   packed can cut 1-3 ms on motion.
6. Startup and keyframes: first frame / long_still ~90-110 ms, app_switch ~55 ms, video tails
   with keyframe/decoder warmup; startup pendingSets skips 1-2.
7. Region cost on big lossless updates: code_scroll/page_scroll decode 7.5-8.6 ms and
   window_drag lossless model 13 ms present (device 9 ms, but device p95 17 ms); region choice
   and decode/compression budget matter on Wi-Fi where `tabletBehind` grows.
