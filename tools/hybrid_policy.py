#!/usr/bin/env python3
"""Reference implementation of the Sidetab dynamic hybrid policy (spec section 5).

This is the normative reference for the Swift and Rust ports: plain state fields, one
constant table, no I/O and no side effects. Times are integer microseconds on the host
monotonic clock. Predictions use float math; every comparison rounds to integer
microseconds first with `rnd` (`floor(x + 0.5)`).

    policy = MotionPolicy(60, "usb", True, 4, 0.96, 0.0, [1.775616, 1.3824, 0.96])
    rep, rung, reason = policy.decide(now_us, popcount, dirty_fraction, unknown)
    policy.on_encoded(rep, unit, encode_us, nbytes)
    policy.on_ack(now_us, rep, unit, cls, tablet_us, turnaround_us, nbytes, clean, decode_us)

`clean` is False for an ack whose frame says nothing about steady motion cost: a keyframe,
or a frame sent after a pause of at least REST_GAP (the tablet's radio, decoder and
compositor wake up for it). Such acks don't feed the cost tables or the wire estimate.

`decode_us` (optional) is the ack's decode time. The tablet pipelines decode and composite, so
its throughput limit is its slowest single stage, max(decode, tablet - decode): that "stage"
cost gates the frame budget (TAB_MAX, TAB_UP). Latency is gated only by LAT_MAX on the full
predicted path, which uses the whole tablet time. Without `decode_us` the stage is the whole
tablet time, the pre-pipelined behaviour.
"""
import math


def rnd(x):
    """Round to integer microseconds (the mid-point goes up)."""
    return math.floor(x + 0.5)


def area_class(a):
    if a < 0.10:
        return 0
    if a < 0.25:
        return 1
    if a < 0.50:
        return 2
    return 3


class C:
    """Every constant from spec section 5.3, keyed by its spec name.

    The frame-derived and transport-dependent values are filled in per instance.
    """

    ALPHA = 0.2
    REST_GAP = 250_000
    HOLD_UP_NATIVE = 300_000
    MIN_DWELL_RUNG = 3_000_000
    HOLD_UP_RUNG = 2_000_000
    DOWN_GAP = 250_000
    PROBE_FRAMES = 30
    PROBE_SKIP = 5
    PROBE_MAX_AREA = 0.5
    SKIP_WINDOW = 1_000_000
    SKIP_MAX = 3
    BACKLOG_BAD = 262_144
    BACKLOG_BAD_US = 200_000
    AREA_F = (0.45, 0.65, 0.85, 1.0)
    # When no rung fits the budget either, native stays (or comes back) if it is predicted to
    # cost at most this much more than the rung the policy would use: the smaller picture
    # would buy no latency, only softness.
    NATIVE_NEAR = 3_000

    def __init__(self, fps, transport):
        if transport not in ("usb", "wifi"):
            raise ValueError("transport must be 'usb' or 'wifi'")
        frame = 1_000_000 / fps
        self.FPS = fps
        self.TRANSPORT = transport
        self.FRAME = rnd(frame)
        self.TAB_MAX = rnd(0.80 * frame)
        self.TAB_UP = rnd(0.65 * frame)
        self.ENC_MAX = rnd(0.80 * frame)
        self.LAT_MAX = 30_000 if transport == "usb" else 42_000
        self.PROBE_INTERVAL = 10_000_000 if transport == "usb" else 30_000_000
        self.WIRE_PRIOR = 1_500 if transport == "usb" else 5_000
        self.US_PER_BYTE = 0.028 if transport == "usb" else 0.091


class MotionPolicy:
    def __init__(self, fps, transport, has_native, native_tiles, native_tile_mp,
                 native_untiled_mp, rung_mps):
        self.C = C(fps, transport)
        self.has_native = has_native
        self.native_tiles = native_tiles
        self.native_tile_mp = native_tile_mp
        self.native_untiled_mp = native_untiled_mp
        self.rung_mps = list(rung_mps)
        self.n = len(self.rung_mps)
        self.tiled = has_native and native_tiles > 1

        self.rep = "n" if has_native else "s"
        self.k = 0
        self.started = False
        self.last_frame_at = None
        self.up_native_since = None
        self.up_rung_since = None
        self.rung_changed_at = None
        self.last_probe_at = None
        self.probe_left = 0
        self.probe_acks = 0
        self.probe_samples_bad = False

        self.skips = []
        self.backlog_bad_since = None
        self.wire_base = float(self.C.WIRE_PRIOR)

        self.tab_n = {}      # (p, cls) -> cell
        self.tab_s = {}      # (k, cls) -> cell
        self.stg_n = {}      # (p, cls) -> cell: slowest tablet stage
        self.stg_s = {}      # (k, cls) -> cell
        self.enc_n = {}      # (p,) -> cell
        self.enc_s = {}      # (k,) -> cell
        self.bytes_n = {}    # (p, cls) -> cell
        self.bytes_s = {}    # (k, cls) -> cell

    # --- EWMA tables ---

    def _record(self, table, key, x):
        cell = table.get(key)
        if cell is None:
            table[key] = {"value": float(x), "samples": 1}
        else:
            cell["value"] = cell["value"] + self.C.ALPHA * (x - cell["value"])
            cell["samples"] += 1

    def _tab_prior(self, rep, unit, c):
        f = self.C.AREA_F[c]
        if rep == "n":
            if self.tiled:
                return 10_000.0 * unit * f
            return 6_500.0 * self.native_untiled_mp * f
        return 6_500.0 * self.rung_mps[unit] * f

    def _enc_prior(self, rep, unit):
        if rep == "n":
            if self.tiled:
                return 4_000.0 * unit
            return 7_300.0 * self.native_untiled_mp
        return 7_300.0 * self.rung_mps[unit] + 1_500.0

    def _bytes_prior(self, rep, unit, c):
        f = self.C.AREA_F[c]
        if rep == "n":
            if self.tiled:
                return 10_000.0 * unit * f
            return 25_000.0 * self.native_untiled_mp * f
        return 25_000.0 * self.rung_mps[unit] * f

    def _scaled(self, table, unit, cls, prior):
        """A scaled cell: its own value, else the nearest measured rung, else the prior."""
        key = (unit, cls) if cls is not None else (unit,)
        cell = table.get(key)
        if cell is not None and cell["samples"] >= 3:
            return cell["value"]
        donor = None
        donor_dist = None
        for j in range(self.n):
            if j == unit:
                continue
            jkey = (j, cls) if cls is not None else (j,)
            jcell = table.get(jkey)
            if jcell is None or jcell["samples"] < 3:
                continue
            dist = abs(self.rung_mps[j] - self.rung_mps[unit])
            if donor is None or dist < donor_dist:
                donor = j
                donor_dist = dist
        if donor is None:
            return prior
        jkey = (donor, cls) if cls is not None else (donor,)
        return table[jkey]["value"] * self.rung_mps[unit] / self.rung_mps[donor]

    def _pred_tab(self, rep, unit, c):
        if rep == "n":
            cell = self.tab_n.get((unit, c))
            if cell is not None and cell["samples"] >= 3:
                return cell["value"]
            return self._tab_prior("n", unit, c)
        return self._scaled(self.tab_s, unit, c, self._tab_prior("s", unit, c))

    def _pred_stg(self, rep, unit, c):
        """The tablet's slowest single stage; the whole tablet time is its prior."""
        if rep == "n":
            cell = self.stg_n.get((unit, c))
            if cell is not None and cell["samples"] >= 3:
                return cell["value"]
            return self._tab_prior("n", unit, c)
        return self._scaled(self.stg_s, unit, c, self._tab_prior("s", unit, c))

    def _pred_enc(self, rep, unit):
        if rep == "n":
            cell = self.enc_n.get((unit,))
            if cell is not None and cell["samples"] >= 3:
                return cell["value"]
            return self._enc_prior("n", unit)
        return self._scaled(self.enc_s, unit, None, self._enc_prior("s", unit))

    def _pred_bytes(self, rep, unit, c):
        if rep == "n":
            cell = self.bytes_n.get((unit, c))
            if cell is not None and cell["samples"] >= 3:
                return cell["value"]
            return self._bytes_prior("n", unit, c)
        return self._scaled(self.bytes_s, unit, c, self._bytes_prior("s", unit, c))

    def _pred_lat(self, rep, unit, c):
        return (self._pred_enc(rep, unit) + self.wire_base
                + self._pred_bytes(rep, unit, c) * self.C.US_PER_BYTE
                + self._pred_tab(rep, unit, c))

    def _allowed(self, rep, unit, c):
        return (rnd(self._pred_stg(rep, unit, c)) <= self.C.TAB_MAX
                and rnd(self._pred_enc(rep, unit)) <= self.C.ENC_MAX
                and rnd(self._pred_lat(rep, unit, c)) <= self.C.LAT_MAX)

    def _allowed_up(self, rep, unit, c):
        return (rnd(self._pred_stg(rep, unit, c)) <= self.C.TAB_UP
                and rnd(self._pred_enc(rep, unit)) <= self.C.ENC_MAX
                and rnd(self._pred_lat(rep, unit, c)) <= self.C.LAT_MAX - 3_000)

    def _native_near(self, p, c, k):
        """Native costs about what rung k costs, and rung k doesn't fit the budget either."""
        return (not self._allowed("s", k, c)
                and rnd(self._pred_enc("n", p)) <= self.C.ENC_MAX
                and rnd(self._pred_stg("n", p, c))
                <= rnd(self._pred_stg("s", k, c)) + self.C.NATIVE_NEAR
                and rnd(self._pred_lat("n", p, c))
                <= rnd(self._pred_lat("s", k, c)) + self.C.NATIVE_NEAR)

    # --- pressure ---

    def _pressure(self, now):
        self.skips = [t for t in self.skips if now - t < self.C.SKIP_WINDOW]
        if len(self.skips) >= self.C.SKIP_MAX:
            return True
        return (self.backlog_bad_since is not None
                and now - self.backlog_bad_since >= self.C.BACKLOG_BAD_US)

    def _clear_pressure(self):
        self.skips = []
        self.backlog_bad_since = None

    # --- events ---

    def decide(self, now, p, a, unknown=False):
        c = 3 if unknown else area_class(a)
        if unknown:
            p = self.native_tiles
        if self.last_probe_at is None:
            self.last_probe_at = now

        if (self.has_native and self.last_frame_at is not None
                and now - self.last_frame_at >= self.C.REST_GAP):
            if self.rep != "n":
                self.rep = "n"
                self._clear_pressure()
            self.up_native_since = None
            self.probe_left = 0
        self.last_frame_at = now

        if not self.has_native and not self.started:
            self.started = True
            self.rep = "s"
            self.k = 0
            self.rung_changed_at = now
            return ("s", 0, "onset")

        if self.probe_left > 0:
            self.probe_left -= 1
            if self.probe_samples_bad:
                self.probe_left = 0
                self.rep = "s"
                return ("s", self.k, "probeFailed")
            if self.probe_left == 0:
                if self._allowed("n", p, c):
                    self.rep = "n"
                    self._clear_pressure()
                    return ("n", None, "probeOk")
                self.rep = "s"
                return ("s", self.k, "probeEnd")
            return ("n", None, "probe")

        if self.rep == "n":
            pressure = self._pressure(now)
            if self._allowed("n", p, c) and not pressure:
                return ("n", None, "fits")
            k = self.n - 1
            for r in range(self.n):
                if self._allowed("s", r, c):
                    k = r
                    break
            if not pressure and self._native_near(p, c, k):
                return ("n", None, "near")
            self.rep = "s"
            self.k = k
            self.rung_changed_at = now
            self.up_native_since = None
            self.up_rung_since = None
            self._clear_pressure()
            return ("s", k, "onset")

        pressure = self._pressure(now)
        cell = self.stg_s.get((self.k, c))
        measured = cell["value"] if cell is not None and cell["samples"] >= 3 \
            else self._pred_stg("s", self.k, c)
        if ((pressure or rnd(measured) > self.C.TAB_MAX
             or rnd(self._pred_enc("s", self.k)) > self.C.ENC_MAX)
                and self.k < self.n - 1
                and now - self.rung_changed_at >= self.C.DOWN_GAP):
            self.k += 1
            self.rung_changed_at = now
            self.up_native_since = None
            self.up_rung_since = None
            self._clear_pressure()
            return ("s", self.k, "down")

        if self.has_native and (self._allowed_up("n", p, c)
                                or self._native_near(p, c, self.k)):
            if self.up_native_since is None:
                self.up_native_since = now
            if now - self.up_native_since >= self.C.HOLD_UP_NATIVE:
                self.rep = "n"
                self._clear_pressure()
                return ("n", None, "motionEnded")
        else:
            self.up_native_since = None

        if (self.k > 0 and self._allowed_up("s", self.k - 1, c)
                and now - self.rung_changed_at >= self.C.MIN_DWELL_RUNG):
            if self.up_rung_since is None:
                self.up_rung_since = now
            if now - self.up_rung_since >= self.C.HOLD_UP_RUNG:
                self.k -= 1
                self.rung_changed_at = now
                self.up_rung_since = None
                self._clear_pressure()
                return ("s", self.k, "up")
        else:
            self.up_rung_since = None

        if (self.has_native and a < self.C.PROBE_MAX_AREA
                and now - self.last_probe_at >= self.C.PROBE_INTERVAL
                and rnd(self._pred_stg("n", p, c)) <= 1.3 * self.C.TAB_MAX):
            self.last_probe_at = now
            self.probe_left = self.C.PROBE_FRAMES
            self.probe_acks = 0
            self.probe_samples_bad = False
            return ("n", None, "probe")
        return ("s", self.k, "hold")

    def on_encoded(self, rep, unit, encodeUs, bytes):
        self._record(self.enc_n if rep == "n" else self.enc_s, (unit,), encodeUs)

    def on_ack(self, now, rep, unit, cls, tabletUs, turnaroundUs, bytes, clean=True,
               decodeUs=None):
        stage = tabletUs if decodeUs is None else max(decodeUs, tabletUs - decodeUs)
        if clean:
            self._record(self.tab_n if rep == "n" else self.tab_s, (unit, cls), tabletUs)
            self._record(self.stg_n if rep == "n" else self.stg_s, (unit, cls), stage)
            self._record(self.bytes_n if rep == "n" else self.bytes_s, (unit, cls), bytes)
            wire_us = max(0, turnaroundUs - tabletUs)
            target = wire_us - bytes * self.C.US_PER_BYTE
            self.wire_base = max(0.0, self.wire_base + self.C.ALPHA * (target - self.wire_base))
        if self.probe_left > 0 and rep == "n":
            self.probe_acks += 1
            if (self.probe_acks > self.C.PROBE_SKIP
                    and (stage > self.C.TAB_MAX or turnaroundUs > self.C.LAT_MAX)):
                self.probe_samples_bad = True

    def on_skip(self, now):
        self.skips.append(now)

    def on_backlog(self, now, bytes):
        if bytes > self.C.BACKLOG_BAD:
            if self.backlog_bad_since is None:
                self.backlog_bad_since = now
        else:
            self.backlog_bad_since = None
