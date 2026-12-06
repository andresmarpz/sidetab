#!/usr/bin/env python3
"""Sidetab flight recorder viewer and CLI."""

import argparse
import bisect
import collections
import csv
import datetime
import glob
import html
import json
import os
import re
import socket
import statistics
import subprocess
import sys

RECORD_DIR = os.path.expanduser("~/Library/Logs/Sidetab/flight")
SOCKET_PATH = os.path.expanduser("~/Library/Application Support/Sidetab/telemetry.sock")

STAGES = ("capLag", "queue", "cut", "scale", "encode", "send", "wire",
          "recvSpan", "inputWait", "decode", "composite", "e2e", "glass")
REPS = ("n", "s0", "s1", "s2", "r")
VIEW_STAGES = ("capLag", "queue", "cut+scale", "encode", "send",
               "wire", "decode", "composite", "tablet wait")
REP_COLORS = ("#31a354", "#3182bd", "#e6a817", "#d62728", "#17becf")
STAGE_COLORS = ("#9ecae1", "#6baed6", "#fdae6b", "#fd8d3c", "#e6550d",
                "#756bb1", "#31a354", "#a1d99b", "#969696")
REASON_COLORS = ("#cf222e", "#e6a817", "#6baed6", "#8250df", "#6e7781")

DEFAULT_SPAN_MS = 10 * 60 * 1000
WINDOW_PAD_US = 2_000_000
SYNC_PAD_US = 120_000_000
DIRTY_LIMIT = 30000

KEEP_TYPES = ("hello", "app", "dec", "sync", "ping", "skip", "drop",
              "keyframe", "still", "switch", "cur", "touch", "region", "link", "rate", "cap")

STAGE_INDEX = {name: index for index, name in enumerate(STAGES)}

Dec = collections.namedtuple(
    "Dec", "tsUs capUs scPtsUs nRects area bb full unk p a cls rep pN pS")

META_RE = re.compile(r'"t"\s*:\s*"(clock|mark|hello|rec)"')


class FlightError(Exception):
    pass


def now_ms():
    return int(datetime.datetime.now().timestamp() * 1000)


def loads(line):
    try:
        return json.loads(line)
    except ValueError:
        return None


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def percentile_sorted(ordered, q):
    if not ordered:
        return None
    return ordered[max(0, min(len(ordered) - 1, int(round((len(ordered) - 1) * q))))]


def stats(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    return {"n": len(vals), "p50": percentile_sorted(vals, 0.5),
            "p95": percentile_sorted(vals, 0.95), "max": vals[-1]}


def fmt(value, digits=1):
    return "-" if value is None else "%.*f" % (digits, value)


def fmt_time(ms):
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def fmt_clock(ms):
    if ms is None:
        return "-"
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%H:%M:%S.%f")[:-3]


def fmt_stamp(ms):
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y%m%d-%H%M%S")


def fmt_span(ms):
    seconds = int(round(ms / 1000))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return "%dh %dm" % (hours, minutes)
    if minutes:
        return "%dm %ds" % (minutes, seconds)
    return "%ds" % seconds


def human_size(count):
    for limit, unit in ((1 << 30, "G"), (1 << 20, "M"), (1 << 10, "K")):
        if count >= limit:
            return "%.1f%s" % (count / limit, unit)
    return "%d B" % count


DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)([smh])$")


def parse_duration(text):
    match = DURATION_RE.match(str(text).strip().lower())
    if not match:
        raise argparse.ArgumentTypeError("expected a duration like 30s, 5m or 1h")
    scale = {"s": 1000, "m": 60000, "h": 3600000}[match.group(2)]
    return int(round(float(match.group(1)) * scale))


WALL_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%H:%M:%S", "%H:%M")


def parse_wall_clock(text, base):
    text = str(text).strip()
    for pattern in WALL_FORMATS:
        try:
            moment = datetime.datetime.strptime(text, pattern)
        except ValueError:
            continue
        if pattern.startswith("%Y"):
            return int(moment.timestamp() * 1000)
        return int(moment.replace(year=base.year, month=base.month,
                                  day=base.day).timestamp() * 1000)
    raise argparse.ArgumentTypeError("expected HH:MM[:SS] or YYYY-MM-DD HH:MM[:SS]")


def name_time_ms(path):
    match = re.search(r"flight-(\d{8})-(\d{6})", os.path.basename(path))
    if not match:
        return None
    try:
        moment = datetime.datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return int(moment.timestamp() * 1000)


def read_tail(path, size):
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        length = handle.tell()
        handle.seek(max(0, length - size))
        return handle.read().decode("utf-8", "replace")


class ClockMap:
    def __init__(self, anchors):
        self.anchors = sorted(set(anchors))
        self.hosts = [a[0] for a in self.anchors]

    def __bool__(self):
        return bool(self.anchors)

    def _nearest_host(self, host_us):
        index = bisect.bisect_left(self.hosts, host_us)
        if index == 0:
            return 0
        if index == len(self.hosts):
            return index - 1
        return index if self.hosts[index] - host_us < host_us - self.hosts[index - 1] else index - 1

    def _nearest_wall(self, wall_ms):
        index = bisect.bisect_left([a[1] for a in self.anchors], wall_ms)
        if index == 0:
            return 0
        if index == len(self.anchors):
            return index - 1
        return index if self.anchors[index][1] - wall_ms < wall_ms - self.anchors[index - 1][1] else index - 1

    def wall_ms(self, host_us):
        if not self.anchors or host_us is None:
            return None
        host, wall = self.anchors[self._nearest_host(host_us)]
        return wall + (host_us - host) / 1000.0

    def host_us(self, wall_ms):
        if not self.anchors or wall_ms is None:
            return None
        host, wall = self.anchors[self._nearest_wall(wall_ms)]
        return host + (wall_ms - wall) * 1000.0


class TabletMap:
    BUCKET_US = 30_000_000

    def __init__(self, syncs):
        self.samples = []
        for sync in syncs:
            send = sync.get("hostSendUs")
            recv = sync.get("hostRecvUs")
            tablet = sync.get("tabletUs")
            rtt = sync.get("rttUs")
            if not all(is_number(v) for v in (send, recv, tablet, rtt)):
                continue
            middle = (send + recv) / 2.0
            self.samples.append((middle, tablet - middle, rtt))
        self.samples.sort()
        self.mids = [s[0] for s in self.samples]
        self._cache = {}

    def _window(self, bucket):
        low = bucket * self.BUCKET_US - self.BUCKET_US
        high = bucket * self.BUCKET_US + 2 * self.BUCKET_US
        return self.samples[bisect.bisect_left(self.mids, low):bisect.bisect_left(self.mids, high)]

    def offset(self, host_us):
        if not self.samples:
            return None
        bucket = int(host_us // self.BUCKET_US)
        if bucket in self._cache:
            return self._cache[bucket]
        window = self._window(bucket)
        if not window:
            index = min(len(self.mids) - 1, bisect.bisect_left(self.mids, host_us))
            candidates = [index] + ([index - 1] if index else [])
            nearest = min(candidates, key=lambda i: abs(self.mids[i] - host_us))
            window = self._window(int(self.mids[nearest] // self.BUCKET_US))
        rtts = sorted(w[2] for w in window)
        limit = rtts[max(0, int(len(rtts) * 0.25) - 1)]
        offsets = [w[1] for w in window if w[2] <= limit]
        offset = statistics.median(offsets)
        self._cache[bucket] = offset
        return offset

    def to_host(self, tablet_us, host_us):
        offset = self.offset(host_us)
        return None if offset is None else tablet_us - offset


def folder_files():
    if not os.path.isdir(RECORD_DIR):
        return []
    return sorted(glob.glob(os.path.join(RECORD_DIR, "flight-*.jsonl")))


def expand_files(patterns):
    paths = []
    for pattern in patterns:
        target = os.path.expanduser(pattern)
        if os.path.isdir(target):
            found = sorted(glob.glob(os.path.join(target, "flight-*.jsonl")))
        else:
            found = sorted(glob.glob(target))
        for path in found:
            if path not in paths:
                paths.append(path)
    return paths


def overlapping_files(paths, start_ms, end_ms):
    result = []
    for path in paths:
        try:
            mtime = int(os.path.getmtime(path) * 1000)
        except OSError:
            continue
        name_start = name_time_ms(path)
        if name_start is not None and name_start > end_ms:
            continue
        if mtime < start_ms:
            continue
        result.append(path)
    return result


def max_us_in_tail(path):
    best = None
    for match in re.finditer(r'"(\w*Us|pts)"\s*:\s*(\d+)', read_tail(path, 16384)):
        if match.group(1).startswith("tab") or match.group(1) == "rttUs":
            continue
        value = int(match.group(2))
        if best is None or value > best:
            best = value
    return best


def wall_from_line(line):
    if '"wallMs"' not in line:
        return None
    obj = loads(line)
    if obj is None or not is_number(obj.get("wallMs")):
        return None
    return obj["wallMs"]


def scan_file(path):
    anchors, marks, walls = [], [], []
    hello = None
    saw_clock = False
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return {"anchors": anchors, "marks": marks, "hello": hello,
                "walls": walls, "peak": None}
    with handle:
        for line in handle:
            matched = META_RE.search(line)
            if matched is None:
                continue
            kind = matched.group(1)
            obj = loads(line)
            if obj is None:
                continue
            if kind == "clock" and is_number(obj.get("tsUs")) and is_number(obj.get("wallMs")):
                anchors.append((obj["tsUs"], obj["wallMs"]))
                walls.append(obj["wallMs"])
                saw_clock = True
            elif kind == "mark" and is_number(obj.get("wallMs")):
                marks.append(obj)
                walls.append(obj["wallMs"])
            elif kind == "hello":
                if hello is None or (obj.get("tsUs") or 0) >= (hello.get("tsUs") or 0):
                    hello = obj
            elif kind == "rec" and is_number(obj.get("wallMs")):
                walls.append(obj["wallMs"])
    peak = max_us_in_tail(path)
    if not saw_clock and peak is not None:
        try:
            mtime = int(os.path.getmtime(path) * 1000)
        except OSError:
            mtime = now_ms()
        anchors.append((peak, mtime))
        walls.append(mtime)
    return {"anchors": anchors, "marks": marks, "hello": hello,
            "walls": walls, "peak": peak}


def scan_inputs(paths):
    anchors, marks, walls, peaks = [], [], [], []
    hello = None
    for path in paths:
        found = scan_file(path)
        anchors.extend(found["anchors"])
        marks.extend(found["marks"])
        walls.extend(found["walls"])
        if found["peak"] is not None:
            peaks.append(found["peak"])
        if found["hello"] and (hello is None or
                               (found["hello"].get("tsUs") or 0) >= (hello.get("tsUs") or 0)):
            hello = found["hello"]
    clock = ClockMap(anchors)
    for peak in peaks:
        wall = clock.wall_ms(peak)
        if wall is not None:
            walls.append(wall)
    return {
        "clock": clock,
        "marks": marks,
        "hello": hello,
        "start": min(walls) if walls else None,
        "end": max(walls) if walls else None,
    }


def event_host_time(obj, kind):
    if kind == "sync":
        send, recv = obj.get("hostSendUs"), obj.get("hostRecvUs")
        return (send + recv) / 2.0 if is_number(send) and is_number(recv) else None
    if kind == "cap":
        return obj.get("ptsUs")
    if kind in ("sent", "pres", "region"):
        return obj.get("pts")
    return obj.get("tsUs")


def _ms(microseconds):
    if microseconds is None:
        return None
    if microseconds < -2000 or microseconds > 5_000_000:
        return None
    return round(microseconds / 1000.0, 2)


def _ms_delta(end, start):
    if not is_number(end) or not is_number(start):
        return None
    return _ms(end - start)


def frame_stage(frame, name):
    return frame.st[STAGE_INDEX[name]]


class Frame:
    __slots__ = (
        "pts", "host", "capUs", "wall", "rep", "bytes", "blBytes",
        "key", "presented", "front", "capDispUs", "capCbUs", "decTsUs", "decCapUs",
        "scaleUs", "cutDoneUs", "encStartUs", "encDoneUs", "sendStartUs",
        "sendDoneUs", "tabRecvFirstUs", "tabPresentUs", "recvSpanUs",
        "inputWaitUs", "decodeUs", "presentHoldUs", "st")

    def __init__(self, sent, cap, dec, clock):
        self.pts = sent.get("pts")
        self.capUs = sent.get("capUs")
        self.host = self.capUs if is_number(self.capUs) else self.pts
        self.wall = clock.wall_ms(self.host)
        self.rep = sent.get("rep") or "n"
        self.bytes = sent.get("bytes")
        self.blBytes = sent.get("blBytes") or 0
        self.key = bool(sent.get("key"))
        self.presented = False
        self.front = False
        self.capDispUs = cap.get("dispUs") if cap else None
        self.capCbUs = cap.get("cbUs") if cap else None
        self.decTsUs = dec.tsUs if dec else None
        self.decCapUs = dec.capUs if dec else None
        self.scaleUs = sent.get("scaleUs")
        self.cutDoneUs = sent.get("cutDoneUs")
        self.encStartUs = sent.get("encStartUs")
        self.encDoneUs = sent.get("encDoneUs")
        self.sendStartUs = sent.get("sendStartUs")
        self.sendDoneUs = sent.get("sendDoneUs")
        self.tabRecvFirstUs = None
        self.tabPresentUs = None
        self.recvSpanUs = None
        self.inputWaitUs = None
        self.decodeUs = None
        self.presentHoldUs = None
        self.st = None

    def attach(self, report):
        if self.presented:
            return
        self.presented = True
        # PRESENTED flags bit 7: a front-buffer copy showed this frame (spec 02 §2).
        flags = report.get("flags")
        self.front = bool(is_number(flags) and int(flags) & 0x80)
        self.tabRecvFirstUs = report.get("tabRecvFirstUs")
        self.tabPresentUs = report.get("tabPresentUs")
        self.recvSpanUs = report.get("recvSpanUs")
        self.inputWaitUs = report.get("inputWaitUs")
        self.decodeUs = report.get("decodeUs")
        self.presentHoldUs = report.get("presentHoldUs")


def _tablet_stage(tablet, frame, field, reference_us):
    value = getattr(frame, field)
    if not is_number(reference_us) or not is_number(value):
        return None
    host = tablet.to_host(value, frame.host)
    return None if host is None else _ms(host - reference_us)


def finalize_frames(frames, tablet):
    for frame in frames:
        scaled = frame.rep.startswith("s")
        frame.st = (
            _ms_delta(frame.capCbUs, frame.capDispUs),
            _ms_delta(frame.decTsUs, frame.decCapUs),
            0.0 if scaled else _ms_delta(frame.cutDoneUs, frame.encStartUs),
            _ms(frame.scaleUs) if scaled else None,
            _ms_delta(frame.encDoneUs, frame.cutDoneUs),
            _ms_delta(frame.sendDoneUs, frame.encDoneUs),
            _tablet_stage(tablet, frame, "tabRecvFirstUs", frame.sendStartUs),
            _ms(frame.recvSpanUs),
            _ms(frame.inputWaitUs),
            _ms(frame.decodeUs),
            _ms(frame.presentHoldUs),
            _tablet_stage(tablet, frame, "tabPresentUs", frame.capUs),
            _tablet_stage(tablet, frame, "tabPresentUs", frame.capDispUs),
        )


def read_data(paths, clock, host_lo, host_hi):
    events = {kind: [] for kind in KEEP_TYPES}
    frames = []
    caps, decs, pending = {}, {}, {}
    last_prune = host_lo
    for path in paths:
        try:
            handle = open(path, "r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                line = line.rstrip("\n")
                if not line or line[0] != "{":
                    continue
                obj = loads(line)
                if obj is None:
                    continue
                kind = obj.get("t")
                if kind in ("hello", "app"):
                    events[kind].append(obj)
                    continue
                if kind not in ("cap", "sent", "pres", "sync") and kind not in events:
                    continue
                host = event_host_time(obj, kind)
                if host is None:
                    continue
                if kind == "sync":
                    if not host_lo - SYNC_PAD_US <= host <= host_hi + SYNC_PAD_US:
                        continue
                elif not host_lo <= host <= host_hi:
                    continue
                if kind == "cap":
                    events["cap"].append(obj)
                    if is_number(obj.get("ptsUs")):
                        caps[obj["ptsUs"]] = obj
                elif kind == "dec":
                    dec = Dec(*(obj.get(name) for name in Dec._fields))
                    events["dec"].append(dec)
                    if is_number(dec.scPtsUs):
                        decs[dec.scPtsUs] = dec
                elif kind == "sent":
                    if not is_number(obj.get("pts")):
                        continue
                    key = obj.get("scPtsUs")
                    frame = Frame(obj, caps.pop(key, None), decs.pop(key, None), clock)
                    if frame.wall is None:
                        continue
                    frames.append(frame)
                    pending[frame.pts] = frame
                elif kind == "pres":
                    frame = pending.pop(obj.get("pts"), None)
                    if frame is not None:
                        frame.attach(obj)
                else:
                    events[kind].append(obj)
                if host > last_prune + 30_000_000:
                    last_prune = host
                    cutoff = host - 30_000_000
                    caps = {k: v for k, v in caps.items() if (v.get("ptsUs") or 0) >= cutoff}
                    decs = {k: v for k, v in decs.items() if (v.tsUs or 0) >= cutoff}
                    if len(pending) > 4096:
                        pending = {k: v for k, v in pending.items() if v.host >= cutoff}
    finalize_frames(frames, TabletMap(events["sync"]))
    frames.sort(key=lambda f: f.wall)
    return events, frames


def has_between(ordered, low, high):
    index = bisect.bisect_left(ordered, low)
    return index < len(ordered) and ordered[index] <= high


def classify_switches(events):
    decs = sorted((d for d in events["dec"] if is_number(d.tsUs)), key=lambda d: d.tsUs)
    dec_ts = [d.tsUs for d in decs]
    cur_ts = sorted(c["tsUs"] for c in events["cur"] if is_number(c.get("tsUs")))
    touch_ts = sorted(t["tsUs"] for t in events["touch"] if is_number(t.get("tsUs")))
    result = []
    for switch in sorted((s for s in events["switch"] if is_number(s.get("tsUs"))),
                         key=lambda s: s["tsUs"]):
        moment = switch["tsUs"]
        touch_near = has_between(touch_ts, moment - 500_000, moment + 500_000)
        cur_wide = has_between(cur_ts, moment - 500_000, moment + 500_000)
        cur_near = has_between(cur_ts, moment - 300_000, moment + 300_000)
        prior = bisect.bisect_left(dec_ts, moment) - bisect.bisect_left(dec_ts, moment - 500_000)
        if not touch_near and not cur_wide and prior <= 3:
            kind = "still"
        elif cur_near and not touch_near:
            kind = "cursor-only"
        elif touch_near:
            kind = "touch"
        else:
            kind = "content"
        index = bisect.bisect_left(dec_ts, moment)
        result.append({
            "tsUs": moment,
            "from": switch.get("from"),
            "to": switch.get("to"),
            "reason": switch.get("reason"),
            "cls": kind,
            "dec": decs[index - 1] if index else None,
        })
    return result


def resolve_range(args, meta):
    data_start, data_end = meta["start"], meta["end"]
    base = datetime.datetime.fromtimestamp((data_end if data_end is not None else now_ms()) / 1000)
    if args.mark:
        needle = args.mark.lower()
        hits = [m for m in meta["marks"] if needle in str(m.get("text") or "").lower()]
        if not hits:
            raise FlightError("no mark containing %r" % args.mark)
        center = max(hits, key=lambda m: m.get("wallMs") or 0)["wallMs"]
        half = (args.window or 60000) / 2.0
        return int(center - half), int(center + half)
    if args.around:
        center = parse_wall_clock(args.around, base)
        half = (args.window or 60000) / 2.0
        return int(center - half), int(center + half)
    if args.last:
        end = data_end if data_end is not None else now_ms()
        return int(end - args.last), int(end)
    start = parse_wall_clock(args.from_, base) if args.from_ else None
    end = parse_wall_clock(args.to, base) if args.to else None
    if start is None and end is None:
        if data_end is None:
            raise FlightError("no recordings found")
        end = data_end
        start = end - DEFAULT_SPAN_MS
    elif start is None:
        start = end - DEFAULT_SPAN_MS
    elif end is None:
        end = data_end if data_end is not None and data_end > start else start + DEFAULT_SPAN_MS
    if end < start:
        end += 86_400_000
    if end <= start:
        end = start + 1000
    return int(start), int(end)


def latest(items):
    if not items:
        return None
    return max(items, key=lambda item: item.get("tsUs") or 0)


def load_recording(args):
    if args.file:
        candidates = expand_files(args.file)
        if not candidates:
            raise FlightError("no files match %s" % ", ".join(args.file))
    else:
        candidates = folder_files()
        if not candidates:
            raise FlightError("no recordings in %s" % RECORD_DIR)
    meta = scan_inputs(candidates)
    if meta["end"] is None or not meta["clock"]:
        raise FlightError("the recordings have no clock or wall time")
    start_ms, end_ms = resolve_range(args, meta)
    paths = candidates if args.file else overlapping_files(candidates, start_ms, end_ms)
    clock = meta["clock"]
    host_lo = clock.host_us(start_ms) - WINDOW_PAD_US
    host_hi = clock.host_us(end_ms) + WINDOW_PAD_US
    events, frames = read_data(paths, clock, host_lo, host_hi)
    frames = [f for f in frames if start_ms <= f.wall <= end_ms]
    return {
        "files": paths,
        "start": start_ms,
        "end": end_ms,
        "clock": clock,
        "events": events,
        "frames": frames,
        "hello": latest(events["hello"]) or meta["hello"],
        "marks": meta["marks"],
    }


def format_stream(hello):
    hello = hello or {}
    parts = []
    if hello.get("transport"):
        parts.append(str(hello["transport"]))
    if hello.get("widthPx") and hello.get("heightPx"):
        text = "%dx%d" % (hello["widthPx"], hello["heightPx"])
        if hello.get("fps"):
            text += "@%sfps" % hello["fps"]
        parts.append(text)
    if hello.get("tilesX") and hello.get("tilesY"):
        parts.append("%dx%d tiles" % (hello["tilesX"], hello["tilesY"]))
    if hello.get("hybrid"):
        parts.append("hybrid")
    if hello.get("dynamic"):
        parts.append("dynamic")
    if hello.get("present"):
        parts.append("present " + str(hello["present"]))
    rungs = hello.get("rungs") or []
    if rungs:
        parts.append("rungs " + ",".join(str(r) for r in rungs))
    return " ".join(parts)


def stage_table(frames):
    groups = [("all", None)] + [(rep, rep) for rep in REPS]
    modes = present_modes(frames)
    if modes:
        groups += [(mode, None) for mode in modes]
    lines = ["%-8s" % "stage" + "".join(" %20s" % label for label, _ in groups)]
    for stage in STAGES:
        cells = []
        for index, (_, rep) in enumerate(groups):
            if rep is not None:
                subset = [f for f in frames if f.rep == rep]
            elif index >= len(groups) - len(modes):
                mode = modes[index - (len(groups) - len(modes))]
                subset = [f for f in frames if f.presented and present_mode(f) == mode]
            else:
                subset = frames
            summary = stats([frame_stage(f, stage) for f in subset])
            if summary is None:
                cells.append("%20s" % "-")
            else:
                text = "%d %s/%s/%s" % (summary["n"], fmt(summary["p50"]),
                                        fmt(summary["p95"]), fmt(summary["max"],
                                                                0 if summary["max"] >= 100 else 1))
                cells.append("%20s" % text)
        lines.append("%-8s" % stage + "".join(cells))
    return lines


def present_mode(frame):
    return "front" if frame.front else "queue"


def present_modes(frames):
    """The present modes that appear in the range, only when both do."""
    seen = set(present_mode(f) for f in frames if f.presented)
    return ["front", "queue"] if len(seen) == 2 else []


def dec_fields(dec, to_label):
    if not dec:
        return "dec: -"
    chosen = "-"
    rungs = dec.pS
    if isinstance(rungs, list) and isinstance(to_label, str) and to_label[1:].isdigit():
        index = int(to_label[1:])
        if index < len(rungs):
            chosen = "pS[%d]=%s" % (index, json.dumps(rungs[index], separators=(",", ":")))
    return ("nRects=%s area=%s bb=%s full=%s unk=%s p=%s a=%s cls=%s pN=%s %s" % (
        dec.nRects, fmt(dec.area, 3), fmt(dec.bb, 3),
        str(bool(dec.full)).lower(), str(bool(dec.unk)).lower(),
        dec.p, fmt(dec.a, 3), dec.cls,
        json.dumps(dec.pN, separators=(",", ":")), chosen))


def dec_kind(dec):
    if dec.unk:
        return "unk"
    if dec.full:
        return "full"
    if (dec.area or 0) >= 0.5:
        return "area>=.5"
    return "small"


def kinds_line(counter):
    return "unk %d, full %d, area>=.5 %d, small %d" % (
        counter.get("unk", 0), counter.get("full", 0),
        counter.get("area>=.5", 0), counter.get("small", 0))


def switch_line(clock, switch):
    wall = clock.wall_ms(switch["tsUs"])
    return "%s %s→%s %s [%s] %s" % (
        fmt_clock(wall), switch["from"], switch["to"], switch["reason"],
        switch["cls"], dec_fields(switch["dec"], switch["to"]))


def event_wall(clock, item):
    if isinstance(item, dict):
        wall = item.get("wallMs")
        moment = item.get("tsUs")
        if moment is None:
            # `region` lines carry the REGION pts instead of tsUs.
            moment = item.get("pts")
    else:
        wall = getattr(item, "wallMs", None)
        moment = item.tsUs
    return wall if wall is not None else clock.wall_ms(moment)


def summary_lines(rec):
    events, frames = rec["events"], rec["frames"]
    start, end = rec["start"], rec["end"]
    span = max(1, end - start)

    def in_range(item):
        wall = event_wall(rec["clock"], item)
        return wall is not None and start <= wall <= end

    out = []
    files = len(rec["files"])
    out.append("range: %s → %s  (%s, %d file%s)" % (
        fmt_time(start), fmt_time(end), fmt_span(span), files, "" if files == 1 else "s"))
    stream = format_stream(rec["hello"])
    if stream:
        out.append("stream: " + stream)

    presented = [f for f in frames if f.presented]
    per_second = collections.Counter(int((f.wall - start) // 1000) for f in presented)
    counts = sorted(per_second.values())
    fps = len(presented) / len(counts) if counts else 0.0
    line = "fps: %.1f overall" % fps
    if counts:
        line += " (p50 %d, p5 %d over %d active s)" % (
            int(percentile_sorted(counts, 0.5)), int(percentile_sorted(counts, 0.05)), len(counts))
    line += ", %d presented / %d sent" % (len(presented), len(frames))
    out.append(line)
    if present_modes(frames):
        front = sum(1 for f in presented if f.front)
        out.append("present: front %d / queue %d" % (front, len(presented) - front))
    out.extend(rate_lines(rec, start, end))
    out.append("")
    out.extend(stage_table(frames))
    out.append("")

    by_rep = collections.Counter(f.rep for f in frames)
    total = len(frames) or 1
    share = ", ".join("%s %.0f%% (n=%d)" % (rep, 100.0 * by_rep[rep] / total, by_rep[rep])
                      for rep in REPS if by_rep[rep])
    out.append("reps: " + (share or "none"))
    byte_parts = []
    for rep in REPS:
        summary = stats([f.bytes for f in frames if f.rep == rep])
        if summary:
            byte_parts.append("%s %.0f/%.0fB" % (rep, summary["p50"], summary["p95"]))
    out.append("bytes/frame p50/p95: " + (", ".join(byte_parts) or "none"))

    skips = collections.Counter()
    for skip in events["skip"]:
        if in_range(skip):
            skips[skip.get("reason") or "?"] += skip.get("count") or 1
    out.append("skips: " + (", ".join("%s %d" % item for item in skips.most_common()) or "none"))

    drops = [d for d in events["drop"] if in_range(d)]
    drop_reasons = collections.Counter(d.get("reason") or "?" for d in drops)
    text = "drops: %d" % len(drops)
    if drops:
        text += " (" + ", ".join("%s %d" % item for item in drop_reasons.most_common()) + ")"
    out.append(text)

    keyframes = [k for k in events["keyframe"] if in_range(k)]
    kf_reasons = collections.Counter(k.get("reason") or "?" for k in keyframes)
    text = "keyframes: %d" % len(keyframes)
    if keyframes:
        text += " (" + ", ".join("%s %d" % item for item in kf_reasons.most_common()) + ")"
    out.append(text)

    stills = [s for s in events["still"] if in_range(s)]
    out.append("stills: %d, %s" % (len(stills),
                                   human_size(sum(s.get("bytes") or 0 for s in stills))))

    regions = [r for r in events["region"] if in_range(r)]
    copied = [r for r in regions if "copies" in r]
    if copied:
        seconds = max(1e-6, span / 1000.0)
        ops = sum(r.get("copies") or 0 for r in copied)
        pixels = stats([r.get("copyPx") or 0 for r in copied])
        comp = stats([r.get("compBytes") or 0 for r in regions])
        out.append("region copies: %.1f copies/s, %d messages, %.1f%% of REGIONs, "
                   "copyPx p50 %d, REGION compBytes p50/p95 %.0f/%.0fB"
                   % (ops / seconds, len(copied), 100.0 * len(copied) / max(1, len(regions)),
                      pixels["p50"] if pixels else 0,
                      comp["p50"] if comp else 0, comp["p95"] if comp else 0))

    links = [l for l in events["link"] if in_range(l)]
    if links:
        estimates = sorted(l.get("linkMbps") for l in links if is_number(l.get("linkMbps")))
        if estimates:
            text = "link: L p10 %.1f / p50 %.1f Mb/s" % (
                percentile_sorted(estimates, 0.10), percentile_sorted(estimates, 0.50))
            rtts = sorted(l.get("rttMs") for l in links if is_number(l.get("rttMs")))
            if rtts:
                text += ", rtt p50 %.1f ms" % percentile_sorted(rtts, 0.50)
            overflow = sum(l.get("overflow") or 0 for l in links)
            text += ", overflow %.1f/min" % (overflow / (span / 60000.0))
            backlog = [f.blBytes for f in frames if is_number(f.blBytes)]
            if backlog:
                text += ", max blBytes %s" % human_size(max(backlog))
            out.append(text)
        settles = [r for r in events["region"] if r.get("why") == "settle" and in_range(r)]
        convergence = []
        for settle in settles:
            pts = settle.get("pts")
            if not is_number(pts):
                continue
            earlier = [f for f in frames if f.rep != "r" and is_number(f.pts) and f.pts < pts and f.wall]
            if not earlier:
                continue
            last = max(earlier, key=lambda f: f.pts)
            wall = rec["clock"].wall_ms(pts)
            if wall is not None and wall >= last.wall:
                convergence.append(wall - last.wall)
        if convergence:
            convergence.sort()
            out.append("settle: %d regions, convergence p50 %d ms / max %d ms" % (
                len(settles), percentile_sorted(convergence, 0.50), convergence[-1]))
    out.append("")

    switches = [s for s in events["switch"] if in_range(s)]
    out.append("switches: %d (%.1f/min)" % (len(switches), len(switches) / (span / 60000.0)))
    by_kind = collections.Counter("%s→%s (%s)" % (s.get("from"), s.get("to"), s.get("reason"))
                                  for s in switches)
    for kind, count in by_kind.most_common(12):
        out.append("  %s: %d" % (kind, count))
    out.append("")

    classified = [c for c in classify_switches(events)
                  if start <= (rec["clock"].wall_ms(c["tsUs"]) or -1) <= end]
    scaled = [c for c in classified if str(c.get("to") or "").startswith("s")]
    classes = collections.Counter(c["cls"] for c in scaled)
    out.append("scaled switch context: " + ", ".join(
        "%s %d" % (kind, classes.get(kind, 0)) for kind in ("still", "cursor-only", "touch", "content")))
    for switch in scaled[:15]:
        out.append("  " + switch_line(rec["clock"], switch))
    if len(scaled) > 15:
        out.append("  ... and %d more" % (len(scaled) - 15))

    decs = [d for d in events["dec"] if in_range(d)]
    overall = collections.Counter(dec_kind(d) for d in decs)
    scaled_only = collections.Counter(dec_kind(d) for d in decs
                                      if str(d.rep or "").startswith("s"))
    out.append("dec inputs: %s  | scaled-chosen: %s" % (kinds_line(overall), kinds_line(scaled_only)))
    out.append("")

    apps = [a for a in events["app"] if in_range(a)]
    app_parts = ["%s %s" % (fmt_clock(rec["clock"].wall_ms(a.get("tsUs"))), a.get("name") or "?")
                 for a in apps[:8]]
    text = "apps: " + ("; ".join(app_parts) if app_parts else "none")
    if len(apps) > 8:
        text += "; +%d more" % (len(apps) - 8)
    out.append(text)

    marks = sorted((m for m in rec["marks"] if start <= (m.get("wallMs") or 0) <= end),
                   key=lambda m: m.get("wallMs") or 0)
    mark_parts = ["%s %r" % (fmt_clock(m.get("wallMs")), m.get("text") or "")
                  for m in marks[:8]]
    text = "marks: " + ("; ".join(mark_parts) if mark_parts else "none")
    if len(marks) > 8:
        text += "; +%d more" % (len(marks) - 8)
    out.append(text)

    cursor_seconds = len({int((rec["clock"].wall_ms(c.get("tsUs")) - start) // 1000)
                          for c in events["cur"] if in_range(c)})
    touch_seconds = len({int((rec["clock"].wall_ms(t.get("tsUs")) - start) // 1000)
                         for t in events["touch"] if in_range(t)})
    scrolls = sum(1 for t in events["touch"] if in_range(t) and t.get("ph") == "scroll")
    out.append("activity: cursor %d s, touch %d s, scroll %d" % (cursor_seconds, touch_seconds, scrolls))
    return out


def mode_at(changes, default, wall):
    mode = default
    if wall is None:
        return mode
    for moment, value in changes:
        if moment <= wall:
            mode = value
        else:
            break
    return mode


def capture_interval_stats(rec, changes, default):
    """SCK capture interval p50/p95 per governor mode, from consecutive cap lines."""
    clock = rec["clock"]
    caps = sorted(rec["events"].get("cap", []), key=lambda cap: cap.get("cbUs") or 0)
    grouped = {}
    previous = None
    for cap in caps:
        disp, cb = cap.get("dispUs"), cap.get("cbUs")
        if not is_number(disp) or not is_number(cb) or disp <= 0:
            continue
        if previous is not None and disp > previous:
            mode = mode_at(changes, default, clock.wall_ms(cb)) or "fast"
            grouped.setdefault(mode, []).append((disp - previous) / 1000.0)
        previous = disp
    result = {}
    for mode, values in grouped.items():
        summary = stats(values)
        if summary:
            result[mode] = summary
    return result


def rate_lines(rec, start, end):
    """Rate governor switches, time share and capture intervals (spec 03 §5.2)."""
    hello = rec.get("hello") or {}
    clock = rec["clock"]
    changes = []
    for item in rec["events"].get("rate", []):
        wall = clock.wall_ms(item.get("tsUs"))
        if wall is not None and item.get("mode") in ("fast", "slow"):
            changes.append((wall, item["mode"]))
    changes.sort()
    adaptive = bool(hello.get("adaptive"))
    display_hz = hello.get("displayHz")
    if not adaptive and not changes and not (is_number(display_hz) and display_hz > 60):
        return []
    default = "fast" if adaptive else None
    in_range = [(wall, mode) for wall, mode in changes if start <= wall <= end]
    span = max(1, end - start)
    text = "rates: %d switches (%.1f/min)" % (len(in_range), len(in_range) / (span / 60000.0))
    if adaptive:
        markers = [(start, default)]
        for wall, mode in changes:
            if wall <= start:
                markers = [(start, mode)]
            elif wall < end:
                markers.append((wall, mode))
        markers.append((end, None))
        fast = slow = 0
        for (moment, mode), (next_moment, _) in zip(markers, markers[1:]):
            duration = max(0, next_moment - moment)
            if mode == "slow":
                slow += duration
            else:
                fast += duration
        total = max(1, fast + slow)
        text += ", fast %d%% slow %d%%" % (round(100.0 * fast / total), round(100.0 * slow / total))
    lines = [text]
    intervals = capture_interval_stats(rec, changes, default)
    parts = []
    for mode in ("fast", "slow"):
        summary = intervals.get(mode)
        if summary:
            parts.append("%s %.1f/%.1f ms (n=%d)" % (
                mode, summary["p50"], summary["p95"], summary["n"]))
    if parts:
        lines.append("capture interval p50/p95: " + ", ".join(parts))
    return lines


def rep_index(rep):
    if rep in REPS:
        return REPS.index(rep)
    if isinstance(rep, str) and rep.startswith("s") and rep[1:].isdigit():
        return min(len(REPS) - 1, int(rep[1:]) + 1)
    return 0


def r1(value):
    return None if value is None else round(value, 1)


def add_values(first, second):
    if first is None and second is None:
        return None
    return (first or 0.0) + (second or 0.0)


def stage_values(frame):
    stage = frame.st
    return (stage[0], stage[1], add_values(stage[2], stage[3]),
            stage[4], stage[5], stage[6], stage[9],
            stage[10], add_values(stage[8], stage[7]))


def latency_buckets(presented, start):
    buckets = {}
    for frame in presented:
        bucket = int((frame.wall - start) // 250)
        slot = buckets.setdefault(bucket, ([], []))
        glass, e2e = frame_stage(frame, "glass"), frame_stage(frame, "e2e")
        if glass is not None:
            slot[0].append(glass)
        if e2e is not None:
            slot[1].append(e2e)
    points = []
    for bucket in sorted(buckets):
        glass, e2e = buckets[bucket]
        if not glass and not e2e:
            continue
        points.append([int(start + bucket * 250),
                       r1(percentile_sorted(sorted(glass), 0.5)) if glass else None,
                       r1(percentile_sorted(sorted(glass), 0.95)) if glass else None,
                       r1(percentile_sorted(sorted(e2e), 0.5)) if e2e else None])
    return points


def stage_buckets(presented, start):
    buckets = {}
    for frame in presented:
        bucket = int((frame.wall - start) // 250)
        slot = buckets.setdefault(bucket, [[] for _ in VIEW_STAGES])
        for index, value in enumerate(stage_values(frame)):
            if value is not None:
                slot[index].append(value)
    times = []
    series = [[] for _ in VIEW_STAGES]
    for bucket in sorted(buckets):
        times.append(int(start + bucket * 250))
        for index, values in enumerate(buckets[bucket]):
            series[index].append(r1(sum(values) / len(values)) if values else None)
    return {"names": list(VIEW_STAGES), "t": times, "v": series}


def rep_band(frames, start):
    buckets = {}
    for frame in frames:
        bucket = int((frame.wall - start) // 100)
        buckets.setdefault(bucket, collections.Counter())[frame.rep] += 1
    times, reps = [], []
    for bucket in sorted(buckets):
        times.append(int(start + bucket * 100))
        reps.append(rep_index(buckets[bucket].most_common(1)[0][0]))
    return {"t": times, "r": reps, "switches": []}


def dirty_points(decs, clock, start, end):
    points = []
    for dec in decs:
        wall = clock.wall_ms(dec.tsUs)
        if wall is None or not (start <= wall <= end):
            continue
        area = dec.area
        area = 0.0 if area is None else max(0.0, min(1.0, float(area)))
        flag = (1 if dec.unk else 0) | (2 if dec.full else 0)
        points.append((int(wall), round(area, 3), int(dec.p or 0), flag))
    points.sort()
    if len(points) > DIRTY_LIMIT:
        stride = len(points) // DIRTY_LIMIT + 1
        points = points[::stride]
    return {"t": [p[0] for p in points], "a": [p[1] for p in points],
            "p": [p[2] for p in points], "f": [p[3] for p in points]}


def activity_points(events, clock, start, end):
    cursor = collections.Counter()
    for move in events["cur"]:
        wall = clock.wall_ms(move.get("tsUs"))
        if wall is None or not (start <= wall <= end):
            continue
        cursor[int((wall - start) // 100)] += move.get("n") or 1
    down, up, right = [], [], []
    moves, scrolls = collections.Counter(), collections.Counter()
    for touch in events["touch"]:
        wall = clock.wall_ms(touch.get("tsUs"))
        if wall is None or not (start <= wall <= end):
            continue
        phase = touch.get("ph")
        moment = int(wall)
        if phase == "down":
            down.append(moment)
        elif phase == "up":
            up.append(moment)
        elif phase == "right":
            right.append(moment)
        elif phase == "scroll":
            scrolls[int((wall - start) // 100)] += touch.get("n") or 1
        else:
            moves[int((wall - start) // 100)] += touch.get("n") or 1
    return {
        "cur": [[int(start + b * 100), n] for b, n in sorted(cursor.items())],
        "touch": {
            "down": down, "up": up, "right": right,
            "move": [[int(start + b * 100), n] for b, n in sorted(moves.items())],
            "scroll": [[int(start + b * 100), n] for b, n in sorted(scrolls.items())],
        },
    }


def in_window(clock, obj, start, end):
    wall = event_wall(clock, obj)
    return wall is not None and start <= wall <= end


def net_points(frames, events, clock, start, end):
    backlog = {}
    for frame in frames:
        backlog[int((frame.wall - start) // 100)] = frame.blBytes
    net = {
        "backlog": [[int(start + b * 100), int(v)] for b, v in sorted(backlog.items())],
        "ping": [], "skips": [], "keyframes": [], "drops": [],
    }
    for ping in events["ping"]:
        if in_window(clock, ping, start, end):
            wall = clock.wall_ms(ping.get("tsUs"))
            if ping.get("rttMs") is not None:
                net["ping"].append([int(wall), ping["rttMs"]])
    for skip in events["skip"]:
        if in_window(clock, skip, start, end):
            net["skips"].append([int(clock.wall_ms(skip.get("tsUs"))), skip.get("reason") or "?"])
    for keyframe in events["keyframe"]:
        if in_window(clock, keyframe, start, end):
            net["keyframes"].append([int(clock.wall_ms(keyframe.get("tsUs"))),
                                     keyframe.get("reason") or "?"])
    for drop in events["drop"]:
        if in_window(clock, drop, start, end):
            net["drops"].append([int(clock.wall_ms(drop.get("tsUs"))), drop.get("reason") or "?"])
    return net


def app_segments(apps, clock, start, end):
    ordered = sorted((a for a in apps if clock.wall_ms(a.get("tsUs")) is not None),
                     key=lambda a: a["tsUs"])
    segments = []
    for index, app in enumerate(ordered):
        begin = clock.wall_ms(app["tsUs"])
        finish = clock.wall_ms(ordered[index + 1]["tsUs"]) if index + 1 < len(ordered) else end
        begin, finish = max(begin, start), min(finish, end)
        if finish > begin:
            segments.append([int(begin), int(finish), app.get("name") or "?"])
    if segments and segments[0][0] > start:
        segments.insert(0, [int(start), segments[0][0], "?"])
    return segments


def build_view_data(rec):
    clock, events, frames = rec["clock"], rec["events"], rec["frames"]
    start, end = rec["start"], rec["end"]
    presented = [f for f in frames if f.presented]

    per_second = collections.Counter(int((f.wall - start) // 1000) for f in presented)
    fps = [[int(start + bucket * 1000), count] for bucket, count in sorted(per_second.items())]
    counts = sorted(per_second.values())

    rep = rep_band(frames, start)
    rep["switches"] = [[int(clock.wall_ms(s["tsUs"])), s.get("from"), s.get("to"), s.get("reason")]
                       for s in sorted(events["switch"], key=lambda s: s.get("tsUs") or 0)
                       if in_window(clock, s, start, end)]
    activity = activity_points(events, clock, start, end)

    classified = [c for c in classify_switches(events)
                  if start <= (clock.wall_ms(c["tsUs"]) or -1) <= end]
    scaled = [c for c in classified if str(c.get("to") or "").startswith("s")]
    classes = collections.Counter(c["cls"] for c in scaled)
    glass = [frame_stage(f, "glass") for f in presented
             if frame_stage(f, "glass") is not None]
    e2e = [frame_stage(f, "e2e") for f in presented
           if frame_stage(f, "e2e") is not None]
    meta = {
        "fps": round(len(presented) / len(counts), 1) if counts else 0.0,
        "p50": int(percentile_sorted(counts, 0.5)) if counts else 0,
        "glassP50": r1(percentile_sorted(sorted(glass), 0.5)) if glass else None,
        "glassP95": r1(percentile_sorted(sorted(glass), 0.95)) if glass else None,
        "e2eP50": r1(percentile_sorted(sorted(e2e), 0.5)) if e2e else None,
        "switches": len(classified),
        "still": classes.get("still", 0),
        "cursorOnly": classes.get("cursor-only", 0),
        "touch": classes.get("touch", 0),
        "content": classes.get("content", 0),
        "sent": len(frames),
        "presented": len(presented),
    }
    marks = sorted((m for m in rec["marks"] if start <= (m.get("wallMs") or 0) <= end),
                   key=lambda m: m.get("wallMs") or 0)
    return {
        "startMs": int(start),
        "endMs": int(end),
        "meta": meta,
        "colors": {"rep": list(REP_COLORS), "stage": list(STAGE_COLORS),
                   "reason": list(REASON_COLORS)},
        "marks": [[int(m["wallMs"]), m.get("text") or ""] for m in marks],
        "apps": app_segments(events["app"], clock, start, end),
        "fps": fps,
        "lat": latency_buckets(presented, start),
        "stages": stage_buckets(presented, start),
        "rep": rep,
        "dirty": dirty_points(events["dec"], clock, start, end),
        "cur": activity["cur"],
        "touch": activity["touch"],
        "net": net_points(frames, events, clock, start, end),
    }


def header_html(data):
    meta = data["meta"]

    def item(label, value):
        return ('<div class="hitem"><span>%s</span><b>%s</b></div>'
                % (html.escape(label), html.escape(str(value))))

    return '<div class="head">%s</div>' % "".join([
        item("fps", "%.1f" % meta["fps"]),
        item("glass p50 / p95", "%s / %s ms" % (fmt(meta["glassP50"]), fmt(meta["glassP95"]))),
        item("e2e p50", "%s ms" % fmt(meta["e2eP50"])),
        item("switches", meta["switches"]),
        item("scaled context", "still %d · cursor %d · touch %d · content %d" % (
            meta["still"], meta["cursorOnly"], meta["touch"], meta["content"])),
        item("frames", "%d / %d presented" % (meta["presented"], meta["sent"])),
    ])


def legend_html(data):
    parts = ['<div class="legend">']
    for name, color in zip(data["stages"]["names"], STAGE_COLORS):
        parts.append('<span><i style="background:%s"></i>%s</span>' % (color, html.escape(name)))
    for label, color in zip(("native", "s0", "s1", "s2", "region"), REP_COLORS):
        parts.append('<span><i style="background:%s"></i>%s</span>' % (color, label))
    for label, color in (("unk", "#8250df"), ("full / drops", "#cf222e"),
                         ("backlog / cursor", "#0969da"), ("touch", "#1a7f37"),
                         ("keyframes", "#e6a817")):
        parts.append('<span><i style="background:%s"></i>%s</span>' % (color, label))
    parts.append("</div>")
    return "".join(parts)


def render_html(data, title):
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=True).replace("</", "<\\/")
    return (
        '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>%s</title>\n<style>%s</style>\n</head>\n<body>\n<div class=\"page\">\n"
        "<h1>%s</h1>\n%s\n"
        '<div id="wrap"><canvas id="base"></canvas><canvas id="over"></canvas>'
        '<div id="tip"></div></div>\n%s\n</div>\n'
        "<script>const DATA=%s;</script>\n<script>%s</script>\n</body>\n</html>\n"
        % (html.escape(title), CSS, html.escape(title), header_html(data),
           legend_html(data), payload, JS)
    )


def send_socket(command, expect_reply):
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(2.0)
        client.connect(SOCKET_PATH)
    except OSError as error:
        print("error: cannot connect to the engine at %s (%s). Is the engine running?"
              % (SOCKET_PATH, error), file=sys.stderr)
        return 1
    try:
        client.sendall((command + "\n").encode("utf-8"))
        if expect_reply:
            data = b""
            while b"\n" not in data:
                chunk = client.recv(4096)
                if not chunk:
                    break
                data += chunk
            text = data.decode("utf-8", "replace").strip()
            if not text:
                print("error: the engine gave no reply", file=sys.stderr)
                return 1
            print(text)
    except socket.timeout:
        print("error: the engine did not reply within 2 s", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


def file_span(path):
    try:
        mtime = int(os.path.getmtime(path) * 1000)
    except OSError:
        mtime = now_ms()
    start = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                wall = wall_from_line(line)
                if wall is not None:
                    start = wall
                    break
                if index > 500:
                    break
    except OSError:
        pass
    end = None
    try:
        for line in reversed(read_tail(path, 65536).splitlines()):
            wall = wall_from_line(line)
            if wall is not None:
                end = wall
                break
    except OSError:
        pass
    return (start if start is not None else (name_time_ms(path) or mtime), end or mtime)


def cmd_files():
    paths = folder_files()
    if not paths:
        print("no recordings in %s" % RECORD_DIR)
        return 0
    print("%-40s %8s  %-19s  %s" % ("file", "size", "from", "to"))
    for path in paths:
        start, end = file_span(path)
        print("%-40s %8s  %-19s  %s" % (os.path.basename(path),
                                        human_size(os.path.getsize(path)),
                                        fmt_time(start), fmt_time(end)))
    return 0


def cmd_summary(args):
    print("\n".join(summary_lines(load_recording(args))))
    return 0


def cmd_frames(args):
    rec = load_recording(args)
    writer = csv.writer(sys.stdout) if args.csv else None

    def emit(cells):
        if writer:
            writer.writerow(cells)
        else:
            sys.stdout.write("\t".join(str(cell) for cell in cells) + "\n")

    emit(["time", "pts", "rep", "presented", "front"] + list(STAGES) + ["bytes", "key"])
    for frame in rec["frames"]:
        cells = [fmt_clock(frame.wall), frame.pts, frame.rep, int(frame.presented),
                 "" if not frame.presented else present_mode(frame)]
        cells.extend("" if frame_stage(frame, stage) is None else "%.2f" % frame_stage(frame, stage)
                     for stage in STAGES)
        cells.extend([frame.bytes, int(frame.key)])
        emit(cells)
    return 0


def cmd_view(args):
    rec = load_recording(args)
    data = build_view_data(rec)
    output = args.output or os.path.join(RECORD_DIR, "view-%s.html" % fmt_stamp(rec["start"]))
    output = os.path.expanduser(output)
    os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
    title = "Sidetab flight · %s → %s" % (fmt_time(rec["start"]), fmt_time(rec["end"]))
    with open(output, "w", encoding="utf-8") as handle:
        handle.write(render_html(data, title))
    print(output)
    if args.open:
        subprocess.run(["open", output], check=False)
    return 0


def add_range_args(parser):
    parser.add_argument("--file", action="append", metavar="PATH",
                        help="recording file or glob (repeatable); default: the flight folder")
    parser.add_argument("--last", type=parse_duration, metavar="SPAN",
                        help="relative to the end of the data, e.g. 5m")
    parser.add_argument("--from", dest="from_", metavar="TIME",
                        help="start wall time, HH:MM[:SS] or YYYY-MM-DD HH:MM[:SS]")
    parser.add_argument("--to", metavar="TIME", help="end wall time")
    parser.add_argument("--around", metavar="TIME", help="centered on a wall time")
    parser.add_argument("--window", type=parse_duration, metavar="SPAN",
                        help="total width for --around and --mark (default 60s)")
    parser.add_argument("--mark", metavar="TEXT",
                        help="centered on the latest mark containing TEXT")


def build_parser():
    parser = argparse.ArgumentParser(prog="flight", description="Sidetab flight recorder viewer")
    commands = parser.add_subparsers(dest="cmd", required=True)
    commands.add_parser("on", help="turn recording on")
    commands.add_parser("off", help="turn recording off")
    commands.add_parser("status", help="show recording status")
    mark = commands.add_parser("mark", help="add a marker")
    mark.add_argument("text", nargs="+")
    commands.add_parser("files", help="list recordings")
    summary = commands.add_parser("summary", help="print a text summary")
    add_range_args(summary)
    view = commands.add_parser("view", help="write a self-contained HTML viewer")
    add_range_args(view)
    view.add_argument("-o", "--output", help="output path")
    view.add_argument("--open", action="store_true", help="open the file when written")
    frames = commands.add_parser("frames", help="print the per-frame table")
    add_range_args(frames)
    frames.add_argument("--csv", action="store_true", help="CSV instead of TSV")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.cmd in ("on", "off", "status"):
            return send_socket("record " + args.cmd, True)
        if args.cmd == "mark":
            status = send_socket("mark " + " ".join(args.text), False)
            if status == 0:
                print("marked")
            return status
        if args.cmd == "files":
            return cmd_files()
        if args.cmd == "summary":
            return cmd_summary(args)
        if args.cmd == "view":
            return cmd_view(args)
        if args.cmd == "frames":
            return cmd_frames(args)
    except FlightError as error:
        print("error: %s" % error, file=sys.stderr)
        return 1
    except argparse.ArgumentTypeError as error:
        print("error: %s" % error, file=sys.stderr)
        return 1
    return 1


CSS = """
:root{--bg:#ffffff;--fg:#1f2328;--dim:#6e7781;--grid:#d8dee4;--panel:#f6f8fa;--tip:#ffffff;--shadow:0 6px 20px #0000001f}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--dim:#8b949e;--grid:#30363d;--panel:#161b22;--tip:#1c2128;--shadow:0 6px 20px #00000080}}
*{box-sizing:border-box}
body{margin:0;font:12px ui-sans-serif,-apple-system,"SF Pro Text",system-ui,sans-serif;background:var(--bg);color:var(--fg)}
.page{max-width:1680px;margin:0 auto;padding:14px 16px 24px}
h1{font-size:14px;font-weight:600;margin:0 0 10px;letter-spacing:.01em}
.head{display:flex;flex-wrap:wrap;gap:18px;margin:0 0 12px}
.hitem{display:flex;flex-direction:column;gap:1px}
.hitem span{color:var(--dim);font-size:10px;text-transform:uppercase;letter-spacing:.045em}
.hitem b{font-size:13px;font-weight:600;font-variant-numeric:tabular-nums}
#wrap{position:relative}
canvas{display:block}
#over{position:absolute;left:0;top:0;pointer-events:none}
#tip{position:absolute;display:none;min-width:210px;max-width:340px;background:var(--tip);border:1px solid var(--grid);border-radius:7px;padding:8px 10px;box-shadow:var(--shadow);pointer-events:none;font-size:11px;line-height:1.5;z-index:5}
.tt-time{font-weight:600;margin-bottom:4px;font-variant-numeric:tabular-nums}
.tt-row{display:flex;justify-content:space-between;gap:14px}
.tt-row span:first-child{color:var(--dim)}
.tt-sep{height:1px;background:var(--grid);margin:5px 0}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;margin-top:12px;color:var(--dim);font-size:11px}
.legend span{white-space:nowrap}
.legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:-1px}
""".strip()

JS = r"""
(function(){
"use strict";
const D=DATA;
const wrap=document.getElementById("wrap");
const base=document.getElementById("base");
const over=document.getElementById("over");
const tip=document.getElementById("tip");
const bctx=base.getContext("2d");
const octx=over.getContext("2d");
const PAD_L=56,PAD_R=14,PAD_T=10,PAD_B=24,GAP=8;
const LANES=[
 {id:"mark",h:44},{id:"fps",h:56},{id:"lat",h:64},{id:"stages",h:92},
 {id:"rep",h:34},{id:"dirty",h:68},{id:"act",h:60},{id:"net",h:64}];
const TITLES={mark:"markers & apps",fps:"presented fps",lat:"glass p50 / p95 (e2e faint)",
 stages:"stage breakdown (ms)",rep:"representation",dirty:"dirty input",act:"activity",net:"network"};
const REP_LABELS=["n","s0","s1","s2","r"];
const APP_COLORS=["#8250df","#1a7f37","#9a6700","#0969da","#cf222e","#6e7781"];
const media=window.matchMedia("(prefers-color-scheme: dark)");
let C=colors();
let W=0,H=0,x0=D.startMs,x1=D.endMs,drag=null,hoverPx=null;
const REP_SERIES=D.rep.t.map((t,i)=>[t,D.rep.r[i]]);
function colors(){
  return media.matches
    ? {bg:"#0d1117",fg:"#e6edf3",dim:"#8b949e",grid:"#30363d",panel:"#161b22",faint:"#484f58"}
    : {bg:"#ffffff",fg:"#1f2328",dim:"#6e7781",grid:"#d8dee4",panel:"#f6f8fa",faint:"#b1bac4"};
}
function lane(id){for(const l of LANES){if(l.id===id)return l;}return LANES[0];}
function layout(){let y=PAD_T;for(const l of LANES){l.y=y;y+=l.h+GAP;}return y-GAP;}
function inner(l){return {top:l.y+15,bottom:l.y+l.h-4,h:l.h-19};}
function xOf(ms){return PAD_L+(ms-x0)/Math.max(1,x1-x0)*(W-PAD_L-PAD_R);}
function msAt(px){return x0+(px-PAD_L)/Math.max(1,W-PAD_L-PAD_R)*(x1-x0);}
function fy(l,v,max){const g=inner(l);const t=Math.max(0,Math.min(1,(v||0)/Math.max(0.0001,max||1)));return g.bottom-t*g.h;}
function niceCeil(v){const p=Math.pow(10,Math.floor(Math.log10(Math.max(1,v))));return Math.ceil(v/p)*p;}
function fmt(v){return (v==null||isNaN(v))?"–":Number(v).toFixed(1);}
function pad2(n){return String(n).padStart(2,"0");}
function clockMs(ms){const d=new Date(ms);return pad2(d.getHours())+":"+pad2(d.getMinutes())+":"+pad2(d.getSeconds());}
function clockMs3(ms){const d=new Date(ms);return clockMs(ms)+"."+String(d.getMilliseconds()).padStart(3,"0");}
function humanBytes(n){if(n==null||isNaN(n))return "–";if(n<1024)return Math.round(n)+" B";if(n<1048576)return (n/1024).toFixed(1)+" KB";if(n<1073741824)return (n/1048576).toFixed(1)+" MB";return (n/1073741824).toFixed(2)+" GB";}
function reasonColor(r){const s=String(r);let h=0;for(let i=0;i<s.length;i++){h=(h*31+s.charCodeAt(i))|0;}return D.colors.reason[Math.abs(h)%D.colors.reason.length];}
function short(s,n){s=String(s);return s.length>n?s.slice(0,n-1)+"…":s;}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}
function ticks(){const n=Math.max(2,Math.min(8,Math.floor((W-PAD_L-PAD_R)/130)));const out=[];for(let i=0;i<=n;i++){out.push(x0+(x1-x0)*i/n);}return out;}

function drawBase(){
  C=colors();
  W=wrap.clientWidth;
  H=layout()+PAD_B;
  const dpr=window.devicePixelRatio||1;
  for(const pair of [[base,bctx],[over,octx]]){
    const c=pair[0],ctx=pair[1];
    c.width=Math.round(W*dpr);c.height=Math.round(H*dpr);
    c.style.width=W+"px";c.style.height=H+"px";
    ctx.setTransform(dpr,0,0,dpr,0,0);
  }
  bctx.fillStyle=C.bg;bctx.fillRect(0,0,W,H);
  for(const l of LANES){laneBg(l);}
  drawGrid();
  drawMarkerLane(lane("mark"));
  drawFps(lane("fps"));
  drawLatency(lane("lat"));
  drawStages(lane("stages"));
  drawRep(lane("rep"));
  drawDirty(lane("dirty"));
  drawActivity(lane("act"));
  drawNetwork(lane("net"));
  drawMarks();
  drawAxis();
  octx.clearRect(0,0,W,H);
  if(hoverPx!==null){drawHover(hoverPx);}
}

function laneBg(l){
  const g=inner(l);
  bctx.fillStyle=C.panel;
  bctx.fillRect(PAD_L,l.y,W-PAD_L-PAD_R,l.h);
  bctx.strokeStyle=C.grid;
  bctx.beginPath();bctx.moveTo(PAD_L,g.bottom+2);bctx.lineTo(W-PAD_R,g.bottom+2);bctx.stroke();
  bctx.fillStyle=C.dim;
  bctx.font="10px ui-sans-serif,system-ui,sans-serif";
  bctx.textAlign="left";bctx.textBaseline="top";
  bctx.fillText(TITLES[l.id],PAD_L+4,l.y+3);
}

function drawGrid(){
  bctx.strokeStyle=C.grid;bctx.globalAlpha=0.6;bctx.setLineDash([2,4]);
  for(const ms of ticks()){
    const px=xOf(ms);
    bctx.beginPath();bctx.moveTo(px,PAD_T);bctx.lineTo(px,H-PAD_B);bctx.stroke();
  }
  bctx.setLineDash([]);bctx.globalAlpha=1;
}

function drawMarkerLane(l){
  const bandTop=l.y+16,bandH=14;
  D.apps.forEach((seg,i)=>{
    const a=xOf(seg[0]),b=xOf(seg[1]);
    if(b<PAD_L||a>W-PAD_R){return;}
    const left=Math.max(a,PAD_L),right=Math.min(b,W-PAD_R);
    bctx.fillStyle=APP_COLORS[i%APP_COLORS.length];
    bctx.globalAlpha=0.75;
    bctx.fillRect(left,bandTop,Math.max(0.5,right-left),bandH);
    bctx.globalAlpha=1;
    if(right-left>46){
      bctx.save();
      bctx.beginPath();bctx.rect(left,bandTop,right-left,bandH);bctx.clip();
      bctx.fillStyle="#fff";
      bctx.font="10px ui-sans-serif,system-ui,sans-serif";
      bctx.textAlign="left";bctx.textBaseline="middle";
      bctx.fillText(seg[2],left+4,bandTop+bandH/2+0.5);
      bctx.restore();
    }
  });
}

function drawMarks(){
  const l=lane("mark");
  bctx.save();
  bctx.strokeStyle=C.fg;bctx.globalAlpha=0.25;bctx.setLineDash([3,3]);
  for(const m of D.marks){
    const px=xOf(m[0]);
    if(px<PAD_L||px>W-PAD_R){continue;}
    bctx.beginPath();bctx.moveTo(px,l.y);bctx.lineTo(px,H-PAD_B);bctx.stroke();
  }
  bctx.restore();
  bctx.fillStyle=C.fg;
  bctx.font="10px ui-sans-serif,system-ui,sans-serif";
  bctx.textAlign="left";bctx.textBaseline="top";
  let lastRight=-Infinity;
  for(const m of D.marks){
    const px=xOf(m[0]);
    if(px<PAD_L||px>W-PAD_R){continue;}
    const label=short(m[1],26);
    const width=bctx.measureText(label).width;
    if(px+3<lastRight){continue;}
    bctx.fillText(label,px+3,l.y+31);
    lastRight=px+3+width+10;
  }
}

function axisMarks(l,max,unit){
  const g=inner(l);
  bctx.fillStyle=C.dim;
  bctx.font="9px ui-sans-serif,system-ui,sans-serif";
  bctx.textAlign="right";bctx.textBaseline="middle";
  bctx.fillText(Math.round(max)+(unit||""),PAD_L-4,g.top);
  bctx.fillText("0",PAD_L-4,g.bottom);
}

function axisLabels(l,top,bottom){
  const g=inner(l);
  bctx.fillStyle=C.dim;
  bctx.font="9px ui-sans-serif,system-ui,sans-serif";
  bctx.textAlign="right";bctx.textBaseline="middle";
  bctx.fillText(top,PAD_L-4,g.top);
  bctx.fillText(bottom,PAD_L-4,g.bottom);
}

function drawFps(l){
  const g=inner(l);
  let max=60;
  for(const p of D.fps){max=Math.max(max,p[1]);}
  max=niceCeil(max);
  const y60=fy(l,60,max);
  bctx.strokeStyle=C.grid;bctx.setLineDash([4,4]);
  bctx.beginPath();bctx.moveTo(PAD_L,y60);bctx.lineTo(W-PAD_R,y60);bctx.stroke();
  bctx.setLineDash([]);
  bctx.fillStyle=C.dim;
  bctx.font="9px ui-sans-serif,system-ui,sans-serif";
  bctx.textAlign="right";bctx.textBaseline="middle";
  bctx.fillText("60",PAD_L-4,y60);
  if(max!==60){bctx.fillText(String(max),PAD_L-4,g.top);}
  bctx.fillText("0",PAD_L-4,g.bottom);
  bctx.strokeStyle=C.fg;bctx.lineWidth=1.2;bctx.beginPath();
  D.fps.forEach((p,i)=>{
    const px=xOf(p[0]+500),py=fy(l,p[1],max);
    if(i===0){bctx.moveTo(px,py);}else{bctx.lineTo(px,py);}
  });
  bctx.stroke();bctx.lineWidth=1;
}

function seriesLine(l,points,index,max,color,width){
  bctx.strokeStyle=color;bctx.lineWidth=width;bctx.beginPath();
  let pen=false;
  for(const p of points){
    const v=p[index];
    if(v==null){pen=false;continue;}
    const px=xOf(p[0]),py=fy(l,v,max);
    if(!pen){bctx.moveTo(px,py);pen=true;}else{bctx.lineTo(px,py);}
  }
  bctx.stroke();bctx.lineWidth=1;
}

function drawLatency(l){
  let max=1;
  for(const p of D.lat){max=Math.max(max,p[1]||0,p[2]||0,p[3]||0);}
  max=niceCeil(max);
  axisMarks(l,max,"ms");
  seriesLine(l,D.lat,3,max,C.faint,0.9);
  seriesLine(l,D.lat,1,max,"#e6a817",1.3);
  seriesLine(l,D.lat,2,max,"#d62728",1.3);
}

function drawStages(l){
  const st=D.stages,times=st.t,n=times.length;
  if(!n){axisMarks(l,1,"ms");return;}
  const totals=[];
  for(let i=0;i<n;i++){
    let sum=0;
    for(const series of st.v){sum+=series[i]||0;}
    totals.push(sum);
  }
  const max=niceCeil(Math.max(1,Math.max.apply(null,totals)));
  axisMarks(l,max,"ms");
  const cum=new Array(n).fill(0);
  for(let k=0;k<st.names.length;k++){
    const vals=st.v[k];
    bctx.beginPath();
    for(let i=0;i<n;i++){
      const px=xOf(times[i]),py=fy(l,cum[i]+(vals[i]||0),max);
      if(i===0){bctx.moveTo(px,py);}else{bctx.lineTo(px,py);}
    }
    for(let i=n-1;i>=0;i--){
      bctx.lineTo(xOf(times[i]),fy(l,cum[i],max));
    }
    bctx.closePath();
    bctx.fillStyle=D.colors.stage[k]||"#888";
    bctx.globalAlpha=0.85;bctx.fill();bctx.globalAlpha=1;
    for(let i=0;i<n;i++){cum[i]+=vals[i]||0;}
  }
}

function drawRep(l){
  const g=inner(l),t=D.rep.t,r=D.rep.r;
  for(let i=0;i<t.length;i++){
    const left=Math.max(PAD_L,xOf(t[i]));
    const right=Math.min(W-PAD_R,xOf(i+1<t.length?t[i+1]:t[i]+100));
    if(right<=left){continue;}
    bctx.fillStyle=D.colors.rep[r[i]]||"#888";
    bctx.fillRect(left,g.top,Math.max(1,right-left),g.h);
  }
  for(const sw of D.rep.switches){
    const px=xOf(sw[0]);
    if(px<PAD_L||px>W-PAD_R){continue;}
    bctx.strokeStyle=C.fg;bctx.globalAlpha=0.6;
    bctx.beginPath();bctx.moveTo(px,g.top-2);bctx.lineTo(px,g.bottom+2);bctx.stroke();
    bctx.globalAlpha=1;
  }
}

function drawDirty(l){
  const d=D.dirty,n=d.t.length;
  let pMax=1;
  for(const p of d.p){pMax=Math.max(pMax,p);}
  bctx.strokeStyle=C.faint;bctx.globalAlpha=0.7;bctx.beginPath();
  for(let i=0;i<n;i++){
    const px=xOf(d.t[i]),py=fy(l,d.p[i],pMax);
    if(i===0){bctx.moveTo(px,py);}else{bctx.lineTo(px,py);}
  }
  bctx.stroke();bctx.globalAlpha=1;
  bctx.strokeStyle="#0969da";bctx.beginPath();
  for(let i=0;i<n;i++){
    const px=xOf(d.t[i]),py=fy(l,d.a[i],1);
    if(i===0){bctx.moveTo(px,py);}else{bctx.lineTo(px,py);}
  }
  bctx.stroke();
  for(let i=0;i<n;i++){
    const flag=d.f[i];
    if(!flag){continue;}
    const px=xOf(d.t[i]),py=fy(l,d.a[i],1);
    bctx.fillStyle=(flag&1)?"#8250df":"#d62728";
    bctx.fillRect(px-1.5,py-1.5,3,3);
  }
  axisMarks(l,1,"");
}

function drawActivity(l){
  const g=inner(l),mid=g.top+g.h/2;
  const bw=Math.max(1,(W-PAD_L-PAD_R)/900);
  let cMax=1,tMax=1;
  for(const p of D.cur){cMax=Math.max(cMax,p[1]);}
  for(const p of D.touch.move){tMax=Math.max(tMax,p[1]);}
  bctx.fillStyle="#0969da";bctx.globalAlpha=0.8;
  for(const p of D.cur){
    const px=xOf(p[0]),bar=Math.max(1,p[1]/cMax*(g.h/2-8));
    bctx.fillRect(px-bw/2,g.bottom-bar,bw,bar);
  }
  bctx.globalAlpha=1;
  bctx.fillStyle="#1a7f37";bctx.globalAlpha=0.8;
  for(const p of D.touch.move){
    const px=xOf(p[0]),bar=Math.max(1,p[1]/tMax*(g.h/2-10));
    bctx.fillRect(px-bw/2,mid-bar,bw,bar);
  }
  bctx.globalAlpha=1;
  const tick=(ms,color)=>{const px=xOf(ms);bctx.fillStyle=color;bctx.fillRect(px-0.5,g.top,1.5,8);};
  for(const m of D.touch.down){tick(m,"#1a7f37");}
  for(const m of D.touch.up){tick(m,"#8b949e");}
  for(const m of D.touch.right){tick(m,"#e6a817");}
  bctx.fillStyle="#8250df";
  for(const p of D.touch.scroll){
    const px=xOf(p[0]);
    bctx.fillRect(px,g.bottom-6,2,6);
  }
}

function drawNetwork(l){
  const g=inner(l),net=D.net;
  let bMax=1;
  for(const p of net.backlog){bMax=Math.max(bMax,p[1]);}
  if(net.backlog.length){
    bctx.fillStyle="#0969da";bctx.globalAlpha=0.22;
    bctx.beginPath();
    bctx.moveTo(xOf(net.backlog[0][0]),g.bottom);
    for(const p of net.backlog){bctx.lineTo(xOf(p[0]),fy(l,p[1],bMax));}
    bctx.lineTo(xOf(net.backlog[net.backlog.length-1][0]),g.bottom);
    bctx.closePath();bctx.fill();bctx.globalAlpha=1;
  }
  let pMax=1;
  for(const p of net.ping){pMax=Math.max(pMax,p[1]||0);}
  if(net.ping.length){
    bctx.strokeStyle="#e6a817";bctx.lineWidth=1.2;bctx.beginPath();
    net.ping.forEach((p,i)=>{
      const px=xOf(p[0]),py=fy(l,p[1],pMax);
      if(i===0){bctx.moveTo(px,py);}else{bctx.lineTo(px,py);}
    });
    bctx.stroke();bctx.lineWidth=1;
  }
  const rowTick=(ms,row,color)=>{const px=xOf(ms);bctx.fillStyle=color;bctx.fillRect(px-0.5,g.top+row*6,1.5,5);};
  for(const p of net.skips){rowTick(p[0],0,reasonColor(p[1]));}
  for(const p of net.keyframes){rowTick(p[0],1,"#e6a817");}
  for(const p of net.drops){rowTick(p[0],2,"#cf222e");}
  axisLabels(l,humanBytes(bMax),"0");
}

function drawAxis(){
  bctx.fillStyle=C.dim;
  bctx.font="10px ui-sans-serif,system-ui,sans-serif";
  bctx.textBaseline="top";
  const y=H-PAD_B+6;
  const marks=ticks();
  marks.forEach((ms,i)=>{
    if(i===0){bctx.textAlign="left";}
    else if(i===marks.length-1){bctx.textAlign="right";}
    else{bctx.textAlign="center";}
    bctx.fillText(clockMs(ms),xOf(ms),y);
  });
}

function near(list,t,tol){
  if(!list||!list.length){return null;}
  let lo=0,hi=list.length-1;
  while(lo<hi){const mid=(lo+hi)>>1;if(list[mid][0]<t){lo=mid+1;}else{hi=mid;}}
  let best=list[lo];
  if(lo>0&&Math.abs(list[lo-1][0]-t)<=Math.abs(best[0]-t)){best=list[lo-1];}
  if(tol!=null&&Math.abs(best[0]-t)>tol){return null;}
  return best;
}
function indexNear(list,t){
  if(!list.length){return -1;}
  let lo=0,hi=list.length-1;
  while(lo<hi){const mid=(lo+hi)>>1;if(list[mid]<t){lo=mid+1;}else{hi=mid;}}
  if(lo>0&&Math.abs(list[lo-1]-t)<=Math.abs(list[lo]-t)){lo--;}
  return lo;
}

function tooltip(ms){
  const rows=[];
  const add=(k,v,color)=>{
    if(v==null||v===""){return;}
    rows.push('<div class="tt-row"><span>'+esc(k)+'</span><span'+(color?' style="color:'+color+'"':'')+'>'+esc(v)+'</span></div>');
  };
  rows.push('<div class="tt-time">'+clockMs3(ms)+'</div>');
  const seg=D.apps.find(s=>ms>=s[0]&&ms<=s[1]);
  if(seg){add("app",seg[2]);}
  const fps=near(D.fps,ms);
  if(fps){add("fps",fps[1]);}
  const lat=near(D.lat,ms);
  if(lat){add("glass",fmt(lat[1])+" / "+fmt(lat[2])+" ms");add("e2e",fmt(lat[3])+" ms");}
  const rep=near(REP_SERIES,ms);
  if(rep){add("rep",REP_LABELS[rep[1]]||rep[1]);}
  const sw=near(D.rep.switches,ms,400);
  if(sw){add("switch",sw[1]+"→"+sw[2]+" "+sw[3]);}
  const si=indexNear(D.stages.t,ms);
  if(si>=0){
    rows.push('<div class="tt-sep"></div>');
    D.stages.names.forEach((name,k)=>{
      const v=D.stages.v[k][si];
      if(v!=null){add(name,fmt(v)+" ms");}
    });
  }
  const di=indexNear(D.dirty.t,ms);
  if(di>=0){
    rows.push('<div class="tt-sep"></div>');
    add("area",fmt(D.dirty.a[di]));
    add("tiles",D.dirty.p[di]);
    if(D.dirty.f[di]&1){add("unk","yes","#8250df");}
    if(D.dirty.f[di]&2){add("full","yes","#cf222e");}
  }
  const cur=near(D.cur,ms);
  if(cur){add("cursor",cur[1]);}
  const touch=near(D.touch.move,ms);
  if(touch){add("touch",touch[1]);}
  const backlog=near(D.net.backlog,ms);
  if(backlog){add("backlog",humanBytes(backlog[1]));}
  const ping=near(D.net.ping,ms,2000);
  if(ping){add("ping",fmt(ping[1])+" ms");}
  const skip=near(D.net.skips,ms,500);
  if(skip){add("skip",skip[1],reasonColor(skip[1]));}
  const keyframe=near(D.net.keyframes,ms,500);
  if(keyframe){add("keyframe",keyframe[1]);}
  return rows.join("");
}

function drawHover(px){
  octx.clearRect(0,0,W,H);
  if(px==null||px<PAD_L||px>W-PAD_R){tip.style.display="none";return;}
  const ms=msAt(px);
  octx.strokeStyle=C.fg;octx.globalAlpha=0.5;octx.lineWidth=1;
  octx.beginPath();octx.moveTo(px,PAD_T);octx.lineTo(px,H-PAD_B);octx.stroke();
  octx.globalAlpha=1;
  tip.innerHTML=tooltip(ms);
  tip.style.display="block";
  const tw=tip.offsetWidth||240,th=tip.offsetHeight||140;
  let left=px+16;
  if(left+tw>W-4){left=px-tw-16;}
  tip.style.left=Math.max(0,left)+"px";
  tip.style.top=Math.max(0,Math.min(H-th-4,PAD_T+8))+"px";
}

function drawSelection(){
  octx.clearRect(0,0,W,H);
  if(!drag){return;}
  const a=Math.min(drag.a,drag.b),b=Math.max(drag.a,drag.b);
  octx.fillStyle=C.fg;octx.globalAlpha=0.12;
  octx.fillRect(a,PAD_T,b-a,H-PAD_B-PAD_T);
  octx.globalAlpha=0.5;
  octx.strokeStyle=C.fg;
  octx.strokeRect(a+0.5,PAD_T,b-a-1,H-PAD_B-PAD_T);
  octx.globalAlpha=1;
}

wrap.addEventListener("mousedown",event=>{
  const r=wrap.getBoundingClientRect();
  const px=event.clientX-r.left,py=event.clientY-r.top;
  if(px<PAD_L||px>W-PAD_R||py>H-PAD_B){return;}
  drag={a:px,b:px};
  tip.style.display="none";
  event.preventDefault();
});

window.addEventListener("mousemove",event=>{
  const r=wrap.getBoundingClientRect();
  const px=event.clientX-r.left,py=event.clientY-r.top;
  if(drag){
    drag.b=px;
    drawSelection();
    return;
  }
  if(px<PAD_L||px>W-PAD_R||py<0||py>H-PAD_B){
    hoverPx=null;
    octx.clearRect(0,0,W,H);
    tip.style.display="none";
    return;
  }
  hoverPx=px;
  drawHover(px);
});

window.addEventListener("mouseup",event=>{
  if(!drag){return;}
  const r=wrap.getBoundingClientRect();
  const px=event.clientX-r.left;
  const a=Math.min(drag.a,px),b=Math.max(drag.a,px);
  drag=null;
  octx.clearRect(0,0,W,H);
  if(b-a>6){
    const low=Math.max(D.startMs,msAt(a));
    const high=Math.min(D.endMs,msAt(b));
    if(high-low>50){
      x0=low;x1=high;
      hoverPx=null;
      drawBase();
      return;
    }
  }
  drawHover(px);
});

wrap.addEventListener("dblclick",()=>{
  x0=D.startMs;x1=D.endMs;hoverPx=null;
  drawBase();
});

wrap.addEventListener("mouseleave",()=>{
  hoverPx=null;
  octx.clearRect(0,0,W,H);
  tip.style.display="none";
});

window.addEventListener("resize",drawBase);
if(media.addEventListener){media.addEventListener("change",drawBase);}
drawBase();
})();
""".strip()

if __name__ == "__main__":
    sys.exit(main())
