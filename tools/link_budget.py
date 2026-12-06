"""Reference implementation of the link-aware region budget (docs/specs/05-link-budget.md §3–§5).

Pure and deterministic: all time is passed in as integers in microseconds, and nothing here
touches a socket, a clock or a file. The Swift engine (LinkBudget.swift) must reproduce every
result this module produces for docs/test-vectors/regions-v1.json.

LinkMeter semantics, exactly:
  on_send_done(bytes, start, done, waited):
      busy = done - max(start, prev_done or start)
      prev_done = done                           (every completion, waited or not)
      if waited: window_bytes += bytes; window_busy += busy
  tick(now):
      if now - window_start >= window_us:        (close the window)
          if window_busy >= min_busy_us:
              sample = window_bytes * 1e6 / window_busy
              bps = clamp(alpha * sample + (1 - alpha) * bps)
              last_sample = now
          reset window_bytes, window_busy; window_start = now
      if now - last_sample >= 2 s:               (idle growth; the link may have improved)
          bps = min(ceiling, bps * (1 + idle_growth_per_sec * dt / 1e6))
      last_tick = now
  on_rtt(ms, now):
      keep RTTs from the last 10 s; min_rtt = their minimum
      median = median of the last 1 s of RTTs (even count: the mean of the middle two)
      if median - min_rtt > bloat_rtt_ms and 500 ms passed since the last cut:
          bps = clamp(bps * bloat_factor)
  bps is clamped to [floor_bps, ceiling_bps] after every change.

RegionBucket:
  tokens start at depth; refill(now, rate) adds rate * dt / 1e6, capped at depth;
  spend(bytes) may take tokens negative; can_afford(bytes) is tokens >= bytes.
"""

DEFAULT_LINK_METER_CONFIG = {
    "initialBps": 5_000_000.0,
    "floorBps": 1_000_000.0,
    "ceilingBps": 37_500_000.0,
    "windowUs": 250_000,
    "minBusyUs": 20_000,
    "alpha": 0.3,
    "idleGrowthPerSec": 0.10,
    "bloatRttMs": 40.0,
    "bloatFactor": 0.85,
}

RTT_HISTORY_US = 10_000_000
RTT_MEDIAN_US = 1_000_000
IDLE_START_US = 2_000_000
BLOAT_INTERVAL_US = 500_000

REGION_MIN_RATE_BPS = 500_000.0
VIDEO_MIN_TARGET_BPS = 6_000_000.0
BACKLOG_MIN_BYTES = 64 * 1024
BACKLOG_SECONDS = 0.040
SETTLE_MAX_BLOCKS_WIFI = 256
SETTLE_USB_MESSAGE_BYTES = 1_048_576


def clamp(value, low, high):
    return max(low, min(value, high))


class LinkMeter:
    def __init__(self, config=None, now_us=0):
        # now_us: the clock at creation. Windows, the idle timer and the first tick's dt all
        # start there; a meter created at a large uptime must not see "idle since 0".
        self.config = dict(DEFAULT_LINK_METER_CONFIG)
        if config:
            self.config.update(config)
        self.bps = float(self.config["initialBps"])
        self.sample_bps = None
        self.window_start = now_us
        self.window_bytes = 0
        self.window_busy = 0
        self.prev_done = None
        self.last_sample_us = now_us
        self.last_tick_us = now_us
        self.last_bloat_us = None
        self.rtts = []  # (us, ms)

    def _clamp(self):
        self.bps = clamp(self.bps, self.config["floorBps"], self.config["ceilingBps"])

    def on_send_done(self, bytes, start_us, done_us, waited):
        start = start_us
        if self.prev_done is not None and self.prev_done > start:
            start = self.prev_done
        busy = done_us - start
        self.prev_done = done_us
        if waited:
            self.window_bytes += bytes
            if busy > 0:
                self.window_busy += busy

    def on_rtt(self, ms, now_us):
        self.rtts.append((now_us, float(ms)))
        self.rtts = [(t, v) for (t, v) in self.rtts if now_us - t <= RTT_HISTORY_US]
        if not self.rtts:
            return
        recent = sorted(v for (t, v) in self.rtts if now_us - t <= RTT_MEDIAN_US)
        if not recent:
            return
        count = len(recent)
        if count % 2:
            median = recent[count // 2]
        else:
            median = (recent[count // 2 - 1] + recent[count // 2]) / 2.0
        min_rtt = min(v for (_, v) in self.rtts)
        if median - min_rtt > self.config["bloatRttMs"]:
            if self.last_bloat_us is None or now_us - self.last_bloat_us >= BLOAT_INTERVAL_US:
                self.bps *= self.config["bloatFactor"]
                self.last_bloat_us = now_us
                self._clamp()

    def tick(self, now_us):
        if now_us - self.window_start >= self.config["windowUs"]:
            if self.window_busy >= self.config["minBusyUs"]:
                sample = self.window_bytes * 1_000_000.0 / self.window_busy
                self.bps = self.config["alpha"] * sample + (1.0 - self.config["alpha"]) * self.bps
                self.sample_bps = sample
                self.last_sample_us = now_us
                self._clamp()
            self.window_bytes = 0
            self.window_busy = 0
            self.window_start = now_us
        if now_us - self.last_sample_us >= IDLE_START_US:
            dt = now_us - self.last_tick_us
            if dt > 0:
                self.bps *= 1.0 + self.config["idleGrowthPerSec"] * dt / 1_000_000.0
                self._clamp()
        self.last_tick_us = now_us

    @property
    def min_rtt_ms(self):
        if not self.rtts:
            return None
        return min(v for (_, v) in self.rtts)


class RegionBucket:
    def __init__(self, depth, now_us=0):
        self.depth = int(depth)
        self.tokens = float(depth)
        self.last_refill_us = now_us

    def refill(self, now_us, rate_bps):
        dt = now_us - self.last_refill_us
        if dt > 0:
            self.tokens = min(float(self.depth), self.tokens + rate_bps * dt / 1_000_000.0)
            self.last_refill_us = now_us

    def can_afford(self, bytes):
        return self.tokens >= bytes

    def spend(self, bytes):
        self.tokens -= bytes


def region_rate(link_bps, video_1s_bps, rmin=REGION_MIN_RATE_BPS):
    return max(rmin, 0.85 * link_bps - video_1s_bps)


def video_target_bps(link_bps, settings_bps, minimum=VIDEO_MIN_TARGET_BPS):
    # The user's setting always caps the target, even below the 6 Mb/s floor.
    return min(float(settings_bps), max(minimum, 0.5 * link_bps * 8.0))


def backlog_limit(link_bps):
    return int(max(float(BACKLOG_MIN_BYTES), link_bps * BACKLOG_SECONDS))


def settle_count(tokens, reserve, est_bytes_per_block, transport, max_settle_blocks=SETTLE_MAX_BLOCKS_WIFI):
    est = max(1.0, float(est_bytes_per_block))
    if transport == "usb":
        return max(1, int(SETTLE_USB_MESSAGE_BYTES // est))
    n = int((tokens - reserve) // est)
    return max(1, min(max_settle_blocks, n))


def settle_pick(due, n):
    picked = sorted(set(int(i) for i in due))
    if n <= 0:
        return []
    return picked[:n]
