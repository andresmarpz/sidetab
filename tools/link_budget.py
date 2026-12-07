"""Reference implementation of the link-aware region budget (docs/specs/05-link-budget.md §3–§5).

Pure and deterministic: all time is passed in as integers in microseconds, and nothing here
touches a socket, a clock or a file. The Swift engine (LinkBudget.swift) must reproduce every
result this module produces for docs/test-vectors/regions-v1.json.

LinkMeter semantics, exactly:
  on_send_done(bytes, start, done, waited):
      busy = done - max(start, prev_done or start)
      prev_done = done                           (every completion, waited or not)
      window_all_bytes += bytes                  (every completion, waited or not)
      if waited: window_bytes += bytes; window_busy += busy
  tick(now):
      if now - window_start >= window_us:        (close the window)
          gave_sample = window_busy >= min_busy_us
          if gave_sample:
              sample = window_bytes * 1e6 / window_busy
              bps = clamp(alpha * sample + (1 - alpha) * bps)
              last_sample = now
          push window_all_bytes into the last goodput_windows windows; reset it
          if not gave_sample:                    (app-limited: demand never tested the link)
              if bps > cap: bps = cap
              elif now - last_sample >= 2 s:
                  bps = min(cap, bps * (1 + idle_growth_per_sec * dt / 1e6))
          reset window_bytes, window_busy; window_start = now
      last_tick = now
  goodput1s(k) = sum of windows k-3..k * 1e6 / (4 * window_us), or of the ones present over
  their span; peak_goodput = the max of goodput1s over the ring. cap = max(initial,
  goodput_gain * peak_goodput). A window that gave a waited sample is real evidence of the
  link and is never capped; growth is bounded by what the stream has actually delivered, so an
  app-limited stream (the tablet paces us) no longer inflates the estimate (spec 06 R4b).
  on_rtt(ms, now):
      keep RTTs from the last 10 s; min_rtt = their minimum
      median = median of the last 1 s of RTTs (even count: the mean of the middle two)
      if median - min_rtt > bloat_rtt_ms and 500 ms passed since the last cut:
          bps = clamp(bps * bloat_factor)
  bps is clamped to [floor_bps, ceiling_bps] after every change.

RegionBucket:
  tokens start at depth; refill(now, rate) adds rate * dt / 1e6, capped at depth;
  spend(bytes) may take tokens negative; can_afford(bytes) is tokens >= bytes.

RungGovernor (spec 05 §5.5, Wi-Fi video rung):
  Starts at rung 0 (the largest). tick(now, target_bps, bl_bytes, backlog_limit):
      prune skips older than 500 ms; the link target gives a target rung (0 at >= 20 Mb/s,
      1 at >= 12 Mb/s, else the last rung);
      target rung worse than the current one: go to it at once, why "link";
      more than 10 skips in the window: down one rung, why "skips";
      bl_bytes above the limit for 500 ms: down one rung, why "backlog";
      target rung better than the current one with no skips and no backlog: up one rung
      after a 3 s dwell, why "up".
  Every rung change clears the skip and backlog state and restarts the dwell.
  Rung 0 is the largest picture; up means a lower index.
"""

DEFAULT_LINK_METER_CONFIG = {
    "initialBps": 5_000_000.0,
    "floorBps": 1_000_000.0,
    "ceilingBps": 18_750_000.0,
    "windowUs": 250_000,
    "minBusyUs": 20_000,
    "alpha": 0.3,
    "idleGrowthPerSec": 0.10,
    "goodputGain": 1.5,
    "goodputWindows": 40,
    "bloatRttMs": 40.0,
    "bloatFactor": 0.85,
}

RTT_HISTORY_US = 10_000_000
RTT_MEDIAN_US = 1_000_000
IDLE_START_US = 2_000_000
BLOAT_INTERVAL_US = 500_000
GOODPUT_SPAN_WINDOWS = 4

REGION_MIN_RATE_BPS = 500_000.0
VIDEO_MIN_TARGET_BPS = 6_000_000.0
BACKLOG_MIN_BYTES = 64 * 1024
BACKLOG_SECONDS = 0.040
SETTLE_MAX_BLOCKS_WIFI = 256
SETTLE_USB_MESSAGE_BYTES = 1_048_576

RUNG0_BPS = 20_000_000.0
RUNG1_BPS = 12_000_000.0
SKIP_WINDOW_US = 500_000
SKIP_MAX = 10
BACKLOG_WINDOW_US = 500_000
UP_DWELL_US = 3_000_000

DEFAULT_RUNG_GOVERNOR_CONFIG = {
    "rung0Bps": RUNG0_BPS,
    "rung1Bps": RUNG1_BPS,
    "skipMax": SKIP_MAX,
    "skipWindowUs": SKIP_WINDOW_US,
    "backlogWindowUs": BACKLOG_WINDOW_US,
    "upDwellUs": UP_DWELL_US,
}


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
        self.cap_bps = float(self.config["initialBps"])
        self.goodput_bps = 0.0
        self.window_start = now_us
        self.window_bytes = 0
        self.window_busy = 0
        self.window_all_bytes = 0
        self.goodput_ring = []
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
        self.window_all_bytes += bytes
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
            gave_sample = self.window_busy >= self.config["minBusyUs"]
            if gave_sample:
                sample = self.window_bytes * 1_000_000.0 / self.window_busy
                self.bps = self.config["alpha"] * sample + (1.0 - self.config["alpha"]) * self.bps
                self.sample_bps = sample
                self.last_sample_us = now_us
                self._clamp()
            self._push_goodput(self.window_all_bytes)
            self.window_all_bytes = 0
            if not gave_sample:
                if self.bps > self.cap_bps:
                    self.bps = self.cap_bps
                elif now_us - self.last_sample_us >= IDLE_START_US:
                    dt = now_us - self.last_tick_us
                    if dt > 0:
                        grown = self.bps * (1.0 + self.config["idleGrowthPerSec"] * dt / 1_000_000.0)
                        self.bps = min(self.cap_bps, grown)
                self._clamp()
            self.window_bytes = 0
            self.window_busy = 0
            self.window_start = now_us
        self.last_tick_us = now_us

    def _push_goodput(self, bytes):
        self.goodput_ring.append(int(bytes))
        keep = int(self.config["goodputWindows"])
        if len(self.goodput_ring) > keep:
            self.goodput_ring = self.goodput_ring[-keep:]
        self.goodput_bps = self._goodput1s(self.goodput_ring)
        self.cap_bps = max(float(self.config["initialBps"]),
                           self.config["goodputGain"] * self._peak_goodput(self.goodput_ring))

    def _goodput1s(self, ring):
        if not ring:
            return 0.0
        n = min(GOODPUT_SPAN_WINDOWS, len(ring))
        total = sum(ring[-n:])
        return total * 1_000_000.0 / (n * self.config["windowUs"])

    def _peak_goodput(self, ring):
        peak = 0.0
        for i in range(len(ring)):
            lo = max(0, i - GOODPUT_SPAN_WINDOWS + 1)
            n = i - lo + 1
            span = sum(ring[lo:i + 1]) * 1_000_000.0 / (n * self.config["windowUs"])
            if span > peak:
                peak = span
        return peak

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


class RungGovernor:
    def __init__(self, rung_count, now_us=0, config=None):
        self.config = dict(DEFAULT_RUNG_GOVERNOR_CONFIG)
        if config:
            self.config.update(config)
        self.rung_count = max(1, int(rung_count))
        self.rung = 0
        self.skip_us = []
        self.above_since_us = None
        self.up_since_us = None

    def set_rung_count(self, rung_count):
        self.rung_count = max(1, int(rung_count))
        if self.rung >= self.rung_count:
            self.rung = self.rung_count - 1

    def target_rung(self, target_bps):
        if target_bps >= self.config["rung0Bps"]:
            return 0
        if target_bps >= self.config["rung1Bps"]:
            return min(1, self.rung_count - 1)
        return self.rung_count - 1

    def on_skip(self, now_us):
        window = self.config["skipWindowUs"]
        self.skip_us = [t for t in self.skip_us if now_us - t <= window]
        self.skip_us.append(now_us)

    def _reset(self):
        self.skip_us = []
        self.above_since_us = None
        self.up_since_us = None

    def tick(self, now_us, target_bps, bl_bytes, backlog_limit):
        """Returns (rung, why); why is None when the rung did not change."""
        window = self.config["skipWindowUs"]
        self.skip_us = [t for t in self.skip_us if now_us - t <= window]
        if bl_bytes > backlog_limit:
            if self.above_since_us is None:
                self.above_since_us = now_us
        else:
            self.above_since_us = None
        backlog_down = (self.above_since_us is not None
                        and now_us - self.above_since_us >= self.config["backlogWindowUs"])
        target = self.target_rung(target_bps)
        if target > self.rung:
            self.rung = target
            self._reset()
            return self.rung, "link"
        if len(self.skip_us) > self.config["skipMax"]:
            if self.rung < self.rung_count - 1:
                self.rung += 1
                self._reset()
                return self.rung, "skips"
            self._reset()
            return self.rung, None
        if backlog_down:
            if self.rung < self.rung_count - 1:
                self.rung += 1
                self._reset()
                return self.rung, "backlog"
            self._reset()
            return self.rung, None
        if target < self.rung and not self.skip_us and self.above_since_us is None:
            if self.up_since_us is None:
                self.up_since_us = now_us
            if now_us - self.up_since_us >= self.config["upDwellUs"]:
                self.rung = max(0, self.rung - 1)
                self.up_since_us = None
                return self.rung, "up"
        else:
            self.up_since_us = None
        return self.rung, None
