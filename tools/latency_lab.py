#!/usr/bin/env python3
"""Closed-loop Sidetab latency lab: real engine (--fake-source), simulated tablet and links.

The engine runs the scripted scenes from engine/lab_scene.blood. This tool is a real
protocol v3 tablet: it pairs, receives encrypted frames, decodes REGION (zstd/lz4/raw),
STILL (PNG) and H.264 frames, checks pixels and timestamps against the scene mirror, and
models the measured tablet and link from lab_model.py in closed loop (ACKs, pacing).

Usage:
    python tools/latency_lab.py --engine build/sidetab-engine
    python tools/latency_lab.py --engine build/sidetab-engine --scenario typing --links usb
    python tools/latency_lab.py --engine A --compare B --links usb --seeds 1,2
    python tools/latency_lab.py --engine build/sidetab-engine --validate
"""
import argparse
import bisect
import collections
import contextlib
import heapq
import io
import itertools
import json
import os
import queue
import random
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import drag_picture
import lab_model
import lab_scene
import probe
import stream_check

try:
    import zstandard
except ImportError:
    zstandard = None
try:
    import lz4.block
except ImportError:
    lz4 = None
try:
    import av
except ImportError:
    av = None
from PIL import Image, ImageChops, ImageStat

# Wire kinds (core/wire.blood / tools/probe.py).
HELLO = 0x01
KEYFRAME_REQUEST = 0x05
PING = 0x06
PONG = 0x07
PRESENTED = 0x09
PRESENTED_ACK = 0x0A
CONFIG = 0x81
FRAME = 0x82
TILE = 0x83
STILL = 0x84
DIRTY = 0x85
HOST_PONG = 0x86
BYE = 0x87
HOST_PING = 0x88
DEACTIVATED = 0x89
TELEMETRY = 0x8A
CURSOR_SHAPE = 0x8B
CURSOR_POS = 0x8C
SCALED_FRAME = 0x8D
REGION = 0x8E

SCENARIOS = ["typing", "caret_spinner", "code_scroll", "page_scroll", "window_drag",
             "video_window", "fullvideo", "app_switch", "long_still", "mix", "video_pause"]
FULL_W, FULL_H = 2400, 1600
HYBRID_SCALED = [
    {"widthPx": 1632, "heightPx": 1088, "maxFps": 60},
    {"widthPx": 1440, "heightPx": 960, "maxFps": 60},
    {"widthPx": 1200, "heightPx": 800, "maxFps": 60},
]

# Same clock as Blood Os.now_us: CLOCK_UPTIME_RAW on macOS, QPC on Windows, monotonic elsewhere.
if hasattr(time, "CLOCK_UPTIME_RAW"):
    def local_us():
        return time.clock_gettime_ns(time.CLOCK_UPTIME_RAW) // 1000
elif os.name == "nt":
    def local_us():
        return time.perf_counter_ns() // 1000
else:
    def local_us():
        return time.monotonic_ns() // 1000


def offset_units():
    return 0


def make_hello(width=FULL_W, height=FULL_H, fps=60):
    hello = {
        "protocol": 3,
        "device": "latency-lab",
        "widthPx": width,
        "heightPx": height,
        "densityDpi": 240,
        "maxFps": fps,
        "active": True,
        "stills": ["png"],
        "hybrid": {"scaled": HYBRID_SCALED, "adaptive": True},
        "regions": {"codecs": ["zstd", "lz4", "raw"], "maxRawBytes": width * height * 3,
                    **({"copy": 1} if os.environ.get("SIDETAB_REGION_COPY") == "1" else {})},
        "cursor": ["png"],
    }
    return json.dumps(hello, separators=(",", ":")).encode("utf-8")


# ---- Link model -----------------------------------------------------------------------------

class LinkModel:
    def __init__(self, cfg, seed, anchor_us, horizon_s=12.0):
        self.cfg = cfg
        name_mix = sum((i + 1) * ord(c) for i, c in enumerate(cfg.name))
        self.rng = random.Random((seed * 1000003) ^ name_mix)
        self.tx_free = 0
        self.rx_free = 0
        self.last_forward = 0
        self.stalls = []
        if cfg.stalls_per_min > 0:
            t = anchor_us + int(self.rng.uniform(0.25, 0.8) * 1e6)
            end = anchor_us + int((horizon_s + 4.0) * 1e6)
            rate = cfg.stalls_per_min / 60.0
            while t < end:
                dur = int(self.rng.uniform(cfg.stall_min_ms, cfg.stall_max_ms) * 1000)
                self.stalls.append((int(t), int(t) + dur))
                # 0.2-0.5 s apart in busy radio, exponential tail for the minute rate.
                gap = max(200_000, int(self.rng.expovariate(rate) * 1e6))
                t += gap
            self.stalls.sort()
            self.stall_starts = [s for s, _ in self.stalls]
        else:
            self.stall_starts = []

    def one_way(self):
        cfg = self.cfg
        base = cfg.p50_us / 2.0
        # Some packets carry the measured p95 tail spread; deterministic seed.
        if cfg.rtt_p95_ms > cfg.rtt_p50_ms and self.rng.random() < 0.10:
            return cfg.p95_us / 2.0
        return base

    def stall_end(self, t):
        if not self.stalls:
            return t
        i = bisect.bisect_right(self.stall_starts, t) - 1
        if i >= 0 and i < len(self.stalls):
            s, e = self.stalls[i]
            if s <= t < e:
                return e
        return t

    def forward(self, t_send_us, nbytes):
        start = max(t_send_us, self.tx_free)
        dur = nbytes / self.cfg.bytes_per_s * 1e6
        end = start + dur
        self.tx_free = end
        t = end + self.one_way()
        t = self.stall_end(t)
        # The link is FIFO: a burst after a stall keeps its order.
        if t < self.last_forward:
            t = self.last_forward
        self.last_forward = int(t)
        return int(t)

    def reverse_delay(self, nbytes):
        dur = nbytes / self.cfg.bytes_per_s * 1e6
        return int(dur + self.one_way())


# ---- Region / still parsing and pixel helpers ----------------------------------------------

def region_parse(payload, width, height, copy_negotiated=False):
    info = probe.parse_region_payload(payload, width, height, width * height * 3,
                                      copy_enabled=copy_negotiated)
    chunk_total = sum(c for _, c in info["chunks"])
    data_off = len(payload) - chunk_total
    chunks = []
    off = data_off
    raw = bytearray()
    for raw_len, comp_len in info["chunks"]:
        chunk = payload[off:off + comp_len]
        off += comp_len
        if info["codec"] == 0:
            out = bytes(chunk)
        elif info["codec"] == 1:
            if zstandard is None:
                raise ValueError("zstandard missing")
            out = zstandard.ZstdDecompressor().decompress(chunk, max_output_size=raw_len)
        elif info["codec"] == 2:
            if lz4 is None:
                raise ValueError("lz4 missing")
            out = lz4.block.decompress(chunk, uncompressed_size=raw_len)
        else:
            raise ValueError("bad codec")
        if len(out) != raw_len:
            raise ValueError("chunk length %d != %d" % (len(out), raw_len))
        raw.extend(out)
    expected = sum(w * h * 3 for _, _, w, h in info["rects"])
    if len(raw) != expected:
        raise ValueError("raw %d != %d" % (len(raw), expected))
    info["pixels"] = bytes(raw)
    info["rawBytes"] = len(raw)
    info["compBytes"] = len(payload)
    return info


def pixel_at_rects(rects, pixels, x, y):
    off = 0
    for rx, ry, rw, rh in rects:
        if rx <= x < rx + rw and ry <= y < ry + rh:
            idx = off + ((y - ry) * rw + (x - rx)) * 3
            return pixels[idx], pixels[idx + 1], pixels[idx + 2]
        off += rw * rh * 3
    return None


def read_barcode_rects(rects, pixels):
    """Reads tick (16 bits) and creation low 32 bits from the 48 data cells."""
    tick = 0
    created = 0
    pts = [(i * lab_scene.BAR_CELL + lab_scene.BAR_CELL // 2, lab_scene.BAR_H // 2)
           for i in range(lab_scene.BAR_DATA_CELLS)]
    for i, (x, y) in enumerate(pts):
        # Average a small 3x3 around the cell centre.
        total = 0
        n = 0
        for dy in (-6, 0, 6):
            for dx in (-6, 0, 6):
                rgb = pixel_at_rects(rects, pixels, x + dx, y + dy)
                if rgb is None:
                    return None
                total += rgb[0] + rgb[1] + rgb[2]
                n += 3
        bit = 1 if total > n * 128 else 0
        if i < 16:
            tick |= bit << i
        else:
            created |= bit << (i - 16)
    return tick, created


def read_barcode_image(img):
    """Reads the barcode from a decoded picture (full canvas or scaled rung)."""
    w, h = img.size
    sx = w / float(FULL_W)
    sy = h / float(FULL_H)
    px = img.load()
    tick = 0
    created = 0
    for i in range(lab_scene.BAR_DATA_CELLS):
        cx = int(round((i * lab_scene.BAR_CELL + lab_scene.BAR_CELL / 2.0) * sx))
        cy = int(round((lab_scene.BAR_H / 2.0) * sy))
        cx = max(1, min(w - 2, cx))
        cy = max(1, min(h - 2, cy))
        total = 0
        n = 0
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                p = px[max(0, min(w - 1, cx + dx)), max(0, min(h - 1, cy + dy))]
                total += p[0] + p[1] + p[2]
                n += 3
        bit = 1 if total > n * 128 else 0
        if i < 16:
            tick |= bit << i
        else:
            created |= bit << (i - 16)
    return tick, created


def unwrap32(low, ref):
    ref_low = ref & 0xffffffff
    diff = (low - ref_low) & 0xffffffff
    if diff >= 0x80000000:
        diff -= 0x100000000
    return ref + diff


def rect_matches_image(rects, pixels, img, width, height):
    """True when all rect pixels below the timestamp bar equal img."""
    ref = img.tobytes()
    stride = width * 3
    off = 0
    for rx, ry, rw, rh in rects:
        rbytes = rw * 3
        for yy in range(rh):
            y = ry + yy
            if y < lab_scene.BAR_H:
                continue
            a = off + yy * rbytes
            b = y * stride + rx * 3
            if pixels[a:a + rbytes] != ref[b:b + rbytes]:
                return False
        off += rw * rh * 3
    return True


def block_matches_final(rects, pixels, rect_index, bx, by, final_bytes, width):
    """Checks the 64px block at (bx, by) below the bar against final_bytes."""
    rx, ry, rw, rh = rects[rect_index]
    off_base = 0
    for i in range(rect_index):
        off_base += rects[i][2] * rects[i][3] * 3
    rbytes = rw * 3
    stride = width * 3
    x0 = max(bx, rx)
    x1 = min(bx + 64, rx + rw)
    y0 = max(by, ry)
    y1 = min(by + 64, ry + rh)
    if x1 <= x0 or y1 <= y0:
        return True
    row_bytes = (x1 - x0) * 3
    for y in range(max(y0, lab_scene.BAR_H), y1):
        a = off_base + ((y - ry) * rw + (x0 - rx)) * 3
        b = y * stride + x0 * 3
        if pixels[a:a + row_bytes] != final_bytes[b:b + row_bytes]:
            return False
    return True


def decode_still_payload(payload):
    if len(payload) < 17:
        raise ValueError("short STILL")
    s_pts, sx, sy, sw, sh, fmt = struct.unpack(">QHHHHB", payload[:17])
    if fmt != 1:
        raise ValueError("still fmt %d" % fmt)
    png = payload[17:]
    img = Image.open(io.BytesIO(png))
    img.load()
    if img.mode != "RGB":
        img = img.convert("RGB")
    if img.size != (sw, sh):
        raise ValueError("still PNG size %s != %dx%d" % (img.size, sw, sh))
    return {"pts": s_pts, "x": sx, "y": sy, "w": sw, "h": sh, "img": img}


# ---- Live simulator -------------------------------------------------------------------------

class TelemetryReader:
    def __init__(self, sock_path, ready_timeout=3.0):
        self.lines = []
        self.lock = threading.Lock()
        self.first_ts = None
        self.path = sock_path
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, args=(ready_timeout,), daemon=True)
        self.offset_us = 0

    def start(self):
        self.thread.start()

    def _run(self, ready_timeout):
        if not hasattr(socket, "AF_UNIX"):
            return
        deadline = time.time() + ready_timeout
        while time.time() < deadline and not os.path.exists(self.path):
            time.sleep(0.02)
        sock = None
        for _ in range(20):
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(self.path)
                break
            except OSError:
                sock = None
                time.sleep(0.05)
        if sock is None:
            return
        sock.settimeout(0.05)
        buf = b""
        while not self.stop.is_set():
            try:
                data = sock.recv(65536)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    recv_local = local_us()
                    try:
                        obj = json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        obj["_recv_local_us"] = recv_local
                        if self.first_ts is None and "tsUs" in obj:
                            self.first_ts = obj["tsUs"]
                            self.offset_us = recv_local - obj["tsUs"]
                        with self.lock:
                            self.lines.append(obj)
            except socket.timeout:
                continue
            except OSError:
                break
        try:
            sock.close()
        except OSError:
            pass

    def snapshot(self):
        with self.lock:
            return list(self.lines)


def read_cpu_seconds(pid):
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            h = k32.OpenProcess(0x0400 | 0x0010, False, pid)
            if not h:
                return None
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel = wintypes.FILETIME()
            user = wintypes.FILETIME()
            ok = k32.GetProcessTimes(h, ctypes.byref(creation), ctypes.byref(exit_t),
                                     ctypes.byref(kernel), ctypes.byref(user))
            k32.CloseHandle(h)
            if not ok:
                return None
            k = (kernel.dwHighDateTime << 32) | kernel.dwLowDateTime
            u = (user.dwHighDateTime << 32) | user.dwLowDateTime
            return (k + u) / 1e7
        out = subprocess.run(["ps", "-o", "time=", "-p", str(pid)],
                             capture_output=True, text=True)
        text = out.stdout.strip()
        if not text:
            return None
        if "-" in text:
            days, rest = text.split("-", 1)
        else:
            days, rest = "0", text
        parts = rest.split(":")
        if len(parts) == 3:
            secs = int(days) * 86400 + int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        elif len(parts) == 2:
            secs = int(days) * 86400 + int(parts[0]) * 60 + float(parts[1])
        else:
            secs = float(parts[0])
        return secs
    except Exception:
        return None


class SimTablet:
    """Live closed-loop run: engine + simulated tablet over modeled link."""

    def __init__(self, engine, scenario, link_name, seed, seconds=3.4, capture_fps=60,
                 out_root=None, extra_engine_args=None, quiet=True, regions=None, on_spawn=None):
        self.engine = engine
        self.scenario = scenario
        self.link_name = link_name
        self.link_cfg = lab_model.LINKS[link_name]
        self.seed = seed
        self.seconds = seconds
        self.capture_fps = capture_fps
        self.out_root = out_root
        self.extra_engine_args = list(extra_engine_args or [])
        self.quiet = quiet
        self.regions = regions  # None keeps the engine's default
        self.on_spawn = on_spawn
        self.events = []
        self.config = None
        self.acks_on = False
        self.telemetry = None
        self.proc = None
        self.conn = None
        self.link = None
        self.session_start_us = None
        self.run_end_us = None
        self.cpu_start = None
        self.cpu_end = None
        self.offset_us = 0
        self.recv_q = queue.Queue()
        self.recv_stop = threading.Event()
        self.recv_thread = None
        self.seq = itertools.count(1)
        self.wire_bytes_by_kind = collections.Counter()
        self.wire_count_by_kind = collections.Counter()
        self.decoder_free_us = 0
        self.gpu_free_us = 0
        self.vsync_period_num = 1_000_000
        self.vsync_period_den = 120
        self.raw_events = []
        self.raw_kind_counts = collections.Counter()
        self.ack_count = 0
        self.pong_count = 0
        self.error = None
        self.out_dir = None
        self.pending_dirty = None
        self.tile_sets = {}
        self.send_lock = threading.Lock()

    def now(self):
        return local_us() + self.offset_us

    def vsync_ceil(self, t):
        # Panel 120 Hz grid anchored at engine time 0 (t is microseconds).
        t = int(t)
        n = (t * 120 + 1_000_000 - 1) // 1_000_000
        return n * 1_000_000 // 120

    def _spawn_engine(self, out_dir):
        port_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        port_sock.bind(("127.0.0.1", 0))
        port = port_sock.getsockname()[1]
        port_sock.close()
        data_dir = os.path.join(out_dir, "engine-data")
        saved = {}
        env_set = {
            "SIDETAB_FAKE_SCENARIO": self.scenario,
            "SIDETAB_FAKE_SEED": str(self.seed),
            "SIDETAB_CAPTURE_FPS": str(self.capture_fps),
        }
        if self.scenario == "real_drag":
            env_set["SIDETAB_LAB_PICTURE"] = drag_picture.build()
        for k, v in env_set.items():
            saved[k] = os.environ.get(k)
            os.environ[k] = v
        try:
            argv = [self.engine, "--control-stdio", "--fake-source", "--no-bonjour",
                    "--port", str(port), "--data-dir", data_dir] + self.extra_engine_args
            proc = stream_check.EngineProcess(argv, out_dir)
            if self.on_spawn:
                self.on_spawn(proc.proc)
            proc.wait_ready()
            if self.regions is not None:
                proc.send_command({"cmd": "configure", "regions": self.regions})
                proc.wait_log_contains("regions %s" % ("true" if self.regions else "false"), 2.0)
        finally:
            for k, old in saved.items():
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old
        return proc, port, data_dir

    def _pair(self, port, data_dir):
        store = probe.ClientIdentityStore(os.path.join(self.out_dir, "probe-data"))
        with contextlib.redirect_stdout(io.StringIO()):
            conn, locally_trusted = probe.connect_and_handshake(
                "127.0.0.1", port, store, "latency-lab", allow_new_host=True, proto=3)
            probe.ensure_paired(
                conn, store, "127.0.0.1", port, locally_trusted, "accept",
                pair_method="code", confirm_delay=0.0, pair_timeout=10.0,
                force_pair=False, qr=None, bad_commit=False, malformed=False)
        return conn

    def _receiver(self):
        while not self.recv_stop.is_set():
            try:
                kind, payload = self.conn.recv(timeout=0.05)
            except socket.timeout:
                continue
            except Exception:
                break
            self.recv_q.put((local_us(), kind, payload))

    def _schedule(self, due, action, data):
        heapq.heappush(self.heap, (int(due), next(self.seq), action, data))

    def _send_wire(self, kind, payload):
        with self.send_lock:
            try:
                self.conn.send(kind, payload)
            except Exception:
                pass

    def _deliver(self, kind, payload, t_arrive, t_send_engine, wire_bytes):
        ev = {
            "seq": next(self.seq), "kind": kind, "payload": payload,
            "t_send_engine": int(t_send_engine), "t_arrive": int(t_arrive),
            "wire_bytes": int(wire_bytes), "t_visible": None, "t_swap": None,
            "decode_us": 0, "queue_us": 0, "compose_us": 0, "tablet_us": 0,
        }
        self.wire_bytes_by_kind[kind] += wire_bytes
        self.wire_count_by_kind[kind] += 1
        def keep():
            self.raw_events.append(dict(ev))
        if kind == CONFIG:
            self.config = json.loads(payload.decode("utf-8"))
            self.acks_on = bool(self.config.get("acks", False))
            if self.session_start_us is None:
                self.session_start_us = t_arrive
                self.run_end_us = self.session_start_us + int(self.seconds * 1e6)
                self.cpu_start = read_cpu_seconds(self.proc.proc.pid)
                if self.link is None:
                    self.link = LinkModel(self.link_cfg, self.seed, t_arrive)
                # The tablet asks for a keyframe once its sink is ready, as the app does in setSink.
                self._schedule(t_arrive + self.link.reverse_delay(21), "send", (KEYFRAME_REQUEST, b""))
            self.events.append(ev)
            keep()
            return
        if kind == HOST_PING:
            if len(payload) >= 8:
                rtt_extra = self.link.reverse_delay(len(payload) + 21) if self.link else 0
                due = t_arrive + rtt_extra
                self._schedule(due, "send", (PONG, payload))
            self.events.append(ev)
            keep()
            return
        if kind in (HOST_PONG, PING, BYE, DEACTIVATED, TELEMETRY, CURSOR_SHAPE, CURSOR_POS):
            self.events.append(ev)
            keep()
            return
        if kind == DIRTY:
            self.events.append(ev)
            keep()
            return
        # Model tablet pipeline for display messages.
        model = self._tablet_model(kind, payload, t_arrive)
        ev.update(model["ev"])
        self.events.append(ev)
        keep()
        self.raw_kind_counts[kind] += 1
        if model.get("ack") is not None:
            ack_kind, ack_payload, ack_due = model["ack"]
            self._schedule(ack_due, "send", (ack_kind, ack_payload))

    def _tablet_model(self, kind, payload, t_arrive):
        ev = {}
        ack = None
        visible = None
        link = self.link
        if kind == SCALED_FRAME:
            if len(payload) < 14:
                return {"ev": ev}
            pts, flags, rung, rw, rh = struct.unpack(">QBBHH", payload[:14])
            key = bool(flags & 1)
            prime = bool(flags & 2)
            ev["pts"] = pts
            ev["rung"] = rung
            ev["rw"] = rw
            ev["rh"] = rh
            ev["key"] = key
            ev["prime"] = prime
            dur = lab_model.DECODE_SCALED_KEY_MS if key else lab_model.DECODE_P_MS
            dec_start = max(t_arrive, self.decoder_free_us)
            dec_end = int(dec_start + dur * 1000)
            self.decoder_free_us = dec_end
            ev["decode_start"] = int(dec_start)
            ev["decode_end"] = int(dec_end)
            ev["decode_us"] = int(dec_end - dec_start)
            ev["queue_us"] = int(dec_start - t_arrive)
            if prime:
                return {"ev": ev}
            comp_start = max(dec_end, self.gpu_free_us)
            swap = int(comp_start + lab_model.VIDEO_COMPOSE_MS * 1000)
            self.gpu_free_us = swap
            vis = self.vsync_ceil(swap + lab_model.SF_DURATION_MS * 1000)
            ev["compose_start"] = int(comp_start)
            ev["t_swap"] = swap
            ev["t_visible"] = vis
            ev["compose_us"] = int(swap - dec_end)
            ev["tablet_us"] = int(vis - t_arrive)
            if self.acks_on:
                tablet_us = max(0, swap - t_arrive)
                decode_us = max(0, dec_end - dec_start)
                ack_payload = struct.pack(">QII", pts, min(tablet_us, 0xffffffff), min(decode_us, 0xffffffff))
                ack_due = swap + link.reverse_delay(len(ack_payload) + 21)
                ack = (PRESENTED_ACK, ack_payload, ack_due)
            visible = vis
        elif kind == FRAME:
            if len(payload) < 9:
                return {"ev": ev}
            pts, flags = struct.unpack(">QB", payload[:9])
            key = bool(flags & 1)
            ev.update({"pts": pts, "key": key})
            dur = lab_model.DECODE_TILE_KEY_MS if key else lab_model.DECODE_P_MS
            dec_start = max(t_arrive, self.decoder_free_us)
            dec_end = int(dec_start + dur * 1000)
            self.decoder_free_us = dec_end
            ev.update({"decode_start": int(dec_start), "decode_end": int(dec_end),
                       "decode_us": int(dec_end - dec_start), "queue_us": int(dec_start - t_arrive)})
            comp_start = max(dec_end, self.gpu_free_us)
            swap = int(comp_start + lab_model.VIDEO_COMPOSE_MS * 1000)
            self.gpu_free_us = swap
            vis = self.vsync_ceil(swap + lab_model.SF_DURATION_MS * 1000)
            ev.update({"t_swap": swap, "t_visible": vis, "compose_us": int(swap - dec_end),
                       "tablet_us": int(vis - t_arrive)})
            if self.acks_on:
                ack_payload = struct.pack(">QII", pts, max(0, swap - t_arrive), 0)
                ack = (PRESENTED_ACK, ack_payload, swap + link.reverse_delay(len(ack_payload) + 21))
            visible = vis
        elif kind == REGION:
            info = None
            try:
                info = region_parse(payload, FULL_W, FULL_H,
                                    bool(self.config and isinstance(self.config.get("regions"), dict)
                                         and self.config["regions"].get("copy") is True))
            except Exception:
                # Minimal parse for timing on malformed payloads.
                try:
                    pts, flags, codec = struct.unpack(">QBB", payload[:10])
                    info = {"pts": pts, "flags": flags, "codec": codec, "rects": [],
                            "rawBytes": max(0, len(payload) - 20), "compBytes": len(payload)}
                except Exception:
                    return {"ev": ev}
            rects = info["rects"]
            pixels = sum(w * h for _, _, w, h in rects) if rects else 0
            raw = info["rawBytes"]
            codec = info["codec"]
            speed = 600_000_000.0 if codec == 1 else (1_400_000_000.0 if codec == 2 else 1_800_000_000.0)
            dur = lab_model.REGION_DECODE_FLOOR_MS + raw / speed * 1000.0
            dec_start = t_arrive
            dec_end = int(dec_start + dur * 1000)
            upload = lab_model.UPLOAD_FLOOR_MS + (lab_model.UPLOAD_FULL_MS - lab_model.UPLOAD_FLOOR_MS) * (
                pixels / float(FULL_W * FULL_H)) + lab_model.REGION_DRAW_MS
            if info["flags"] & 2:
                upload += lab_model.REGION_COPY_MS
            comp_start = max(dec_end, self.gpu_free_us)
            swap = int(comp_start + upload * 1000)
            self.gpu_free_us = swap
            vis = self.vsync_ceil(swap + lab_model.SF_DURATION_MS * 1000)
            pts = info["pts"]
            ev.update({"pts": pts, "region_flags": info["flags"], "codec": codec,
                       "raw_bytes": raw, "comp_bytes": len(payload),
                       "decode_start": int(dec_start), "decode_end": int(dec_end),
                       "decode_us": int(dec_end - dec_start), "queue_us": 0,
                       "compose_start": int(comp_start), "t_swap": swap, "t_visible": vis,
                       "compose_us": int(swap - dec_end), "tablet_us": int(vis - t_arrive)})
            if self.acks_on:
                ack_payload = struct.pack(">QII", pts, max(0, swap - t_arrive),
                                          min(0xffffffff, int(dec_end - dec_start)))
                ack = (PRESENTED_ACK, ack_payload, swap + link.reverse_delay(len(ack_payload) + 21))
            visible = vis
        elif kind == STILL:
            if len(payload) < 17:
                return {"ev": ev}
            s_pts, sx, sy, sw, sh, fmt = struct.unpack(">QHHHHB", payload[:17])
            ev.update({"pts": s_pts})
            dur = lab_model.STILL_PNG_DECODE_MS
            dec_start = t_arrive
            dec_end = int(dec_start + dur * 1000)
            upload = lab_model.UPLOAD_FLOOR_MS + (lab_model.UPLOAD_FULL_MS - lab_model.UPLOAD_FLOOR_MS) * (
                (sw * sh) / float(FULL_W * FULL_H)) + lab_model.REGION_DRAW_MS
            comp_start = max(dec_end, self.gpu_free_us)
            swap = int(comp_start + upload * 1000)
            self.gpu_free_us = swap
            vis = self.vsync_ceil(swap + lab_model.SF_DURATION_MS * 1000)
            ev.update({"decode_start": int(dec_start), "decode_end": int(dec_end),
                       "decode_us": int(dec_end - dec_start), "queue_us": 0,
                       "compose_start": int(comp_start), "t_swap": swap, "t_visible": vis,
                       "compose_us": int(swap - dec_end), "tablet_us": int(vis - t_arrive)})
            visible = vis
        elif kind == TILE:
            if len(payload) < 11:
                return {"ev": ev}
            pts, flags, index, mask = struct.unpack(">QBBB", payload[:11])
            key = bool(flags & 1)
            ev.update({"pts": pts, "key": key, "tile": index, "mask": mask})
            dur = lab_model.DECODE_TILE_KEY_MS if key else lab_model.DECODE_TILE_P_MS
            dec_start = max(t_arrive, self.decoder_free_us)
            dec_end = int(dec_start + dur * 1000)
            self.decoder_free_us = dec_end
            ev.update({"decode_start": int(dec_start), "decode_end": int(dec_end),
                       "decode_us": int(dec_end - dec_start), "queue_us": int(dec_start - t_arrive)})
            st = self.tile_sets.setdefault(pts, {"mask": mask, "indices": set(), "last": dec_end})
            st["indices"].add(index)
            st["last"] = max(st["last"], dec_end)
            if len(st["indices"]) == int(mask).bit_count():
                comp_start = max(st["last"], self.gpu_free_us)
                swap = int(comp_start + lab_model.VIDEO_COMPOSE_MS * 1000)
                self.gpu_free_us = swap
                vis = self.vsync_ceil(swap + lab_model.SF_DURATION_MS * 1000)
                ev.update({"t_swap": swap, "t_visible": vis, "compose_start": int(comp_start),
                           "compose_us": int(swap - st["last"]),
                           "tablet_us": int(vis - t_arrive)})
                if self.acks_on:
                    ack_payload = struct.pack(">QII", pts, max(0, swap - st["last"]), 0)
                    ack = (PRESENTED_ACK, ack_payload, swap + link.reverse_delay(len(ack_payload) + 21))
                visible = vis
        return {"ev": ev, "ack": ack, "visible": visible}

    def run(self):
        self.out_dir = tempfile.mkdtemp(prefix="sidetab-lab-", dir=self.out_root)
        try:
            self.proc, port, data_dir = self._spawn_engine(self.out_dir)
            self.telemetry = TelemetryReader(os.path.join(data_dir, "telemetry.sock"))
            self.telemetry.start()
            self.conn = self._pair(port, data_dir)
            if self.telemetry.first_ts is not None:
                self.offset_us = self.telemetry.offset_us
                self.telemetry.offset_us = 0
            self.conn.send(HELLO, make_hello())
            self.link = LinkModel(self.link_cfg, self.seed, local_us())
            self.recv_thread = threading.Thread(target=self._receiver, daemon=True)
            self.recv_thread.start()
            self.heap = []
            pos = 0
            waiting = None
            give_up = time.monotonic() + self.seconds + 30.0
            while True:
                if time.monotonic() > give_up:
                    raise RuntimeError("the stream did not start")
                now = self.now()
                if self.run_end_us is not None and now >= self.run_end_us:
                    self.cpu_end = read_cpu_seconds(self.proc.proc.pid)
                    break
                # Receive wire messages and put them through the forward link model.
                while True:
                    if waiting is None:
                        try:
                            waiting = self.recv_q.get_nowait()
                        except queue.Empty:
                            break
                    local_recv, kind, payload = waiting
                    waiting = None
                    t_send = local_recv + self.offset_us
                    wire = len(payload) + 21
                    t_arrive = self.link.forward(t_send, wire)
                    if t_arrive < now:
                        t_arrive = now
                    self._schedule(t_arrive, "deliver", (kind, payload, int(t_send), wire))
                # Apply due events.
                now = self.now()
                while self.heap and self.heap[0][0] <= now:
                    due, _, action, data = heapq.heappop(self.heap)
                    if action == "send":
                        k, p = data
                        self._send_wire(k, p)
                        if k == PONG:
                            self.pong_count += 1
                        else:
                            self.ack_count += 1
                    elif action == "deliver":
                        k, p, t_send, wire = data
                        self._deliver(k, p, due, t_send, wire)
                # Wake on new input or at the next scheduled event.
                timeout = 0.004
                if self.heap:
                    nxt = self.heap[0][0]
                    timeout = max(0.0002, min(timeout, (nxt - self.now()) / 1e6))
                if self.run_end_us is not None:
                    rem = (self.run_end_us - self.now()) / 1e6
                    if rem < timeout:
                        timeout = max(0.0002, rem)
                # The message that ends the wait is handled first: putting it back would reorder it.
                try:
                    waiting = self.recv_q.get(timeout=timeout)
                except queue.Empty:
                    pass
            # Snapshot telemetry and shut down.
            if self.cpu_start is None:
                self.cpu_start = self.cpu_end
            self.recv_stop.set()
            try:
                self.conn.close()
            except Exception:
                pass
            try:
                self.proc.quit()
            except Exception:
                pass
            try:
                self.proc.close_files()
            except Exception:
                pass
            self.telemetry.stop.set()
            self.telemetry.thread.join(timeout=0.5)
            return self._result()
        finally:
            self.recv_stop.set()
            try:
                if self.proc is not None:
                    self.proc.stop()
            except Exception:
                pass

    def _result(self):
        return {
            "scenario": self.scenario, "link": self.link_name, "seed": self.seed,
            "capture_fps": self.capture_fps,
            "engine": self.engine, "seconds": self.seconds, "config": self.config,
            "raw_events": self.raw_events, "telemetry": self.telemetry.snapshot() if self.telemetry else [],
            "wire_bytes_by_kind": dict(self.wire_bytes_by_kind),
            "wire_count_by_kind": dict(self.wire_count_by_kind),
            "cpu_seconds": (None if self.cpu_start is None or self.cpu_end is None
                            else max(0.0, self.cpu_end - self.cpu_start)),
            "session_start_us": self.session_start_us,
            "run_end_us": self.run_end_us,
            "out_dir": self.out_dir,
            "offset_us": self.offset_us,
        }


# ---- Offline decode, verification and scoring ---------------------------------------------

class _BitReader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def u(self, n):
        v = 0
        for _ in range(n):
            if self.pos >> 3 >= len(self.data):
                raise ValueError("short bitstream")
            v = (v << 1) | ((self.data[self.pos >> 3] >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self):
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("bad exp-golomb")
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)

    def se(self):
        v = self.ue()
        return (v + 1) // 2 if (v & 1) else -(v // 2)


def _rbsp(nal):
    out = bytearray()
    zeros = 0
    for b in nal:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        if b == 0:
            zeros += 1
        else:
            zeros = 0
    return bytes(out)


def _annex_b_nalus(data):
    starts = []
    i = 0
    while i + 3 <= len(data):
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            starts.append((i, 3))
            i += 3
        elif i + 4 <= len(data) and data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 0 and data[i + 3] == 1:
            starts.append((i, 4))
            i += 4
        else:
            i += 1
    out = []
    for idx, (pos, sc) in enumerate(starts):
        end = starts[idx + 1][0] if idx + 1 < len(starts) else len(data)
        nal = data[pos + sc:end]
        if nal:
            out.append(nal)
    return out


def _parse_sps(nal):
    r = _BitReader(_rbsp(nal[1:]))
    profile = r.u(8)
    r.u(8)  # constraint flags
    r.u(8)  # level
    r.ue()  # sps id
    chroma_format_idc = 1
    separate_colour_plane = 0
    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
        chroma_format_idc = r.ue()
        if chroma_format_idc == 3:
            separate_colour_plane = r.u(1)
        r.ue()  # bit_depth_luma_minus8
        r.ue()  # bit_depth_chroma_minus8
        r.u(1)  # qpprime_y_zero_transform_bypass_flag
        if r.u(1):  # seq_scaling_matrix_present_flag
            count = 8 if chroma_format_idc != 3 else 12
            for i in range(count):
                if r.u(1):
                    last = 8
                    nxt = 8
                    for _ in range(63 if i < 6 else 15):
                        if nxt != 0:
                            nxt = (last + r.se() + 256) % 256
                        last = last if nxt == 0 else nxt
    log2_max_frame_num = r.ue() + 4
    poc_type = r.ue()
    if poc_type == 0:
        r.ue()
    elif poc_type == 1:
        r.u(1)
        r.se()
        r.se()
        for _ in range(r.ue()):
            r.se()
    r.ue()  # max_num_ref_frames
    r.u(1)  # gaps_in_frame_num_value_allowed_flag
    r.ue()  # pic_width_in_mbs_minus1
    r.ue()  # pic_height_in_map_units_minus1
    frame_mbs_only = r.u(1)
    if not frame_mbs_only:
        r.u(1)
    r.u(1)  # direct_8x8_inference_flag
    return {"log2_max_frame_num": log2_max_frame_num,
            "frame_mbs_only": bool(frame_mbs_only),
            "separate_colour_plane": bool(separate_colour_plane)}


def _parse_slice_header(nal, sps):
    r = _BitReader(_rbsp(nal[1:]))
    r.ue()  # first_mb_in_slice
    slice_type = r.ue() % 5
    r.ue()  # pps id
    if sps and sps.get("separate_colour_plane"):
        r.u(2)
    frame_num = 0
    if sps:
        frame_num = r.u(sps["log2_max_frame_num"])
    nal_type = nal[0] & 0x1f
    return {"nal_type": nal_type, "slice_type": slice_type,
            "frame_num": frame_num, "idr": nal_type == 5}


def h264_packet_info(data, ctx_store):
    """Returns (slice_type, frame_num, idr, log2_max_frame_num) for one frame packet."""
    nals = _annex_b_nalus(data)
    if not nals:
        return None
    for nal in nals:
        nt = nal[0] & 0x1f
        if nt == 7:
            try:
                ctx_store["sps"] = _parse_sps(nal)
            except Exception:
                pass
    sps = ctx_store.get("sps")
    for nal in nals:
        nt = nal[0] & 0x1f
        if nt in (1, 5):
            try:
                info = _parse_slice_header(nal, sps)
                return info, ctx_store.get("sps")
            except Exception:
                return None
    return None


def scene_change_ticks(scenario, seed, width=FULL_W, height=FULL_H):
    sc = lab_scene.Scene(width, height, lab_scene.SCENARIOS[scenario], seed)
    ticks = []
    stop = lab_scene.scenario_stop_tick(lab_scene.SCENARIOS[scenario])
    for t in range(0, stop + 1):
        if sc.step(t):
            ticks.append(t)
    return ticks


def score_run(res):
    scenario = res["scenario"]
    seed = res["seed"]
    width, height = FULL_W, FULL_H
    sid = lab_scene.SCENARIOS[scenario]
    stop_tick = lab_scene.scenario_stop_tick(sid)
    changes = scene_change_ticks(scenario, seed)

    # Final true picture for exactness (without the metadata bar).
    final_scene = lab_scene.Scene(width, height, sid, seed)
    for t in range(0, stop_tick + 1):
        final_scene.step(t)
    final_img = final_scene.img.copy()
    final_bytes = final_img.tobytes()

    # Scene mirror advanced lazily for pixel checks.
    ref_scene = lab_scene.Scene(width, height, sid, seed)
    ref_tick = -1

    def advance_ref(tick):
        nonlocal ref_tick
        if tick < ref_tick:
            # Rare late message for an older content tick: rebuild that picture locally.
            local = lab_scene.Scene(width, height, sid, seed)
            for t in range(tick + 1):
                local.step(t)
            return local.img
        while ref_tick < tick:
            ref_tick += 1
            ref_scene.step(ref_tick)
        return ref_scene.img

    def newer_picture_matches(rects, pixels, tick, sent_us):
        # A REGION without the stamp can show a capture that no earlier message showed yet.
        anchor = max((t for t in tick_created if t <= tick), default=None)
        if anchor is None:
            return False
        newest = anchor + int((sent_us - tick_created[anchor]) * res.get("capture_fps", 60) // 1_000_000) + 1
        local = lab_scene.Scene(width, height, sid, seed)
        for t in range(newest + 1):
            local.step(t)
            if t > tick and rect_matches_image(rects, pixels, local.img, width, height):
                return True
        return False

    blocks_x = (width + 63) // 64
    blocks_y = (height + 63) // 64
    total_blocks = sum(1 for by in range(blocks_y) if by * 64 >= lab_scene.BAR_H) * blocks_x
    exact = bytearray(blocks_x * blocks_y)
    exact_count = 0
    exact_since = None

    events = sorted(res["raw_events"], key=lambda e: (e["t_arrive"], e["seq"]))
    decoded_events = []
    tick_visible = {}
    tick_created = {}
    tick_shown_event = {}
    errors = {"region_errors": 0, "still_errors": 0, "h264_errors": 0,
              "h264_frame_gap": 0, "h264_pixel_error": 0,
              "stamp_mismatch": 0, "pixel_mismatch": 0, "dual_emit": 0}
    error_examples = []
    mae_sum = 0.0
    mae_count = 0
    mae_max_pct = 0.0
    video_frames = 0
    h264_prev = {}
    h264_parse_state = {}
    lossless_messages = 0
    pending_dirty = None
    tick_ref_cache = {}
    # The tablet's lossless pixels, so that COPY ops are applied and checked like rect pixels.
    canvas = Image.new("RGB", (width, height))
    copy_ops = 0
    copy_neg = False
    h264_ctx = {}
    h264_rung_seen_message = collections.Counter()
    region_msgs_by_tick = collections.Counter()
    video_msgs_by_tick = collections.Counter()
    stop_created = None
    max_tick_seen = 0

    def clear_dirty_blocks(pts, payload, when_us):
        nonlocal exact_count, exact_since
        if len(payload) < 10:
            return
        d_pts, count = struct.unpack(">QH", payload[:10])
        off = 10
        for _ in range(count):
            if off + 8 > len(payload):
                break
            rx, ry, rw, rh = struct.unpack(">HHHH", payload[off:off + 8])
            off += 8
            c0 = rx // 64
            c1 = (rx + rw + 63) // 64
            r0 = ry // 64
            r1 = (ry + rh + 63) // 64
            for br in range(r0, r1):
                if br * 64 < lab_scene.BAR_H:
                    continue
                for bc in range(c0, c1):
                    if bc >= blocks_x or br >= blocks_y:
                        continue
                    idx = br * blocks_x + bc
                    if exact[idx]:
                        exact[idx] = 0
                        exact_count -= 1
        if exact_count < total_blocks:
            exact_since = None

    def mark_lossless_blocks(rects, pixels, tick, final_compare=True):
        nonlocal exact_count, exact_since
        off = 0
        for ri, (rx, ry, rw, rh) in enumerate(rects):
            c0 = rx // 64
            c1 = (rx + rw + 63) // 64
            r0 = ry // 64
            r1 = (ry + rh + 63) // 64
            for br in range(r0, r1):
                if br * 64 < lab_scene.BAR_H:
                    continue
                for bc in range(c0, c1):
                    if bc >= blocks_x or br >= blocks_y:
                        continue
                    bx, by = bc * 64, br * 64
                    # Block may be covered by multiple rects; this rect carries the block only
                    # when block-aligned rect covers it (wire rects are block-aligned).
                    matches = block_matches_final(rects, pixels, ri, bx, by, final_bytes, width)
                    idx = br * blocks_x + bc
                    if matches:
                        if not exact[idx]:
                            exact[idx] = 1
                            exact_count += 1
                    else:
                        if exact[idx]:
                            exact[idx] = 0
                            exact_count -= 1
            off += rw * rh * 3
        if exact_count >= total_blocks:
            if exact_since is None:
                exact_since = last_visible_time
        else:
            exact_since = None

    def mark_copied_blocks(canvas, boxes):
        nonlocal exact_count, exact_since
        for x0, y0, x1, y1 in boxes:
            for br in range(y0 // 64, min((y1 + 63) // 64, blocks_y)):
                for bc in range(x0 // 64, min((x1 + 63) // 64, blocks_x)):
                    box = (bc * 64, max(br * 64, lab_scene.BAR_H), min(bc * 64 + 64, width), min(br * 64 + 64, height))
                    same = box[1] >= box[3] or not ImageChops.difference(
                        canvas.crop(box), final_img.crop(box)).getbbox()
                    idx = br * blocks_x + bc
                    if br * 64 >= lab_scene.BAR_H and exact[idx] != same:
                        exact[idx] = 1 if same else 0
                        exact_count += 1 if same else -1
        exact_since = (exact_since or last_visible_time) if exact_count >= total_blocks else None

    # Decode and verify each event in arrival order.
    for ev in events:
        kind = ev["kind"]
        payload = ev["payload"]
        t_arr = ev["t_arrive"]
        last_visible_time = ev.get("t_visible") or t_arr
        if kind == DIRTY:
            pending_dirty = payload
            continue
        if kind == CONFIG:
            copy_neg = isinstance((res.get("config") or {}).get("regions"), dict) and \
                (res.get("config") or {})["regions"].get("copy") is True
            continue
        if kind == REGION:
            lossless_messages += 1
            try:
                info = region_parse(payload, width, height,
                                    isinstance((res.get("config") or {}).get("regions"), dict)
                                    and (res.get("config") or {})["regions"].get("copy") is True)
            except Exception as exc:
                errors["region_errors"] += 1
                if len(error_examples) < 5:
                    error_examples.append("REGION parse: %s" % exc)
                continue
            rects = info["rects"]
            pixels = info["pixels"]
            copies = info.get("copies") or []
            if copies:
                copy_ops += len(copies)
                before = canvas.copy()
                for sx, sy, dx, dy, w, h in copies:
                    canvas.paste(before.crop((sx, sy, sx + w, sy + h)), (dx, dy))
            off = 0
            for rx, ry, rw, rh in rects:
                canvas.paste(Image.frombytes("RGB", (rw, rh), pixels[off:off + rw * rh * 3]), (rx, ry))
                off += rw * rh * 3
            stamp = read_barcode_rects(rects, pixels)
            stamped = stamp is not None
            if stamp is None and copy_neg:
                # Fine rects carry only the changed rows of the bar; the tablet shows all of it.
                stamp = read_barcode_image(canvas)
            tick = None
            created = None
            is_capture = False
            if stamp is not None:
                tick_stamp, created32 = stamp
                ref_now = t_arr + (ev.get("tablet_us") or 0)
                created = unwrap32(created32, ref_now)
                if info["pts"] and abs(created - info["pts"]) <= 5000:
                    is_capture = True
                    tick = tick_stamp & 0xffff
                    tick_created.setdefault(tick, created)
                else:
                    # A settle REGION covers old content; its PTS is a send time, not creation.
                    tick = tick_stamp & 0xffff
            if tick is None or tick > 1000:
                tick = max(tick_ref_cache.keys()) if tick_ref_cache else 0
            ref = advance_ref(tick)
            if ref is None:
                errors["region_errors"] += 1
                continue
            tick_ref_cache[tick] = True
            max_tick_seen = max(max_tick_seen, tick)
            # Verify every content pixel in the region against the reference picture.
            if not (rect_matches_image(rects, pixels, ref, width, height)
                    or (not stamped and newer_picture_matches(rects, pixels, tick, info["pts"]))):
                errors["pixel_mismatch"] += 1
                errors["region_errors"] += 1
                if len(error_examples) < 5:
                    error_examples.append("REGION pixels tick %d pts %d" % (tick, info["pts"]))
            boxes = [(dx, max(dy, lab_scene.BAR_H), dx + w, dy + h) for _, _, dx, dy, w, h in copies
                     if dy + h > lab_scene.BAR_H]
            if any(ImageChops.difference(canvas.crop(box), ref.crop(box)).getbbox() for box in boxes):
                errors["pixel_mismatch"] += 1
                errors["region_errors"] += 1
                if len(error_examples) < 5:
                    error_examples.append("COPY pixels tick %d pts %d" % (tick, info["pts"]))
            if is_capture:
                tick_visible[tick] = min(tick_visible.get(tick, 1 << 62), ev["t_visible"])
                tick_shown_event[tick] = ev
                region_msgs_by_tick[tick] += 1
                if tick == stop_tick and created is not None:
                    stop_created = created if stop_created is None else min(stop_created, created)
            mark_lossless_blocks(rects, pixels, tick)
            if copies:
                mark_copied_blocks(canvas, boxes)
            decoded_events.append({"ev": ev, "tick": tick, "stamp": stamped,
                                    "created": created, "info": info})
            continue
        if kind == STILL:
            lossless_messages += 1
            try:
                info = decode_still_payload(payload)
            except Exception as exc:
                errors["still_errors"] += 1
                if len(error_examples) < 5:
                    error_examples.append("STILL: %s" % exc)
                continue
            tick = max(tick_ref_cache.keys()) if tick_ref_cache else 0
            ref = advance_ref(tick)
            img = info["img"]
            refcrop = ref.crop((info["x"], info["y"], info["x"] + info["w"], info["y"] + info["h"]))
            # Ignore top bar rows.
            dy = max(0, lab_scene.BAR_H - info["y"])
            if ImageChops.difference(img.crop((0, dy, info["w"], info["h"])),
                                     refcrop.crop((0, dy, info["w"], info["h"]))).getbbox():
                errors["pixel_mismatch"] += 1
                errors["still_errors"] += 1
            if pending_dirty is not None:
                clear_dirty_blocks(0, pending_dirty, ev["t_visible"])
                pending_dirty = None
            # Mark exact blocks from still pixels via its rects/pixels.
            pix = img.tobytes()
            mark_lossless_blocks([(info["x"], info["y"], info["w"], info["h"])], pix, tick)
            decoded_events.append({"ev": ev, "tick": tick, "info": info})
            continue
        if kind in (SCALED_FRAME, FRAME, TILE):
            if kind == TILE:
                # Only process completed tile sets; append each tile packet to the decoder.
                pass
            if ev.get("t_visible") is None and kind == TILE:
                decoded_events.append({"ev": ev, "tick": None})
                continue
            # Decode timestamp/error from H.264 (PyAV) and validate pixels sampled.
            ev_key = (kind, ev.get("rung", 0), ev.get("tile", 0))
            ctx = h264_ctx.get(ev_key)
            if ctx is None and av is not None:
                try:
                    ctx = av.CodecContext.create("h264", "r")
                    ctx.open()
                except Exception:
                    ctx = None
                h264_ctx[ev_key] = ctx
            t_arr = t_arr
            is_prime = kind == SCALED_FRAME and bool(ev.get("prime"))
            if ev.get("t_visible") is None and not is_prime:
                decoded_events.append({"ev": ev, "tick": None})
                continue
            frame_img = None
            decoded = None
            if kind == SCALED_FRAME:
                data = payload[14:]
            elif kind == FRAME:
                data = payload[9:]
            else:
                data = payload[11:]
            info = h264_packet_info(data, h264_parse_state.setdefault(ev_key, {}))
            if info is not None:
                sinfo, sps = info
                prev = h264_prev.get(ev_key)
                if not sinfo["idr"]:
                    if prev is None or not sps:
                        errors["h264_frame_gap"] += 1
                        if len(error_examples) < 8:
                            error_examples.append("H264 P without ref %s pts %s frame_num %d" % (ev_key, ev.get("pts"), sinfo["frame_num"]))
                    else:
                        max_num = 1 << sps["log2_max_frame_num"]
                        expected = (prev["frame_num"] + 1) % max_num
                        if sinfo["frame_num"] != expected:
                            errors["h264_frame_gap"] += 1
                            if len(error_examples) < 8:
                                error_examples.append("H264 frame_num gap %s pts %s prev %d got %d (expected %d)" % (ev_key, ev.get("pts"), prev["frame_num"], sinfo["frame_num"], expected))
                h264_prev[ev_key] = sinfo
            else:
                errors["h264_frame_gap"] += 1
                if len(error_examples) < 8:
                    error_examples.append("H264 slice not parsed %s pts %s" % (ev_key, ev.get("pts")))
            decode_failed = False
            if ctx is not None:
                try:
                    frames = ctx.decode(av.Packet(data))
                    if frames:
                        decoded = frames[-1]
                        frame_img = decoded.to_image()
                except Exception as exc:
                    errors["h264_errors"] += 1
                    decode_failed = True
                    if len(error_examples) < 5:
                        error_examples.append("H264 decode: %s" % exc)
            if is_prime:
                # The prime frame only warms the scaled decoder; the host does not show it.
                decoded_events.append({"ev": ev, "tick": None})
                continue
            if frame_img is None:
                if not decode_failed:
                    errors["h264_errors"] += 1
                decoded_events.append({"ev": ev, "tick": None})
                continue
            stamp = read_barcode_image(frame_img)
            tick, created32 = stamp
            if tick > 1000:
                errors["stamp_mismatch"] += 1
                tick = (tick & 0xffff)
            created = unwrap32(created32, ev.get("t_visible") or t_arr)
            # Engine PTS can be bumped after a settle uses wall time; the pixel stamp is the
            # content creation clock. Flag only gross disagreement (pool/decoder corruption).
            # A quiet capture repeats the last picture's stamp under a newer pts.
            age = created - ev["pts"] if ev.get("pts") else 0
            if age > 5000 or (age < -5000 and scenario != "video_pause" and tick != stop_tick):
                errors["stamp_mismatch"] += 1
                if len(error_examples) < 5:
                    error_examples.append("stamp created %d != pts %d tick %d" % (created, ev["pts"], tick))
            tick_created.setdefault(tick, created)
            tick_ref_cache[tick] = True
            max_tick_seen = max(max_tick_seen, tick)
            # Apply accompanying DIRTY to the overlay before checking exactness.
            if pending_dirty is not None:
                clear_dirty_blocks(0, pending_dirty, ev["t_visible"])
                pending_dirty = None
            tick_visible[tick] = min(tick_visible.get(tick, 1 << 62), ev["t_visible"])
            tick_shown_event[tick] = ev
            video_msgs_by_tick[tick] += 1
            if tick == stop_tick and created is not None and stop_created is None:
                stop_created = created
            # Pixel error vs true content, sampled to keep runs fast.
            video_frames += 1
            if video_frames % 3 == 1:
                ref = advance_ref(tick)
                if ref is not None:
                    rw, rh = frame_img.size
                    ref_small = ref.resize((rw, rh), Image.BILINEAR)
                    box = (0, int(lab_scene.BAR_H * rh / float(height)), rw, rh)
                    a = frame_img.crop(box)
                    b = ref_small.crop(box)
                    diff = ImageChops.difference(a, b)
                    stat = ImageStat.Stat(diff)
                    mae = sum(stat.mean) / 3.0
                    mae_sum += mae
                    mae_count += 1
                    pct = mae / 255.0 * 100.0
                    if pct > mae_max_pct:
                        mae_max_pct = pct
                    if pct > 20.0:
                        errors["h264_pixel_error"] += 1
                        if len(error_examples) < 8:
                            error_examples.append("H264 pixel error pts %s tick %s MAE %.1f%%" % (ev.get("pts"), tick, pct))
            decoded_events.append({"ev": ev, "tick": tick, "created": created,
                                   "img": frame_img})
            continue
        # other messages
        decoded_events.append({"ev": ev, "tick": None})

    # If settle region messages lacked stamps, their exact block marking used the latest known tick.
    # Dual emit: a content tick that produced both a stamped REGION and a video frame.
    dual = set(region_msgs_by_tick) & set(video_msgs_by_tick)
    errors["dual_emit"] = len(dual)

    # Latency samples: earliest visible display message carrying each content-change tick.
    motion_ticks = [t for t in changes]
    first_motion = min(motion_ticks) if motion_ticks else 0
    last_motion = max(motion_ticks) if motion_ticks else 0
    # Exclude the initial tick from content->visible latency for continuous workloads except
    # when it is the only content change (long still).
    latency_ticks = list(motion_ticks)
    if len(latency_ticks) > 1 and latency_ticks[0] == 0:
        latency_ticks = latency_ticks[1:]
    samples_ms = []
    stage = collections.defaultdict(list)
    shown_ticks = []
    for tick in latency_ticks:
        if tick in tick_visible and tick in tick_created:
            ev = tick_shown_event[tick]
            created = tick_created[tick]
            vis = tick_visible[tick]
            lat = (vis - created) / 1000.0
            if lat < -5.0 or lat > 5000.0:
                continue
            samples_ms.append(lat)
            shown_ticks.append(tick)
            t_send = ev["t_send_engine"]
            t_arr = ev["t_arrive"]
            stage["engine"].append((t_send - created) / 1000.0)
            stage["link"].append((t_arr - t_send) / 1000.0)
            stage["tablet"].append((vis - t_arr) / 1000.0)
            stage["tablet_decode"].append(ev.get("decode_us", 0) / 1000.0)
            stage["tablet_compose"].append(ev.get("compose_us", 0) / 1000.0)
            stage["tablet_queue"].append(ev.get("queue_us", 0) / 1000.0)
            stage["swap_to_visible"].append((vis - (ev.get("t_swap") or vis)) / 1000.0)
    # Frame intervals among shown unique content ticks (motion).
    vis_times = sorted(tick_visible[t] for t in shown_ticks if t in tick_visible)
    intervals_ms = [(vis_times[i + 1] - vis_times[i]) / 1000.0
                    for i in range(len(vis_times) - 1)]
    # Refresh occupancy stats on the 120 Hz grid during motion.
    repeated = 0
    dropped = 0
    refresh_slots = 0
    if vis_times:
        start_v = vis_times[0] - vis_times[0] % int(lab_model.VSYNC_MS * 1000)
        end_v = vis_times[-1]
        slots = {}
        for t in vis_times:
            slot = int(round(t / (lab_model.VSYNC_MS * 1000)))
            if slot in slots:
                dropped += 1
            else:
                slots[slot] = t
        first_slot = int(round(vis_times[0] / (lab_model.VSYNC_MS * 1000)))
        last_slot = int(round(vis_times[-1] / (lab_model.VSYNC_MS * 1000)))
        refresh_slots = max(0, last_slot - first_slot + 1)
        repeated = max(0, refresh_slots - len(slots))
    # FPS: shown motion-change ticks over the active change-tick span.
    motion_changes = changes[1:] if len(changes) > 1 else changes
    shown_motion = [t for t in shown_ticks if t in set(motion_changes)]
    if motion_changes:
        span_s = (max(motion_changes) - min(motion_changes) + 1) / 60.0
    else:
        span_s = 0.0
    fps = (len(shown_motion) / span_s) if span_s > 0 else 0.0
    if scenario == "long_still":
        fps = 0.0
    # Skipped content ticks.
    skipped_ticks = [t for t in latency_ticks if t not in tick_visible]
    skip_reasons = collections.Counter()
    for rec in res.get("telemetry", []):
        if rec.get("t") == "skip":
            skip_reasons[str(rec.get("reason"))] += int(rec.get("count", 1))
    # Exact time after motion stops.
    stop_created_final = stop_created
    if stop_created_final is None and tick_created:
        stop_created_final = tick_created.get(stop_tick, max(tick_created.values()))
    exact_ms = None
    if exact_since is not None and stop_created_final is not None:
        exact_ms = max(0.0, (exact_since - stop_created_final) / 1000.0)
    # Bytes.
    total_wire = sum(res["wire_bytes_by_kind"].values())
    by_kind = {hex(k): v for k, v in res["wire_bytes_by_kind"].items()}
    run_s = res.get("seconds") or 1.0
    mbps = total_wire * 8.0 / run_s / 1e6
    # Engine CPU.
    cpu = res.get("cpu_seconds")
    cpu_ms_frame = None
    cpu_pct = None
    if cpu is not None:
        denom = max(1, len(shown_ticks))
        cpu_ms_frame = cpu * 1000.0 / denom
        cpu_pct = cpu / run_s * 100.0
    # Telemetry engine breakdown (latest pipeline region/sent samples).
    telem = res.get("telemetry", [])
    eng_stage = collections.defaultdict(list)
    settle_count = 0
    region_counts = collections.Counter()
    link_lines = []
    for rec in telem:
        t = rec.get("t")
        if t == "region":
            why = rec.get("why", "?")
            region_counts[why] += 1
            if why == "settle":
                settle_count += 1
            if "diffUs" in rec:
                eng_stage["region.diff"].append(rec["diffUs"] / 1000.0)
                eng_stage["region.pack"].append(rec.get("packUs", 0) / 1000.0)
                eng_stage["region.comp"].append(rec.get("compUs", 0) / 1000.0)
        elif t == "sent":
            if rec.get("capUs") and rec.get("pts"):
                eng_stage["source_build"].append((rec["capUs"] - rec["pts"]) / 1000.0)
            if rec.get("encStartUs") and rec.get("capUs"):
                eng_stage["cap_to_enc"].append((rec["encStartUs"] - rec["capUs"]) / 1000.0)
            if rec.get("encDoneUs") and rec.get("encStartUs"):
                eng_stage["encode"].append((rec["encDoneUs"] - rec["encStartUs"]) / 1000.0)
            if rec.get("sendDoneUs") and rec.get("sendStartUs"):
                eng_stage["send_write"].append((rec["sendDoneUs"] - rec["sendStartUs"]) / 1000.0)
        elif t == "link":
            link_lines.append(rec)

    def stats(xs):
        if not xs:
            return None
        s = sorted(xs)
        def pct(p):
            idx = min(len(s) - 1, int(round((len(s) - 1) * p)))
            return round(s[idx], 2)
        return {"p50": pct(0.5), "p95": pct(0.95), "p99": pct(0.99),
                "max": round(s[-1], 2), "mean": round(sum(s) / len(s), 2), "n": len(s)}

    def med(xs):
        if not xs:
            return None
        s = sorted(xs)
        return round(s[len(s) // 2], 2)

    result = {
        "scenario": scenario, "link": res["link"], "seed": seed,
        "engine": res["engine"], "seconds": res["seconds"],
        "latency_ms": stats(samples_ms),
        "present_ms": stats([(tick_shown_event[t].get("t_swap") - tick_created[t]) / 1000.0
                             for t in shown_ticks if t in tick_shown_event
                             and tick_shown_event[t].get("t_swap") is not None]),
        "fps": round(fps, 2),
        "frame_interval_ms": stats(intervals_ms),
        "repeated_refreshes": repeated,
        "dropped_refreshes": dropped,
        "refresh_slots": refresh_slots,
        "exact_after_motion_ms": None if exact_ms is None else round(exact_ms, 2),
        "picture_error_pct": round(mae_sum / mae_count / 255.0 * 100.0, 3) if mae_count else None,
        "picture_error_max_pct": round(mae_max_pct, 3) if mae_count else None,
        "mae_samples": mae_count,
        "bytes": total_wire,
        "mbps": round(mbps, 2),
        "bytes_by_kind": by_kind,
        "engine_cpu_ms_per_frame": None if cpu_ms_frame is None else round(cpu_ms_frame, 3),
        "engine_cpu_pct": None if cpu_pct is None else round(cpu_pct, 1),
        "skipped_frames": len(skipped_ticks),
        "skip_reasons": dict(skip_reasons),
        "telemetry_skip_reasons": dict(skip_reasons),
        "errors": errors,
        "error_examples": error_examples,
        "copy_ops": copy_ops,
        "settle_regions": settle_count,
        "region_reasons": dict(region_counts),
        "content_changes": len(changes),
        "shown_changes": len(shown_ticks),
        "stages_ms": {k: med(v) for k, v in stage.items()},
        "eng_stage_ms": {k: {"p50": med(v), "p95": stats(v)["p95"] if v else None, "n": len(v)}
                         for k, v in eng_stage.items()},
        "link_lines": link_lines[-3:],
        "latency_samples_ms": [round(x, 2) for x in samples_ms],
    }
    return result


# ---- Reporting -----------------------------------------------------------------------------

def fmt_val(v, nd=1):
    if v is None:
        return "-"
    if isinstance(v, float):
        return ("%." + str(nd) + "f") % v
    return str(v)


def print_table(results, title=None):
    if title:
        print("\n== %s ==" % title)
    header = ("scenario", "link", "p50", "p95", "p99", "max", "fps", "even p99",
              "rep/drop", "exact", "MAE%", "Mbps", "cpu ms/f", "skip")
    print("| " + " | ".join(header) + " |")
    print("|" + "|".join(["---"] * len(header)) + "|")
    for r in results:
        lat = r["latency_ms"] or {}
        fi = r["frame_interval_ms"] or {}
        skips = r["skipped_frames"]
        reasons = ",".join("%s:%d" % kv for kv in sorted(r["skip_reasons"].items()))
        skip_txt = str(skips) + (" (" + reasons + ")" if reasons else "")
        print("| %s | %s | %s | %s | %s | %s | %s | %s | %d/%d | %s | %s | %s | %s | %s |" % (
            r["scenario"], r["link"], fmt_val(lat.get("p50")), fmt_val(lat.get("p95")),
            fmt_val(lat.get("p99")), fmt_val(lat.get("max")), fmt_val(r["fps"]),
            fmt_val(fi.get("p99")), r["repeated_refreshes"], r["dropped_refreshes"],
            fmt_val(r["exact_after_motion_ms"]), fmt_val(r["picture_error_pct"], 2),
            fmt_val(r["mbps"], 1), fmt_val(r["engine_cpu_ms_per_frame"], 2), skip_txt))


def print_breakdown(results):
    print("\n== Where the time goes (median ms of shown updates) ==")
    print("| scenario | link | engine | link | tablet | decode | compose | swap->vis | source | cap->enc | encode | settle |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        st = r["stages_ms"]
        es = r.get("eng_stage_ms", {})
        def g(key):
            v = es.get(key)
            return "-" if not v else fmt_val(v.get("p50"), 2)
        print("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %d |" % (
            r["scenario"], r["link"], fmt_val(st.get("engine")), fmt_val(st.get("link")),
            fmt_val(st.get("tablet")), fmt_val(st.get("tablet_decode")),
            fmt_val(st.get("tablet_compose")), fmt_val(st.get("swap_to_visible")),
            g("source_build"), g("cap_to_enc"), g("encode"), r["settle_regions"]))


# ---- CLI ------------------------------------------------------------------------------------

def run_suite(engine, scenarios, links, seeds, seconds, capture_fps, out_root=None,
              extra_engine_args=None, progress=True, regions=None):
    results = []
    for seed in seeds:
        for scenario in scenarios:
            for link in links:
                if progress:
                    print("run %s/%s seed %s ..." % (scenario, link, seed), flush=True)
                sim = SimTablet(engine, scenario, link, seed, seconds=seconds,
                                capture_fps=capture_fps, out_root=out_root,
                                extra_engine_args=extra_engine_args, regions=regions)
                run_res = sim.run()
                scored = score_run(run_res)
                results.append(scored)
                if progress:
                    lat = scored["latency_ms"] or {}
                    print("  p50/p95 %s/%s ms, fps %s, exact %s, copies %d, errors %s" % (
                        fmt_val(lat.get("p50")), fmt_val(lat.get("p95")),
                        fmt_val(scored["fps"]), fmt_val(scored["exact_after_motion_ms"]),
                        scored["copy_ops"], scored["errors"]), flush=True)
                    for example in scored["error_examples"]:
                        print("    " + example, flush=True)
                try:
                    shutil.rmtree(run_res["out_dir"], ignore_errors=True)
                except Exception:
                    pass
    return results


def bootstrap_ci(diffs, rng, n=2000):
    if not diffs:
        return (None, None)
    meds = []
    for _ in range(n):
        sample = [diffs[rng.randrange(len(diffs))] for _ in range(len(diffs))]
        sample.sort()
        meds.append(sample[len(sample) // 2])
    meds.sort()
    return meds[int(0.025 * n)], meds[int(0.975 * n)]


def compare_mode(engine_a, engine_b, scenarios, links, seeds, seconds, capture_fps, extra_args):
    pairs = []
    for seed in seeds:
        for scenario in scenarios:
            for link in links:
                order = [(engine_a, 0), (engine_b, 1)]
                if (seed + len(scenario) + len(link)) % 2 == 1:
                    order.reverse()
                got = {}
                for eng, side in order:
                    sim = SimTablet(eng, scenario, link, seed, seconds=seconds,
                                    capture_fps=capture_fps, extra_engine_args=extra_args)
                    rr = sim.run()
                    got[side] = score_run(rr)
                    try:
                        shutil.rmtree(rr["out_dir"], ignore_errors=True)
                    except Exception:
                        pass
                pairs.append((scenario, link, seed, got[0], got[1]))
    print("\n== Compare A vs B (interleaved) ==")
    print("| scenario | link | A p50 | B p50 | delta p50 | A p95 | B p95 | delta p95 | A fps | B fps |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    diffs = collections.defaultdict(list)
    for scenario, link, seed, ra, rb in pairs:
        la = ra["latency_ms"] or {}
        lb = rb["latency_ms"] or {}
        d50 = (lb.get("p50", 0) - la.get("p50", 0)) if la and lb else 0
        d95 = (lb.get("p95", 0) - la.get("p95", 0)) if la and lb else 0
        diffs["p50"].append(d50)
        diffs["p95"].append(d95)
        diffs["fps"].append(rb["fps"] - ra["fps"])
        print("| %s | %s | %s | %s | %+.2f | %s | %s | %+.2f | %s | %s |" % (
            scenario, link, fmt_val(la.get("p50")), fmt_val(lb.get("p50")), d50,
            fmt_val(la.get("p95")), fmt_val(lb.get("p95")), d95,
            fmt_val(ra["fps"]), fmt_val(rb["fps"])))
    rng = random.Random(12345)
    print("\nSummary B - A (negative latency is faster, positive fps is faster):")
    for key in ("p50", "p95", "fps"):
        ds = diffs[key]
        if not ds:
            continue
        ds_sorted = sorted(ds)
        med = ds_sorted[len(ds) // 2]
        lo, hi = bootstrap_ci(ds, rng)
        print("  %s: median %+.2f, 95%% CI [%+.2f, %+.2f], n=%d" % (key, med, lo, hi, len(ds)))


def validate_mode(engine, seconds, capture_fps, extra_args):
    mapping = ["typing", "caret_spinner", "page_scroll", "window_drag", "video_window", "fullvideo"]
    results = run_suite(engine, mapping, ["usb"], [1], seconds, capture_fps,
                        extra_engine_args=extra_args, progress=True)
    by = {r["scenario"]: r for r in results}
    print("\n== Model against measured tablet (night-0607-final, USB 120 Hz, glass display->scan-out) ==")
    print("Measured from docs/benchmarks.md lines 818-825. Model latency is content creation->visible "
          "(includes fake source and modeled capture path, excludes app composite wait).")
    print("| workload | measured p50/p95 | model p50/p95 | delta p50/p95 | measured fps | model fps |")
    print("|---|---|---|---|---|---|")
    for sc in mapping:
        m = lab_model.NIGHT_FINAL_USB.get(sc)
        r = by.get(sc)
        if not m or not r:
            continue
        lat = r["latency_ms"] or {}
        d50 = (lat.get("p50", 0) - m["glass_p50"]) if lat else 0
        d95 = (lat.get("p95", 0) - m["glass_p95"]) if lat else 0
        print("| %s | %.1f/%.1f | %s/%s | %+.1f/%+.1f | %.1f | %s |" % (
            sc, m["glass_p50"], m["glass_p95"], fmt_val(lat.get("p50")),
            fmt_val(lat.get("p95")), d50, d95, m["fps"], fmt_val(r["fps"])))
    print("\nOffsets to read with the table:")
    print("- model content->visible is from the stamped content creation time; measured glass is")
    print("  display time -> scan-out. Missing SCK display->callback (~2-3 ms) and app composite")
    print("  wait (~4-8 ms) differ; model has no real app, and the synthetic scene cadence differs")
    print("  from the device bench workloads. This is a check of stage costs, not a byte-equal replay.")



def _median(xs):
    if not xs:
        return None
    s = sorted(xs)
    return s[len(s) // 2]


def device_run(engine, scenario, seed, seconds, capture_fps, extra_engine_args=None,
               out_root=None, adb_path=None):
    """Drives the real paired tablet with the same scripted engine and prints the same table."""
    adb = adb_path or shutil.which("adb") or "/opt/homebrew/bin/adb"
    if not os.path.exists(adb):
        raise RuntimeError("adb not found")
    trust = subprocess.run([adb, "shell", "dumpsys", "trust"], capture_output=True)
    if b"deviceLocked=1" in trust.stdout:
        print("TABLET LOCKED: stop, no measurement, tell the lead", file=sys.stderr)
        raise SystemExit(3)
    out_dir = tempfile.mkdtemp(prefix="sidetab-device-", dir=out_root)
    state_src = "/tmp/st-tab/Library/Application Support/Sidetab"
    # Short path: an AF_UNIX socket path is limited to ~104 bytes.
    data_dir = "/tmp/st-lab-%d-%d/data" % (os.getpid(), int(time.time() * 1000) % 100000)
    os.makedirs(data_dir, exist_ok=True)
    for name in ("identity.key", "trusted.json", "host.json", "settings.json"):
        src = os.path.join(state_src, name)
        if os.path.exists(src):
            shutil.copyfile(src, os.path.join(data_dir, name))
    saved = {}
    env_set = {
        "SIDETAB_FAKE_SCENARIO": scenario,
        "SIDETAB_FAKE_SEED": str(seed),
        "SIDETAB_CAPTURE_FPS": str(capture_fps),
    }
    if scenario == "real_drag":
        env_set["SIDETAB_LAB_PICTURE"] = drag_picture.build()
    for k, v in env_set.items():
        saved[k] = os.environ.get(k)
        os.environ[k] = v
    saved_home = os.environ.get("HOME")
    os.environ["HOME"] = "/tmp/st-tab"
    try:
        argv = [engine, "--control-stdio", "--fake-source", "--no-bonjour",
                "--port", "7878", "--data-dir", data_dir] + list(extra_engine_args or [])
        proc = stream_check.EngineProcess(argv, out_dir)
        proc.wait_ready()
    finally:
        for k, old in saved.items():
            if old is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old
        if saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved_home
    tele = TelemetryReader(os.path.join(data_dir, "telemetry.sock"))
    tele.start()
    try:
        subprocess.run([adb, "reverse", "tcp:7878", "tcp:7878"], capture_output=True)
        subprocess.run([adb, "shell", "am", "force-stop", "com.andresmarpz.sidetab"],
                       capture_output=True)
        subprocess.run([adb, "shell", "am", "start", "-n",
                        "com.andresmarpz.sidetab/.MainActivity"], capture_output=True)
        start = time.time()
        hello_seen = False
        while time.time() - start < 12.0:
            for line in tele.snapshot():
                if line.get("t") == "hello":
                    hello_seen = True
                    break
            if hello_seen:
                break
            time.sleep(0.05)
        if not hello_seen:
            raise RuntimeError("real tablet did not connect/telemetry not active")
        run_start = time.time()
        cpu_start = read_cpu_seconds(proc.proc.pid)
        time.sleep(max(0.2, seconds))
        logcat_txt = ""
        if out_root:
            logcat_txt = subprocess.run([adb, "logcat", "-d"], capture_output=True).stdout.decode("utf-8", "replace")
        png = subprocess.run([adb, "exec-out", "screencap", "-p"], capture_output=True).stdout
        shot = None
        if png[:8] == b"\x89PNG\r\n\x1a\n":
            try:
                shot = Image.open(io.BytesIO(png)).convert("RGB")
            except Exception:
                shot = None
        cpu_end = read_cpu_seconds(proc.proc.pid)
        subprocess.run([adb, "shell", "am", "force-stop", "com.andresmarpz.sidetab"],
                       capture_output=True)
        try:
            proc.quit()
        except Exception:
            pass
        try:
            proc.close_files()
        except Exception:
            pass
        tele.stop.set()
        tele.thread.join(timeout=0.5)
        subprocess.run([adb, "reverse", "--remove", "tcp:7878"], capture_output=True)
        lines = tele.snapshot()
        if out_root:
            try:
                with open(os.path.join(out_dir, "telemetry.jsonl"), "w", encoding="utf-8") as handle:
                    for rec in lines:
                        handle.write(json.dumps(rec, separators=(",", ":")) + "\n")
                with open(os.path.join(out_dir, "logcat.txt"), "w", encoding="utf-8") as handle:
                    handle.write(logcat_txt)
            except OSError:
                pass
        recs = []
        for rec in lines:
            obj = dict(rec)
            recs.append(obj)
        syncs = [r for r in recs if r.get("t") == "sync"]
        offsets = []
        rtts = []
        for r in syncs:
            if r.get("hostSendUs") and r.get("hostRecvUs") and r.get("tabletUs") is not None:
                off = r["tabletUs"] - (r["hostSendUs"] + r["hostRecvUs"]) / 2.0
                offsets.append((r.get("rttUs", 0), off))
        if offsets:
            rtts = sorted(x[0] for x in offsets)
            cut = rtts[max(0, len(rtts) // 4)]
            good = [o for rtt, o in offsets if rtt <= cut]
            clock_offset = _median(good) or _median([o for _, o in offsets])
        else:
            clock_offset = 0.0
        sent = {}
        sent_list = []
        for r in recs:
            if r.get("t") == "sent" and r.get("pts") is not None:
                src = dict(r)
                src["_kind"] = "sent"
                sent[(r.get("rep", "?"), r["pts"])] = src
                sent_list.append(src)
        pres = {}
        for r in recs:
            if r.get("t") == "pres" and r.get("pts") is not None:
                flags = int(r.get("flags", 0))
                if flags & 0x04:
                    continue
                if r.get("pts") not in pres:
                    pres[r["pts"]] = r
        region_why = {}
        for r in recs:
            if r.get("t") == "region" and r.get("pts") is not None:
                region_why[(r.get("why"), r["pts"])] = r
        by_pts_region_why = {}
        for r in recs:
            if r.get("t") == "region" and r.get("pts") is not None:
                by_pts_region_why[r["pts"]] = r.get("why", "")
        # Content messages: scaled frames (rep s*) and capture/refresh regions (rep r).
        frames = []
        for r in sent_list:
            rep = r.get("rep", "n")
            pts = r.get("pts")
            why = by_pts_region_why.get(pts)
            if rep == "r":
                if why == "settle":
                    continue
            if pts not in pres:
                continue
            p = pres[pts]
            if p.get("tabPresentUs") is None:
                continue
            host_present = (p["tabPresentUs"] - clock_offset) / 1.0
            # tablet clock microseconds; convert to host microseconds (both us).
            lat_ms = (host_present - pts) / 1000.0
            if lat_ms < -5.0 or lat_ms > 5000.0:
                continue
            frames.append({"pts": pts, "rep": rep, "lat": lat_ms,
                           "present": host_present,
                           "decode_us": p.get("decodeUs", 0),
                           "hold_us": p.get("presentHoldUs", 0),
                           "bytes": r.get("bytes", 0),
                           "wireBytes": r.get("wireBytes", 0),
                           "key": bool(r.get("key")),
                           "why": why or ""})
        frames.sort(key=lambda f: f["pts"])
        motion_frames = frames[1:] if len(frames) > 1 and scenario != "long_still" else frames
        lats = [f["lat"] for f in motion_frames]
        def st(xs):
            if not xs:
                return None
            xs = sorted(xs)
            def p(q):
                return round(xs[min(len(xs) - 1, int(round((len(xs) - 1) * q)))], 2)
            return {"p50": p(0.5), "p95": p(0.95), "p99": p(0.99),
                    "max": round(xs[-1], 2), "mean": round(sum(xs) / len(xs), 2), "n": len(xs)}
        presents = sorted(f["present"] for f in motion_frames)
        intervals = [(presents[i + 1] - presents[i]) / 1000.0 for i in range(len(presents) - 1)]
        # Dropped/repeated refresh on the 120 Hz grid.
        slots = {}
        dropped = 0
        for t in presents:
            slot = int(round(t / (lab_model.VSYNC_MS * 1000)))
            if slot in slots:
                dropped += 1
            else:
                slots[slot] = t
        if presents:
            first_slot = int(round(presents[0] / (lab_model.VSYNC_MS * 1000)))
            last_slot = int(round(presents[-1] / (lab_model.VSYNC_MS * 1000)))
            refresh_slots = max(0, last_slot - first_slot + 1)
            repeated = max(0, refresh_slots - len(slots))
        else:
            refresh_slots = repeated = 0
        if len(motion_frames) > 1 and scenario != "long_still":
            span_s = max(0.001, (motion_frames[-1]["pts"] - motion_frames[0]["pts"]) / 1e6)
            fps = (len(motion_frames) - 1) / span_s if len(motion_frames) > 2 else len(motion_frames) / span_s
        else:
            fps = 0.0
        # Exact time after motion stops, from the last lossless region presented.
        final_created = max((f["pts"] for f in frames), default=None)
        last_lossless_present = None
        for r in recs:
            if r.get("t") != "region" or r.get("pts") is None:
                continue
            pts = r["pts"]
            why = r.get("why", "")
            if why not in ("capture", "refresh", "settle"):
                continue
            p = pres.get(pts)
            if p and p.get("tabPresentUs") is not None:
                host_present = p["tabPresentUs"] - clock_offset
                if why in ("capture", "refresh"):
                    # capture region pts is content creation; settle pts is send time.
                    last_lossless_present = max(last_lossless_present or 0, host_present)
                elif final_created is not None and pts >= final_created:
                    last_lossless_present = max(last_lossless_present or 0, host_present)
        exact_ms = None
        if final_created is not None:
            if last_lossless_present is not None and last_lossless_present >= final_created:
                exact_ms = (last_lossless_present - final_created) / 1000.0
            elif lats:
                # all-lossless workload: exact when its last content frame is presented
                exact_ms = lats[-1]
        # Screenshot against final true picture.
        mae_pct = None
        bad_blocks_pct = None
        if shot is not None:
            sid = lab_scene.SCENARIOS[scenario]
            stop_tick = lab_scene.scenario_stop_tick(sid)
            ref = lab_scene.Scene(FULL_W, FULL_H, sid, seed)
            for t in range(stop_tick + 1):
                ref.step(t)
            if shot.size == (FULL_W, FULL_H):
                # Ignore the timestamp bar row (metadata, not picture content).
                diff = ImageChops.difference(shot.crop((0, 64, FULL_W, FULL_H)),
                                             ref.img.crop((0, 64, FULL_W, FULL_H)))
                stat = ImageStat.Stat(diff)
                mae_pct = round(sum(stat.mean) / 3.0 / 255.0 * 100.0, 3)
                # bad block percentage (any channel > 16)
                px = diff.load()
                bad = 0
                total = 0
                for br in range(1, (FULL_H + 63) // 64):
                    for bc in range((FULL_W + 63) // 64):
                        total += 1
                        worst = 0
                        for yy in range(br * 64, min(FULL_H, br * 64 + 64), 8):
                            for xx in range(bc * 64, min(FULL_W, bc * 64 + 64), 8):
                                r, g, b = px[xx, yy - 64]
                                worst = max(worst, r, g, b)
                                if worst > 16:
                                    break
                            if worst > 16:
                                break
                        if worst > 16:
                            bad += 1
                bad_blocks_pct = round(bad * 100.0 / max(1, total), 2)
            else:
                # Rotate/screenshot dimensions may differ by chrome; report size mismatch.
                bad_blocks_pct = None
        skip_reasons = collections.Counter()
        for r in recs:
            if r.get("t") == "skip":
                skip_reasons[str(r.get("reason"))] += int(r.get("count", 1))
        bytes_total = sum(f["wireBytes"] for f in frames)
        for r in recs:
            if r.get("t") == "still":
                bytes_total += int(r.get("wireBytes", 0))
        cpu_s = None
        if cpu_end is not None and cpu_start is not None:
            cpu_s = max(0.0, cpu_end - cpu_start)
        cpu_ms_frame = None
        cpu_pct = None
        if cpu_s is not None:
            cpu_pct = round(cpu_s / max(0.1, seconds) * 100.0, 1)
            if frames:
                cpu_ms_frame = round(cpu_s * 1000.0 / len(frames), 3)
        result = {
            "scenario": scenario, "link": "usb-device", "seed": seed, "engine": engine,
            "seconds": seconds, "latency_ms": st(lats), "fps": round(fps, 2),
            "frame_interval_ms": st(intervals), "repeated_refreshes": repeated,
            "dropped_refreshes": dropped, "refresh_slots": refresh_slots,
            "exact_after_motion_ms": None if exact_ms is None else round(exact_ms, 2),
            "picture_error_pct": mae_pct, "bad_blocks_pct": bad_blocks_pct,
            "bytes": bytes_total, "mbps": round(bytes_total * 8.0 / max(0.1, seconds) / 1e6, 2),
            "bytes_by_kind": {}, "engine_cpu_ms_per_frame": cpu_ms_frame,
            "engine_cpu_pct": cpu_pct, "skipped_frames": sum(skip_reasons.values()),
            "skip_reasons": dict(skip_reasons), "errors": {"device": True},
            "error_examples": [], "settle_regions": 0, "region_reasons": {},
            "content_changes": len(frames), "shown_changes": len(frames),
            "stages_ms": {}, "eng_stage_ms": {}, "link_lines": [],
            "present_ms": st(lats),
            "latency_samples_ms": [round(x, 2) for x in lats],
            "device": True, "screenshot": png is not None,
        }
        return result
    finally:
        try:
            proc.stop()
        except Exception:
            pass
        try:
            subprocess.run([adb, "reverse", "--remove", "tcp:7878"], capture_output=True)
        except Exception:
            pass
        if not out_root:
            try:
                shutil.rmtree(out_dir, ignore_errors=True)
            except Exception:
                pass


def parse_int_list(text):
    return [int(x) for x in text.split(",") if x.strip()]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--engine", required=True)
    ap.add_argument("--compare", default=None, help="second engine build for interleaved A/B")
    ap.add_argument("--scenario", default="all", help="comma list or all")
    ap.add_argument("--links", default="usb,wifi,badwifi", help="comma list of usb,wifi,badwifi")
    ap.add_argument("--seeds", default="1")
    ap.add_argument("--seconds", type=float, default=3.4)
    ap.add_argument("--capture-fps", type=int, default=60)
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--device", action="store_true", help="run one scenario on the real tablet (hold both locks)")
    ap.add_argument("--device-all", action="store_true", help="run all scenarios on the real tablet under per-run locks")
    ap.add_argument("--adb", default=None)
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--keep-out", default=None)
    ap.add_argument("--regions", choices=("on", "off"), default=None,
                    help="set the engine's regions setting (off by default on Windows)")
    ap.add_argument("--require-copies", action="store_true", help="fail when a run sends no COPY op")
    ap.add_argument("engine_args", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    extra = list(args.engine_args)
    if extra and extra[0] == "--":
        extra = extra[1:]
    scenarios = SCENARIOS if args.scenario == "all" else [s.strip() for s in args.scenario.split(",") if s.strip()]
    links = [x.strip() for x in args.links.split(",") if x.strip()]
    for sc in scenarios:
        if sc not in lab_scene.SCENARIOS:
            ap.error("unknown scenario %s" % sc)
    for ln in links:
        if ln not in lab_model.LINKS:
            ap.error("unknown link %s" % ln)
    seeds = parse_int_list(args.seeds)
    if args.device_all:
        root = tempfile.mkdtemp(prefix="sidetab-devall-", dir=args.keep_out)
        tmp = tempfile.gettempdir()
        lock1 = os.path.join(tmp, "opencode", "tablet.lock")
        lock2 = os.path.join(tmp, "opencode", "quiet.lock")
        got = []
        for sc in scenarios:
            out_json = os.path.join(root, sc + ".json")
            cmd = [sys.executable, os.path.abspath(__file__), "--engine", args.engine,
                   "--device", "--scenario", sc, "--seconds", str(args.seconds),
                   "--capture-fps", str(args.capture_fps), "--json-out", out_json]
            if args.adb:
                cmd += ["--adb", args.adb]
            cmd += ["--"] + extra
            wrapped = ["lockf", "-k", lock1, "lockf", "-k", lock2] + cmd
            print("device run %s ..." % sc, flush=True)
            rc = subprocess.run(wrapped).returncode
            if rc == 3:
                print("TABLET LOCKED: stop, no measurement, tell the lead", flush=True)
                return 3
            if rc == 0 and os.path.exists(out_json):
                with open(out_json, "r", encoding="utf-8") as handle:
                    got.extend(json.load(handle))
        print_table(got, "Real tablet (content -> present/swap, same scripted content/engine)")
        return 0
    if args.device:
        if len(scenarios) != 1:
            ap.error("--device runs one scenario per locked run; pass --scenario NAME")
        r = device_run(args.engine, scenarios[0], seeds[0], args.seconds, args.capture_fps,
                       extra, out_root=args.keep_out, adb_path=args.adb)
        print_table([r])
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as handle:
                json.dump([r], handle, indent=2)
                handle.write("\n")
        return 0
    if args.validate:
        validate_mode(args.engine, args.seconds, args.capture_fps, extra)
        return 0
    if args.compare:
        compare_mode(args.engine, args.compare, scenarios, links, seeds,
                     args.seconds, args.capture_fps, extra)
        return 0
    results = run_suite(args.engine, scenarios, links, seeds, args.seconds,
                        args.capture_fps, out_root=args.keep_out, extra_engine_args=extra,
                        regions=None if args.regions is None else args.regions == "on")
    print_table(results)
    print_breakdown(results)
    bad = [r for r in results if any(v for k, v in r["errors"].items() if k != "device")]
    if bad:
        print("ERRORS: %d run(s) had verification errors: %s" % (
            len(bad), ", ".join("%s/%s %s" % (r["scenario"], r["link"], r["errors"]) for r in bad)))
    idle = [r for r in results if args.require_copies and not r["copy_ops"]]
    if idle:
        print("ERRORS: no COPY op in %s" % ", ".join("%s/%s" % (r["scenario"], r["link"]) for r in idle))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(results, handle, indent=2)
            handle.write("\n")
    return 1 if bad or idle else 0


if __name__ == "__main__":
    sys.exit(main())
