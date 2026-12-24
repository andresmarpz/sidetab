"""Hardware and link model for the latency lab. Every number names its source.

Sources are docs/research-log.md ("Hard facts about the hardware"), docs/benchmarks.md and
the architecture notes. Numbers marked "assumption" are not measured; the lab reports them
as model uncertainty.
"""

# ---- Tablet (TCL TAB A1 Plus, SM4450 / Adreno 613, 2400x1600, 120 Hz) ---------------------

# research-log.md Hard facts: HW AVC decoder ~8.5-8.8 ms per P-frame regardless of size,
# decoder instances serialize on the VPU, IDR 87-130 ms on a 1200x800 tile.
DECODE_P_MS = 8.6
DECODE_TILE_KEY_MS = 105.0          # midpoint of measured 87-130 ms
# benchmarks.md Hybrid motion stream note 4: a scaled rung switch is one IDR (~35 ms).
DECODE_SCALED_KEY_MS = 35.0
# benchmarks.md Round 3: 4 tiles decode ~17-20 ms (serialized). Model 4.5 ms per tile P.
DECODE_TILE_P_MS = 4.5

# research-log.md Hard facts: SF duration 12.33 ms at 120 Hz, vsync 8.333 ms; swap -> visible
# p50 16-18 ms at 120 Hz. Visible = next vsync after swap + SF duration.
VSYNC_MS = 1000.0 / 120.0
SF_DURATION_MS = 12.33

# Hard facts: glTexSubImage2D floor ~3.5 ms per synced call, full 2400x1600 8.7 ms;
# fullscreen textured draw 4.5 ms.
UPLOAD_FLOOR_MS = 3.5
UPLOAD_FULL_MS = 8.7
VIDEO_COMPOSE_MS = 4.5              # release + updateTex + draw + swap (Round 3 stages, ~4.5-6)
REGION_DRAW_MS = 0.7                # assumption: overlay draw/swap bookkeeping beyond upload
STILL_PNG_DECODE_MS = 1.5           # assumption: PNG decode + upload setup inside UPLOAD_*

# Hard facts: region decode on one core: typing 0.05 ms, drag 0.34 ms, full-page scroll
# ~20 ms zstd / 8 ms LZ4 (without COPY). Raw expansion dominates.
REGION_DECODE_FLOOR_MS = 0.05
REGION_DECODE_RAW_BYTES_PER_S = 600_000_000.0   # fits 11.5 MB -> ~19 ms
# assumption: the tablet GPU pass for COPY ops, not measured; spec 04 allows p95 <= 2 ms.
REGION_COPY_MS = 1.0

# Current-signal constants used by benchmark logs.
PANEL_HZ = 120.0
FULL_PIXELS = 2400 * 1600

# ---- Links ---------------------------------------------------------------------------------

class LinkConfig:
    def __init__(self, name, bytes_per_s, rtt_p50_ms, rtt_p95_ms, stalls_per_min,
                 stall_min_ms, stall_max_ms, note):
        self.name = name
        self.bytes_per_s = float(bytes_per_s)
        self.rtt_p50_ms = float(rtt_p50_ms)
        self.rtt_p95_ms = float(rtt_p95_ms)
        self.stalls_per_min = float(stalls_per_min)
        self.stall_min_ms = float(stall_min_ms)
        self.stall_max_ms = float(stall_max_ms)
        self.note = note

    @property
    def p50_us(self):
        return self.rtt_p50_ms * 1000.0

    @property
    def p95_us(self):
        return self.rtt_p95_ms * 1000.0


LINKS = {
    # research-log.md Hard facts: USB adb reverse ~35-36 MB/s (288 Mbps), RTT 2.4 ms p50.
    "usb": LinkConfig(
        "usb", 36_000_000, 2.4, 3.3, 0.0, 0.0, 0.0,
        "USB 2.0 adb reverse: 36 MB/s, RTT 2.4/3.3 ms (raw probe); no radio stalls"),
    # Hard facts: Wi-Fi 5 GHz 11.1 MB/s (88.8 Mbps), RTT 9.2/13 ms p50/p95,
    # ~110 receive-stall episodes/min, 0.2-0.5 s apart, lasting 25-40 ms typical.
    "wifi": LinkConfig(
        "wifi", 11_100_000, 9.2, 13.0, 110.0, 12.0, 40.0,
        "Wi-Fi 5 GHz: 11.1 MB/s, RTT 9.2/13 ms, 110 receive stalls/min 12-40 ms"),
    # AirDrop Everyone measured 41 fps, E2E p95 152 ms, ~170 receive stalls/min
    # (benchmarks.md line 151). Bandwidth is an estimate for the degraded radio.
    "badwifi": LinkConfig(
        "badwifi", 7_000_000, 16.0, 54.0, 170.0, 25.0, 75.0,
        "bad Wi-Fi (AirDrop Everyone-like): 7 MB/s estimate, RTT 16/54 ms, "
        "170 stalls/min 25-75 ms; from benchmarks.md line 151"),
}

# ---- Measured reference for model check (docs/benchmarks.md night-0607-final) ------------

# USB, 120 Hz panel, regions on, 2026-12-07 sanity pass (benchmarks.md lines 818-826).
# Glass is display time -> tablet scan-out fence (ms p50/p95), fps unique captures/s.
NIGHT_FINAL_USB = {
    "typing": {"glass_p50": 24.3, "glass_p95": 32.0, "fps": 8.3,
               "line": "typing 24.3/32.0 ms, 100% r, 0 skips"},
    "caret_spinner": {"glass_p50": 18.2, "glass_p95": 18.7, "fps": 59.7,
                      "line": "typing-spinner 18.2/18.7 ms @ 59.7 uFPS"},
    "page_scroll": {"glass_p50": 41.4, "glass_p95": 49.2, "fps": 58.6,
                    "line": "scroll 41.4/49.2 ms @ 58.6 uFPS"},
    "window_drag": {"glass_p50": 36.2, "glass_p95": 52.5, "fps": 48.1,
                    "line": "drag 36.2/52.5 ms @ 48.1 uFPS (E2E 25.5/38.0)"},
    "video_window": {"glass_p50": 38.9, "glass_p95": 47.1, "fps": 58.1,
                     "line": "video 38.9/47.1 ms @ 58.1 uFPS"},
    "fullvideo": {"glass_p50": 37.0, "glass_p95": 45.7, "fps": 56.2,
                  "line": "fullvideo 37.0/45.7 ms @ 56.2 uFPS"},
}
