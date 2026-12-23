#!/usr/bin/env python3
"""Generates docs/test-vectors/regions-v1.json: the contract between the Blood engine, the
Blood tablet decoder and the Kotlin parser for lossless regions
(docs/specs/01-lossless-regions.md §3.1, §4.4, §8).

    python3 tools/gen_region_vectors.py            # writes the JSON
    python3 tools/gen_region_vectors.py --check    # exit 1 if the JSON is stale

Sections:
  pattern       how to synthesise the test pixels: R=(7x+3y)&255, G=(x^y)&255, B=(x*y+11)&255
  messages      raw-codec REGION payloads. The Blood encoder must ENCODE them byte for byte
                from (pts, flags, codec, rects, chunkRawBytes, pattern). Kotlin must parse
                them. The Blood decoder must decode them to rgbaSha256 (rects in order,
                row-major, RGBA, A=255).
  zstdMessages  zstd payloads (made with the zstd CLI, level 1). Everyone decodes and checks
                rgbaSha256. Encoder byte equality across zstd builds is NOT required.
  lz4Messages   LZ4 block payloads (literal-only blocks, a valid LZ4 block). Decode + sha.
  invalid       payloads that must be rejected. stage "parse": the header/rect/chunk rules,
                which Kotlin parseRegion and the Blood parser reject.
                stage "decode": only fail at decompression (the Blood decoder).
  planner       step sequences for RegionPlanner (tools/region_planner.py is the reference).
  copyMessages  REGIONs with the copy layout and fine rects (spec 04 §4), raw codec. The
                Blood encoder must encode them byte for byte (rect pixels from patternNext);
                parsers must accept them; applying copies (snapshot) then rects to a canvas
                filled with `pattern` must give canvasRgbaSha256.
  copyInvalid   copy-layout payloads that must be rejected (copyEnabled says whether copy was
                negotiated for that parse).
  copyPlanner   fineRects / copyRects / probePositions / voteShifts cases
                (tools/region_copy.py is the reference).
  rate          step sequences for RateGovernor (tools/region_planner.py is the reference).
  displayHz     rows of the §3 enable condition, with the display rate it produces.
  linkMeter / bucket / settle / budget / rung
                the Wi-Fi link budget (`tools/link_budget.py` is the reference).

Requires the `zstd` CLI (brew install zstd) to generate; --check needs it too.
"""
import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from region_planner import (  # noqa: E402
    DEFER,
    FAST,
    PROCESS,
    SLOW,
    RateGovernor,
    RegionPlanner,
    display_hz,
)
import region_copy as rc  # noqa: E402
import link_budget as lb  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(REPO, "docs", "test-vectors", "regions-v1.json")

RAW, ZSTD, LZ4 = 0, 1, 2
MAX_CHUNK_RAW = 1 << 20


def pixel(x, y):
    return ((7 * x + 3 * y) & 255, (x ^ y) & 255, (x * y + 11) & 255)


def rects_rgb(rects):
    out = bytearray()
    for (x, y, w, h) in rects:
        for yy in range(y, y + h):
            for xx in range(x, x + w):
                out += bytes(pixel(xx, yy))
    return bytes(out)


def pixel_next(x, y):
    return ((5 * x + 11 * y) & 255, (x + 3 * y) & 255, ((7 * x) ^ y) & 255)


def rects_rgb_next(rects):
    out = bytearray()
    for (x, y, w, h) in rects:
        for yy in range(y, y + h):
            for xx in range(x, x + w):
                out += bytes(pixel_next(xx, yy))
    return bytes(out)


def canvas_rgb(w, h):
    out = bytearray()
    for y in range(h):
        for x in range(w):
            out += bytes(pixel(x, y))
    return out


def rgba_sha(rgb):
    rgba = bytearray()
    for i in range(0, len(rgb), 3):
        rgba += rgb[i:i + 3] + b"\xff"
    return hashlib.sha256(rgba).hexdigest()


def split(raw, chunk):
    return [raw[i:i + chunk] for i in range(0, len(raw), chunk)] or [b""]


def zstd_compress(data, content_size=True):
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "in")
        with open(src, "wb") as f:
            f.write(data)
        if content_size:
            cmd = ["zstd", "-q", "-1", "-c", src]
            return subprocess.run(cmd, check=True, capture_output=True).stdout
        with open(src, "rb") as f:
            return subprocess.run(["zstd", "-q", "-1", "-c", "--no-content-size"], stdin=f,
                                  check=True, capture_output=True).stdout


def lz4_literal_block(data):
    """A valid LZ4 block made of one final literal-only sequence."""
    n = len(data)
    token = (min(n, 15) << 4)
    out = bytearray([token])
    if n >= 15:
        rest = n - 15
        while rest >= 255:
            out.append(255)
            rest -= 255
        out.append(rest)
    out += data
    return bytes(out)


def build(pts, flags, codec, rects, chunks):
    """chunks: list of (rawLen, compressed bytes)."""
    out = bytearray(struct.pack(">QBBH", pts, flags, codec, len(rects)))
    for r in rects:
        out += struct.pack(">HHHH", *r)
    out += struct.pack(">H", len(chunks))
    for raw_len, comp in chunks:
        out += struct.pack(">II", raw_len, len(comp))
    for _, comp in chunks:
        out += comp
    return bytes(out)


def encode(pts, flags, codec, rects, chunk_raw, zstd_content_size=True):
    raw = rects_rgb(rects)
    parts = split(raw, chunk_raw)
    if codec == RAW:
        chunks = [(len(p), p) for p in parts]
    elif codec == ZSTD:
        chunks = [(len(p), zstd_compress(p, zstd_content_size)) for p in parts]
    else:
        chunks = [(len(p), lz4_literal_block(p)) for p in parts]
    return build(pts, flags, codec, rects, chunks), raw


MESSAGE_CASES = [
    dict(name="one block", canvasW=192, canvasH=128, ptsUs=1000, flags=0,
         rects=[[0, 0, 64, 64]], chunkRawBytes=262144),
    dict(name="two rects, chunks split mid-pixel", canvasW=192, canvasH=128, ptsUs=16667, flags=0,
         rects=[[64, 0, 128, 64], [0, 64, 64, 64]], chunkRawBytes=1000),
    dict(name="refresh with edge rects", canvasW=136, canvasH=72, ptsUs=33334, flags=1,
         rects=[[0, 0, 136, 64], [0, 64, 136, 8]], chunkRawBytes=10000),
    dict(name="free rect order, edge column, large pts", canvasW=136, canvasH=72,
         ptsUs=(1 << 40) + 5, flags=0, rects=[[128, 0, 8, 64], [0, 0, 64, 64]],
         chunkRawBytes=262144),
]


def messages(codec, **kw):
    out = []
    for case in MESSAGE_CASES:
        payload, raw = encode(case["ptsUs"], case["flags"], codec,
                              [tuple(r) for r in case["rects"]], case["chunkRawBytes"], **kw)
        v = dict(case)
        v["codec"] = codec
        v["rawBytes"] = len(raw)
        v["payloadHex"] = payload.hex()
        v["rgbaSha256"] = rgba_sha(raw)
        out.append(v)
    return out


def invalid_vectors():
    # A short canvas (136x8) keeps payloads small: rects ending at the bottom edge may be 8 high.
    W, H = 136, 8
    one = (0, 0, 64, 8)
    raw1 = rects_rgb([one])
    good = [(len(raw1), raw1)]
    cases = []

    def add(name, payload, stage="parse", canvas=(W, H), max_raw=W * H * 3):
        cases.append(dict(name=name, stage=stage, canvasW=canvas[0], canvasH=canvas[1],
                          maxRawBytes=max_raw, payloadHex=payload.hex()))

    def msg(rects, codec=RAW):
        raw = rects_rgb(rects)
        return build(1, 0, codec, rects, [(len(raw), raw)])

    valid = build(1, 0, RAW, [one], good)
    add("header shorter than 12 bytes", valid[:11])
    add("truncated rect table", valid[:12 + 4])
    add("truncated chunk table", valid[:12 + 8 + 2 + 4])
    add("unknown codec 3", build(1, 0, 3, [one], good))
    add("rectCount 0", build(1, 0, RAW, [], good))
    add("rectCount 2049", struct.pack(">QBBH", 1, 0, RAW, 2049) + b"\x00" * (8 * 2049 + 2))
    add("x not block aligned", msg([(32, 0, 64, 8)]))
    add("y not block aligned", msg([(0, 4, 64, 4)]))
    add("w not multiple of 64 away from the right edge", msg([(0, 0, 32, 8)]))
    add("h not multiple of 64 away from the bottom edge", msg([(0, 0, 64, 4)]))
    add("rect past the right edge", build(1, 0, RAW, [(128, 0, 64, 8)], good))
    add("rect past the bottom edge", build(1, 0, RAW, [(0, 8, 64, 8)], good))
    add("zero width", build(1, 0, RAW, [(0, 0, 0, 8)], [(0, b"")]))
    add("overlapping rects", msg([(0, 0, 128, 8), (64, 0, 64, 8)]))
    add("chunkCount 0", build(1, 0, RAW, [one], []))
    add("chunkCount 65", build(1, 0, RAW, [one], [(len(raw1) // 64, raw1[:len(raw1) // 64])] * 64
                                              + [(0, b"")]))
    add("sum rawLen differs from pixels", build(1, 0, RAW, [one], [(len(raw1) - 3, raw1[:-3])]))
    add("sum compLen differs from data length (trailing byte)", valid + b"\x00")
    add("sum compLen differs from data length (short data)", valid[:-1])
    add("raw codec with compLen != rawLen",
        bytes(struct.pack(">QBBH", 1, 0, RAW, 1) + struct.pack(">HHHH", *one) + struct.pack(">H", 1)
              + struct.pack(">II", len(raw1), len(raw1) - 1)) + raw1[:-1])
    big = (0, 0, 1024, 384)
    rawbig = 1024 * 384 * 3  # 1,179,648 > 1 MiB in one chunk
    add("chunk rawLen over 1 MiB",
        bytes(struct.pack(">QBBH", 1, 0, ZSTD, 1) + struct.pack(">HHHH", *big) + struct.pack(">H", 1)
              + struct.pack(">II", rawbig, 4)) + b"\x00" * 4, canvas=(1024, 384), max_raw=1024 * 384 * 3)
    add("total raw over maxRawBytes", valid, max_raw=len(raw1) - 1)

    zgood = zstd_compress(raw1)
    corrupt = bytearray(zgood)
    corrupt[len(corrupt) // 2] ^= 0xFF
    corrupt[-1] ^= 0xFF
    add("zstd chunk corrupted", build(1, 0, ZSTD, [one], [(len(raw1), bytes(corrupt))]), stage="decode")
    zhalf = zstd_compress(raw1[:len(raw1) // 2])
    add("zstd chunk decompresses shorter than rawLen",
        build(1, 0, ZSTD, [one], [(len(raw1), zhalf)]), stage="decode")
    zlong = zstd_compress(raw1 + b"\x00" * 30)
    add("zstd chunk decompresses longer than rawLen",
        build(1, 0, ZSTD, [one], [(len(raw1), zlong)]), stage="decode")
    add("lz4 block truncated",
        build(1, 0, LZ4, [one], [(len(raw1), lz4_literal_block(raw1)[:-10])]), stage="decode")
    return cases


def planner_case(name, config, script, expect_checks=None):
    """script: list of ops. observe/decide/settleDue get 'expect' filled from the reference."""
    p = RegionPlanner(config["blocksX"], config["blocksY"], config["hotMin"], config["settleUs"],
                      config["budgetBytes"], config["videoBytesPerBlock"], config["hotBlocksMax"],
                      config["exclusive"], config.get("stickyMin"))
    steps = []
    last = None
    for op in script:
        kind = op["op"]
        step = dict(op)
        if kind == "observe":
            s, h, c = p.observe(op["changed"], op["nowUs"])
            last = (s, h, c)
            step["expect"] = {"sticky": sorted(s), "hotNew": sorted(h), "cold": sorted(c)}
        elif kind == "decide":
            s, h, c = last
            lossless, video = p.decide(s, h, op["hotNewBytes"], c, op["coldBytes"])
            step["expect"] = {"lossless": sorted(lossless), "video": sorted(video)}
            last = (lossless, video)
        elif kind == "commitDecided":
            # Convenience for the generator only; written out as an explicit commit.
            lossless, video = last
            step = {"op": "commit", "lossless": sorted(lossless), "video": sorted(video)}
            p.commit(lossless, video)
        elif kind == "commit":
            p.commit(op["lossless"], op["video"])
        elif kind == "settleDue":
            step["expect"] = sorted(p.settle_due(op["nowUs"]))
        elif kind == "reset":
            p.reset()
        else:
            raise ValueError(kind)
        steps.append(step)
    case = {"name": name, "config": config, "steps": steps}
    if expect_checks:
        expect_checks(steps)
    return case


def frame(changed, now, hot_bytes, cold_bytes):
    return [{"op": "observe", "changed": changed, "nowUs": now},
            {"op": "decide", "hotNewBytes": hot_bytes, "coldBytes": cold_bytes},
            {"op": "commitDecided"}]


def cfg(vbb=2048, budget=262_144, settle=100_000, hot_max=None, exclusive=False, sticky_min=None):
    config = {"blocksX": 6, "blocksY": 4, "hotMin": 5, "settleUs": settle, "budgetBytes": budget,
              "videoBytesPerBlock": vbb, "hotBlocksMax": hot_max, "exclusive": exclusive}
    if sticky_min is not None:
        config["stickyMin"] = sticky_min  # only when set: earlier cases stay byte-identical
    return config


def planner_vectors():
    P = 8333
    cases = []

    # Video onset: 4 blocks change every frame, incompressible. Cold (lossless) until the 5th
    # frame, then video, then sticky; quiet for settleUs -> settle due -> back to region.
    script = []
    vid = [0, 1, 6, 7]
    for f in range(8):
        script += frame(vid, f * P, 4 * 5000, 4 * 5000)
    last = 7 * P
    script += [{"op": "settleDue", "nowUs": last + 99_999},
               {"op": "settleDue", "nowUs": last + 100_000},
               {"op": "commit", "lossless": vid, "video": []},
               {"op": "settleDue", "nowUs": last + 200_000}]

    def check_onset(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        assert decides[3]["expect"]["video"] == [], decides[3]
        assert decides[4]["expect"]["video"] == vid, decides[4]
        obs = [s for s in steps if s["op"] == "observe"]
        assert obs[5]["expect"]["sticky"] == vid, obs[5]
        settles = [s for s in steps if s["op"] == "settleDue"]
        assert settles[0]["expect"] == [] and settles[1]["expect"] == vid and settles[2]["expect"] == []
    cases.append(planner_case("video onset, sticky, settle", cfg(), script, check_onset))

    # Typing beside a playing video: block 20 changes every 4th frame with ~400 B; it never gets
    # 5 changes in 8 frames, so it stays cold -> lossless while the video blocks go video.
    script = []
    for f in range(12):
        changed = [0, 1] + ([20] if f % 4 == 0 else [])
        cold_bytes = (400 if f % 4 == 0 else 0)
        hot_bytes = 2 * 6000 if f >= 4 else 0
        if f < 4:
            cold_bytes += 2 * 6000
        script += frame(changed, f * P, hot_bytes, cold_bytes)

    def check_typing(steps):
        for s in steps:
            if s["op"] == "decide":
                assert 20 not in s["expect"]["video"], s
    cases.append(planner_case("typing beside video stays lossless", cfg(), script, check_typing))

    # Hot but compressible (text drag, 1500 B/block): stays lossless.
    script = []
    for f in range(7):
        script += frame([2, 3, 8, 9], f * P, 4 * 1500 if f >= 4 else 0, 0 if f >= 4 else 4 * 1500)

    def check_drag(steps):
        for s in steps:
            if s["op"] == "decide":
                assert s["expect"]["video"] == [], s
    cases.append(planner_case("hot but compressible stays lossless", cfg(), script, check_drag))

    # Exactly at the threshold (2048 B/block) is lossless; one byte more is video.
    script = frame([5], 0, 0, 100) * 1
    for f in range(1, 5):
        script += frame([5], f * P, 2048 if f == 4 else 0, 0 if f == 4 else 100)
    script += frame([4], 5 * P, 0, 100)
    for f in range(6, 10):
        script += frame([4], f * P, 2049 if f == 9 else 0, 0 if f == 9 else 100)

    def check_threshold(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        assert decides[4]["expect"] == {"lossless": [5], "video": []}, decides[4]
        assert decides[9]["expect"] == {"lossless": [], "video": [4]}, decides[9]
    cases.append(planner_case("video threshold is strictly greater", cfg(), script, check_threshold))

    # Over budget: a big change (12 blocks, 300 KB) goes video; the next frame they're sticky.
    big = list(range(12))
    script = frame(big, 0, 0, 300_000) + frame(big, P, 0, 0)
    script += [{"op": "settleDue", "nowUs": P + 100_000}]

    def check_budget(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        assert decides[0]["expect"]["video"] == big, decides[0]
        obs = [s for s in steps if s["op"] == "observe"]
        assert obs[1]["expect"]["sticky"] == big
    cases.append(planner_case("over budget goes video then settles", cfg(), script, check_budget))

    # Budget is strict too: exactly budgetBytes stays lossless.
    script = frame([0], 0, 0, 65_536) + frame([1], P, 0, 65_537)

    def check_wifi(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        assert decides[0]["expect"]["video"] == [] and decides[1]["expect"]["video"] == [1]
    cases.append(planner_case("wifi budget boundary", cfg(budget=65_536, settle=200_000), script, check_wifi))

    # Stage 1A: classification off (videoBytesPerBlock null). Incompressible hot blocks stay
    # lossless; only the budget sends anything to video.
    script = []
    for f in range(7):
        script += frame(vid, f * P, 4 * 9000 if f >= 4 else 0, 0 if f >= 4 else 4 * 9000)
    script += frame(big, 7 * P, 0, 400_000)

    def check_1a(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        for d in decides[:7]:
            assert d["expect"]["video"] == [], d
        assert decides[7]["expect"]["video"] == big
    cases.append(planner_case("stage 1A: no classification, budget only", cfg(vbb=None), script, check_1a))

    # Reset clears owners and history.
    script = frame(big, 0, 0, 300_000) + [{"op": "reset"}] + frame(big, P, 0, 1000)

    def check_reset(steps):
        obs = [s for s in steps if s["op"] == "observe"]
        assert obs[1]["expect"]["sticky"] == [] and obs[1]["expect"]["cold"] == big
    cases.append(planner_case("reset", cfg(), script, check_reset))

    # Mixed split on one frame: sticky + hotNew(video) + cold together.
    script = []
    for f in range(5):
        script += frame([0, 1], f * P, 2 * 8000 if f == 4 else 0, 0 if f == 4 else 2 * 8000)
    script += frame([0, 1, 2, 23], 5 * P, 0, 900)
    cases.append(planner_case("sticky and cold on the same frame", cfg(), script))

    # Hot-area cap: the whole canvas animates but compresses to almost nothing (full-screen
    # video under stage 1A). Cold frames go lossless; once hot, 24 > hotBlocksMax=10 sends the
    # set to video despite the tiny byte count. A hot set of exactly 10 stays lossless.
    every = list(range(24))
    script = []
    for f in range(6):
        script += frame(every, f * P, 24 * 30 if f >= 4 else 0, 0 if f >= 4 else 24 * 30)
    ten = list(range(10))
    script += [{"op": "reset"}]
    for f in range(5):
        script += frame(ten, (6 + f) * P, 10 * 30 if f == 4 else 0, 0 if f == 4 else 10 * 30)

    def check_hot_max(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        for d in decides[:4]:
            assert d["expect"]["video"] == [], d
        assert decides[4]["expect"] == {"lossless": [], "video": every}, decides[4]
        assert decides[5]["expect"]["video"] == every, decides[5]
        assert decides[10]["expect"] == {"lossless": ten, "video": []}, decides[10]
    cases.append(planner_case("hot-area cap sends a large hot set to video",
                              cfg(vbb=None, hot_max=10), script, check_hot_max))

    # One capture, one path (exclusive): full-screen video goes video through the hot cap while
    # block 23 changes for the first time (cold). Without exclusive it would be a REGION beside
    # the video frame of the same capture; with exclusive it rides the video frame. A capture
    # with no video keeps its cold blocks lossless.
    vid10 = list(range(10))
    script = []
    for f in range(5):
        script += frame(vid10, f * P, 10 * 30 if f == 4 else 0, 0 if f == 4 else 10 * 30)
    script += frame(vid10 + [23], 5 * P, 0, 400)          # sticky + cold
    script += [{"op": "settleDue", "nowUs": 5 * P + 100_000},
               {"op": "commit", "lossless": vid10 + [23], "video": []}]
    script += frame([23], 5 * P + 120_000, 0, 400)         # no video in this capture

    def check_exclusive(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        for d in decides[:4]:
            assert d["expect"] == {"lossless": vid10, "video": []}, d
        assert decides[4]["expect"] == {"lossless": [], "video": vid10}, decides[4]
        assert decides[5]["expect"] == {"lossless": [], "video": vid10 + [23]}, decides[5]
        assert decides[6]["expect"] == {"lossless": [23], "video": []}, decides[6]
    cases.append(planner_case("one capture, one path: video takes the capture's cold blocks",
                              cfg(vbb=None, hot_max=5, exclusive=True), script, check_exclusive))

    # Sticky latch (bug 2, 2026-12-06): after a big change goes video, block 0 keeps changing
    # every capture (a spinner) and block 23 is typing. Without stickyMin, block 0 never settles
    # and exclusive takes the typing to video on every capture. With stickyMin 3, a large sticky
    # set (10 blocks) stays video, but a lone sticky block is released to hot/cold, so the
    # spinner and the typing go lossless together.
    script = []
    for f in range(5):
        script += frame(vid10, f * P, 10 * 30 if f == 4 else 0, 0 if f == 4 else 10 * 30)
    script += frame(vid10, 5 * P, 0, 0)                   # 10 sticky: still video
    script += frame([0, 23], 6 * P, 30, 400)              # 1 sticky: released
    script += frame([0], 7 * P, 30, 0)
    script += frame([0, 23], 8 * P, 30, 400)

    def check_latch(steps):
        decides = [s for s in steps if s["op"] == "decide"]
        assert decides[4]["expect"] == {"lossless": [], "video": vid10}, decides[4]
        assert decides[5]["expect"] == {"lossless": [], "video": vid10}, decides[5]
        assert decides[6]["expect"] == {"lossless": [0, 23], "video": []}, decides[6]
        assert decides[7]["expect"] == {"lossless": [0], "video": []}, decides[7]
        assert decides[8]["expect"] == {"lossless": [0, 23], "video": []}, decides[8]
    cases.append(planner_case("sticky latch: a small sticky set is released, typing stays lossless",
                              cfg(vbb=None, hot_max=5, exclusive=True, sticky_min=3), script,
                              check_latch))
    return cases


COPY_MESSAGE_CASES = [
    dict(name="scroll up 37 rows with the exposed strip as a fine rect", canvasW=192, canvasH=128,
         ptsUs=5000, copies=[[0, 37, 0, 0, 192, 91]], rects=[[0, 91, 192, 37]], chunkRawBytes=10000),
    dict(name="copy only", canvasW=192, canvasH=128, ptsUs=5001,
         copies=[[64, 0, 0, 64, 64, 64]], rects=[], chunkRawBytes=262144),
    dict(name="snapshot: a source overlaps an earlier destination; height-1 rects",
         canvasW=192, canvasH=128, ptsUs=5002,
         copies=[[0, 0, 64, 0, 64, 40], [64, 0, 128, 0, 64, 40]],
         rects=[[0, 100, 64, 1], [0, 127, 192, 1]], chunkRawBytes=100),
    dict(name="window move by (-23, +11) with an edge-column fine rect", canvasW=136, canvasH=72,
         ptsUs=(1 << 40) + 9, copies=[[30, 5, 7, 16, 90, 40]], rects=[[128, 5, 8, 3]],
         chunkRawBytes=262144),
]


def copy_messages():
    out = []
    for case in COPY_MESSAGE_CASES:
        copies = [tuple(c) for c in case["copies"]]
        rects = [tuple(r) for r in case["rects"]]
        raw = rects_rgb_next(rects)
        chunks = [] if not rects else [(len(p), p) for p in split(raw, case["chunkRawBytes"])]
        payload = rc.build_copy_message(case["ptsUs"], 2, RAW, copies, rects, chunks)
        canvas = canvas_rgb(case["canvasW"], case["canvasH"])
        rc.apply_region(canvas, case["canvasW"], copies, rects, raw)
        v = dict(case)
        v.update(flags=2, codec=RAW, rawBytes=len(raw), payloadHex=payload.hex(),
                 rgbaSha256=rgba_sha(raw), canvasRgbaSha256=rgba_sha(bytes(canvas)))
        out.append(v)
    return out


def copy_invalid_vectors():
    W, H = 192, 128
    cases = []

    def add(name, payload, copy_enabled=True):
        cases.append(dict(name=name, stage="parse", canvasW=W, canvasH=H, maxRawBytes=W * H * 3,
                          copyEnabled=copy_enabled, payloadHex=payload.hex()))

    def msg(copies, rects, flags=2):
        raw = rects_rgb_next(rects)
        chunks = [(len(raw), raw)] if rects else []
        return rc.build_copy_message(1, flags, RAW, copies, rects, chunks)

    ok_copy = (0, 37, 0, 0, 192, 91)
    ok_rect = (0, 91, 192, 37)
    valid = msg([ok_copy], [ok_rect])
    add("bit 1 without copy negotiated", valid, copy_enabled=False)
    add("copyCount 0", msg([], [ok_rect]))
    add("copyCount 65", struct.pack(">QBBH", 1, 2, RAW, 65) + struct.pack(">HHHHHH", 0, 0, 0, 0, 1, 1) * 65
        + struct.pack(">HH", 0, 0))
    add("truncated copy table", valid[:12 + 6])
    add("copy source past the right edge", msg([(150, 0, 0, 0, 64, 10)], []))
    add("copy destination past the bottom edge", msg([(0, 0, 0, 100, 64, 40)], []))
    add("copy of zero width", msg([(0, 0, 10, 10, 0, 5)], []))
    add("overlapping copy destinations", msg([(0, 0, 0, 50, 64, 20), (100, 0, 32, 60, 64, 20)], []))
    add("refresh bit with copies", msg([ok_copy], [ok_rect], flags=3))
    add("rectCount 0 without bit 1", rc.build_copy_message(1, 0, RAW, [], [], []))
    add("rectCount 0 with a chunk", rc.build_copy_message(1, 2, RAW, [ok_copy], [], [(0, b"")]))
    add("rects but chunkCount 0", rc.build_copy_message(1, 2, RAW, [ok_copy], [ok_rect], []))
    add("fine rects overlap on the segment grid", msg([ok_copy], [(0, 10, 64, 5), (0, 12, 64, 5)]))
    add("fine rect x not block aligned", msg([ok_copy], [(32, 3, 64, 2)]))
    add("fine rect w not a multiple of 64 away from the right edge", msg([ok_copy], [(0, 3, 32, 2)]))
    add("fine rect of zero height", rc.build_copy_message(1, 2, RAW, [ok_copy], [(0, 3, 64, 0)], [(0, b"")]))
    add("unaligned y without copy negotiated",
        build(1, 0, RAW, [(0, 3, 64, 2)], [(64 * 2 * 3, rects_rgb_next([(0, 3, 64, 2)]))]),
        copy_enabled=False)
    return cases


def copy_planner_vectors():
    cases = []

    def fine(name, bx, by, w, h, segs, blocks, gap=3, max_rects=2048):
        cases.append(dict(fn="fineRects", name=name, blocksX=bx, blocksY=by, canvasW=w, canvasH=h,
                          segments=sorted(segs), blocks=sorted(blocks), gapRows=gap,
                          maxRects=max_rects,
                          expect=[list(r) for r in rc.fine_rects(set(segs), set(blocks), bx, by, w,
                                                                h, gap, max_rects)]))

    seg = lambda y, c, bx: y * bx + c  # noqa: E731
    # 3x2 blocks on 192x128.
    fine("one block, rows 10..20", 3, 2, 192, 128, [seg(y, 1, 3) for y in range(10, 21)], [1])
    fine("two columns with the same rows merge", 3, 2, 192, 128,
         [seg(y, c, 3) for y in range(5, 9) for c in (0, 1)], [0, 1])
    fine("gap of 3 rows is bridged, 4 is not", 3, 2, 192, 128,
         [seg(y, 0, 3) for y in (0, 1, 5, 6, 11)], [0])
    fine("a gap crossing a block boundary inside the group is bridged", 3, 2, 192, 128,
         [seg(62, 2, 3), seg(63, 2, 3), seg(65, 2, 3)], [2, 5])
    fine("a segment in a block outside the group is dropped, so nothing is bridged", 3, 2, 192, 128,
         [seg(62, 2, 3), seg(65, 2, 3)], [2])
    fine("segments outside the group are ignored", 3, 2, 192, 128,
         [seg(3, 0, 3), seg(3, 1, 3)], [1])
    fine("more rects than maxRects falls back to merged block rects", 3, 2, 192, 128,
         [seg(y, c, 3) for (y, c) in ((0, 0), (10, 1), (20, 2), (70, 0), (80, 1))],
         [0, 1, 2, 3, 4], gap=0, max_rects=2)
    fine("edge column 8 px wide on a 136 px canvas", 3, 2, 136, 72,
         [seg(y, 2, 3) for y in range(5, 8)] + [seg(y, 1, 3) for y in range(5, 8)], [1, 2])
    fine("different row ranges per column do not merge", 3, 2, 192, 128,
         [seg(y, 0, 3) for y in range(0, 10)] + [seg(y, 1, 3) for y in range(0, 12)], [0, 1])

    def copies(name, bx, w, h, segs, shift):
        r = rc.copy_rects(set(segs), shift, bx, w, h)
        cases.append(dict(fn="copyRects", name=name, blocksX=bx, canvasW=w, canvasH=h,
                          segments=sorted(segs), shift=list(shift),
                          expect=None if r is None else [list(c) for c in r]))

    copies("scroll up 37 rows, full width", 3, 192, 128,
           [seg(y, c, 3) for y in range(0, 91) for c in range(3)], (0, -37))
    copies("window move with a hole", 3, 192, 128,
           [seg(y, c, 3) for y in range(20, 60) for c in (0, 1, 2) if not (c == 1 and 30 <= y < 40)],
           (-23, 11))
    copies("65 runs is too many", 1, 64, 192, [seg(y, 0, 1) for y in range(0, 130, 2)], (0, 5))

    def probes(name, bx, w, h, blocks, limit=512):
        cases.append(dict(fn="probePositions", name=name, blocksX=bx, canvasW=w, canvasH=h,
                          blocks=sorted(blocks), limit=limit,
                          expect=[list(p) for p in rc.probe_positions(set(blocks), bx, w, h, limit)]))

    probes("edge column and short bottom row are skipped where the window does not fit",
           3, 136, 72, [0, 1, 2, 3, 4, 5])
    probes("subsampled to the limit", 4, 256, 256, list(range(16)), limit=10)

    def vote(name, prb, matches):
        cases.append(dict(fn="voteShifts", name=name, probes=[list(p) for p in prb],
                          matches=[list(m) for m in matches],
                          expect=rc.vote_shifts(prb, matches)))

    # 20 probes on a scroll by dy=-37 (content moved up): probe at (x, y) matches ref (x, y+37).
    prb = [(64 * (i % 3), 16 + 32 * i, 1000 + i, False) for i in range(20)]
    m = [(p[0], p[1] + 37, i) for i, p in enumerate(prb)]
    vote("clean scroll", prb, m)
    prb2 = prb + [(0, 900, 5555, True), (64, 901, 1003, False)]  # uniform probe; duplicate hash
    m2 = m + [(0, 950, 20), (64, 950, 21), (5, 5, 21)]
    vote("uniform and duplicate-hash probes are dropped", prb2, m2)
    m3 = m + [(p[0] + 23, p[1] - 11, i) for i, p in enumerate(prb[:10])]
    vote("two candidates, ranked by votes", prb, m3)
    m4 = [(p[0], p[1] + 37, i) for i, p in enumerate(prb[:10])] + \
         [(p[0], p[1] - 37, i + 10) for i, p in enumerate(prb[10:])]
    vote("tie broken by dy", prb, m4)
    m5 = m + [(p[0] + k, p[1] + 37, i) for i, p in enumerate(prb[:5]) for k in (1, 2, 3, 4)]
    vote("probes with more than 4 matches do not vote", prb, m5)
    vote("too few votes", prb[:5], m[:5])
    return cases


def meter_config(**over):
    config = dict(lb.DEFAULT_LINK_METER_CONFIG)
    config.update(over)
    return config


def meter_case(name, config, script, check=None, start_us=0):
    meter = lb.LinkMeter(config, start_us)
    steps = []
    for op in script:
        step = dict(op)
        kind = op["op"]
        if kind == "send":
            meter.on_send_done(op["bytes"], op["startUs"], op["doneUs"], op["waited"])
        elif kind == "rtt":
            meter.on_rtt(op["ms"], op["nowUs"])
        elif kind == "tick":
            meter.tick(op["nowUs"])
        else:
            raise ValueError(kind)
        step["expectBps"] = meter.bps
        steps.append(step)
    if check:
        check(steps)
    case = {"name": name, "config": config, "steps": steps}
    if start_us:
        case["startUs"] = start_us
    return case


def send(bytes, start, done, waited):
    return {"op": "send", "bytes": bytes, "startUs": start, "doneUs": done, "waited": waited}


def rtt(ms, now):
    return {"op": "rtt", "ms": ms, "nowUs": now}


def tick(now):
    return {"op": "tick", "nowUs": now}


def link_meter_vectors():
    cases = []

    case = [send(200_000, 0, 0, False), send(200_000, 1_000, 1_000, False), tick(250_000)]

    def check_instant(steps):
        assert all(s["expectBps"] == 5_000_000 for s in steps), steps

    cases.append(meter_case("instant completions give no sample", meter_config(), case, check_instant))

    case = [send(2_000_000, 0, 60_000, True), send(5_000_000, 60_000, 61_000, False), tick(250_000)]

    def check_busy(steps):
        assert abs(steps[-1]["expectBps"] - 13_500_000) < 1, steps[-1]

    cases.append(meter_case("busy window gives the sample, unwaited bytes ignored",
                            meter_config(), case, check_busy))

    case = [send(1_000_000, 0, 19_000, True), tick(250_000)]

    def check_short(steps):
        assert steps[-1]["expectBps"] == 5_000_000, steps[-1]

    cases.append(meter_case("busy under 20 ms gives no sample", meter_config(), case, check_short))

    case = [tick(1_000_000), tick(2_000_000), tick(3_000_000), tick(4_000_000)]

    def check_app_limited_idle(steps):
        # No demand, so no goodput: growth must not lift L above the initial (spec 06 R4b).
        assert all(s["expectBps"] == 5_000_000 for s in steps), steps

    cases.append(meter_case("app-limited: no growth above the initial with no demand",
                            meter_config(), case, check_app_limited_idle))

    case = []
    for w in range(1, 49):  # 12 s of 2 MB per 250 ms window: 8 MB/s delivered
        case.append(send(2_000_000, (w - 1) * 250_000, w * 250_000, False))
        case.append(tick(w * 250_000))

    def check_app_limited_growth(steps):
        peaks = [s["expectBps"] for s in steps if s["op"] == "tick"]
        assert peaks[0] == 5_000_000, peaks[0]
        assert all(p <= 12_000_000 for p in peaks), max(peaks)
        assert peaks[-1] == 12_000_000, peaks[-1]
        assert peaks[39] < 12_000_000, peaks[39]  # 10 s in: growth, not a step

    cases.append(meter_case("app-limited growth is bounded by 1.5x goodput",
                            meter_config(), case, check_app_limited_growth))

    case = [send(700_000, 0, 20_000, True), tick(250_000)]
    for w in range(1, 13):  # 3 s of 100 KB per window: 0.4 MB/s delivered
        case.append(send(100_000, w * 250_000, (w + 1) * 250_000, False))
        case.append(tick((w + 1) * 250_000))

    def check_inflated(steps):
        assert abs(steps[1]["expectBps"] - 14_000_000) < 1, steps[1]
        assert steps[3]["expectBps"] == 5_000_000, steps[3]  # first app-limited close
        assert all(s["expectBps"] == 5_000_000 for s in steps[3::2]), steps[3::2]

    cases.append(meter_case("an inflated estimate falls to the cap",
                            meter_config(), case, check_inflated))

    case = [rtt(20, 0), rtt(101, 600_000), rtt(120, 700_000), rtt(130, 1_200_000)]

    def check_bloat(steps):
        assert steps[0]["expectBps"] == 5_000_000, steps[0]
        assert steps[1]["expectBps"] == 4_250_000, steps[1]
        assert steps[2]["expectBps"] == 4_250_000, steps[2]
        assert abs(steps[3]["expectBps"] - 3_612_500) < 1, steps[3]

    cases.append(meter_case("bloat cut at most once per 500 ms", meter_config(), case, check_bloat))

    case = [
        send(10_000, 0, 250_000, True), tick(250_000),
        send(10_000, 250_000, 500_000, True), tick(500_000),
        send(10_000, 500_000, 750_000, True), tick(750_000),
    ]

    def check_floor(steps):
        assert steps[-1]["expectBps"] == 1_000_000, steps[-1]

    cases.append(meter_case("low samples clamp at the floor",
                            meter_config(initialBps=2_000_000.0), case, check_floor))

    case = [send(10_000_000, 0, 250_000, True), tick(250_000), tick(1_250_000), tick(2_250_000)]

    def check_ceiling(steps):
        # A waited sample is real evidence and may sit above the goodput cap; the ceiling holds it.
        assert all(s["expectBps"] == 18_750_000 for s in steps[1:]), steps
        assert abs(steps[1]["expectBps"] * 8 / 1_000_000 - 150) < 1e-9, steps[1]

    # No ceilingBps key: both sides must use their shipped default, so a wrong default fails here.
    ceiling_config = meter_config(initialBps=17_000_000.0)
    ceiling_config.pop("ceilingBps")
    cases.append(meter_case("the ceiling is 150 Mb/s", ceiling_config, case, check_ceiling))
    return cases


def bucket_case(name, depth, start_us, script, check=None):
    bucket = lb.RegionBucket(depth, start_us)
    steps = []
    for op in script:
        step = dict(op)
        kind = op["op"]
        if kind == "refill":
            bucket.refill(op["nowUs"], op["rateBps"])
            step["expectTokens"] = bucket.tokens
        elif kind == "spend":
            bucket.spend(op["bytes"])
            step["expectTokens"] = bucket.tokens
        elif kind == "canAfford":
            step["expectAfford"] = bucket.can_afford(op["bytes"])
        else:
            raise ValueError(kind)
        steps.append(step)
    if check:
        check(steps)
    return {"name": name, "depth": depth, "startUs": start_us, "steps": steps}


def bucket_vectors():
    cases = []
    script = [
        {"op": "refill", "nowUs": 250_000, "rateBps": 500_000},
        {"op": "spend", "bytes": 100_000},
        {"op": "spend", "bytes": 50_000},
        {"op": "refill", "nowUs": 500_000, "rateBps": 500_000},
        {"op": "canAfford", "bytes": 106_072},
        {"op": "canAfford", "bytes": 106_073},
        {"op": "refill", "nowUs": 1_500_000, "rateBps": 500_000},
    ]
    cases.append(bucket_case("starts full, spends negative, refills to the cap", 131_072, 0, script))

    script = [
        {"op": "spend", "bytes": 131_072},
        {"op": "refill", "nowUs": 100_000, "rateBps": 1_000_000},
        {"op": "canAfford", "bytes": 100_000},
        {"op": "refill", "nowUs": 200_000, "rateBps": 1_000_000},
    ]

    def check_partial(steps):
        assert steps[1]["expectTokens"] == 100_000, steps[1]
        assert steps[2]["expectAfford"] is True, steps[2]
        assert steps[3]["expectTokens"] == 131_072, steps[3]

    cases.append(bucket_case("refill adds rate times elapsed and caps at depth", 131_072, 0, script,
                             check_partial))

    script = [
        {"op": "spend", "bytes": 5_000},
        {"op": "refill", "nowUs": 1_000_000, "rateBps": 10_000},
    ]
    cases.append(bucket_case("a spend past zero goes negative, refill caps", 1_000, 0, script))

    script = [
        {"op": "canAfford", "bytes": 100},
        {"op": "spend", "bytes": 100},
        {"op": "canAfford", "bytes": 0},
        {"op": "canAfford", "bytes": 1},
    ]

    def check_afford(steps):
        assert [s.get("expectAfford") for s in steps] == [True, None, True, False], steps

    cases.append(bucket_case("canAfford is inclusive", 100, 0, script, check_afford))
    return cases


def settle_vectors():
    cases = []

    def count(name, tokens, reserve, est, transport, expect, max_blocks=256):
        cases.append({
            "fn": "settleCount", "name": name, "tokens": tokens, "reserve": reserve,
            "estBytesPerBlock": est, "transport": transport, "maxSettleBlocks": max_blocks,
            "expect": lb.settle_count(tokens, reserve, est, transport, max_blocks),
        })
        assert cases[-1]["expect"] == expect, cases[-1]

    count("wi-fi divides the tokens above the reserve", 200_000, 32_768, 6_144, "wifi", 27)
    count("wi-fi clamps at maxSettleBlocks", 10_000_000, 32_768, 6_144, "wifi", 256)
    count("wi-fi below the reserve still picks one block", 10_000, 32_768, 6_144, "wifi", 1)
    count("wi-fi exactly one block", 32_768 + 6_144, 32_768, 6_144, "wifi", 1)
    count("usb fits one megabyte", 0, 0, 6_144, "usb", 170)
    count("usb has no maxSettleBlocks clamp", 0, 0, 2_048, "usb", 512)
    count("wi-fi estimate floor avoids a division by zero", 1_000_000, 0, 0, "wifi", 256)

    def pick(name, due, n, expect):
        cases.append({"fn": "settlePick", "name": name, "due": list(due), "n": n,
                      "expect": lb.settle_pick(due, n)})
        assert cases[-1]["expect"] == expect, cases[-1]

    pick("row-major order, not input order", [10, 2, 7, 0, 5], 3, [0, 2, 5])
    pick("n larger than the due set picks everything", [4, 1], 10, [1, 4])
    pick("n zero picks nothing", [1, 2], 0, [])
    pick("duplicates are dropped", [3, 3, 1, 2], 2, [1, 2])
    pick("a settled row group keeps its rows first", [0, 1, 6, 7, 12, 13], 4, [0, 1, 6, 7])
    return cases


def budget_vectors():
    cases = []

    def region(name, link, video, expect):
        cases.append({"fn": "regionRate", "name": name, "linkBps": link, "video1sBps": video,
                      "expect": lb.region_rate(link, video)})
        assert abs(cases[-1]["expect"] - expect) < 0.5, cases[-1]

    region("normal split", 40_000_000, 0, 34_000_000)
    region("initial link", 5_000_000, 0, 4_250_000)
    region("floor", 1_000_000, 0, 850_000)
    region("video over the link", 500_000, 1_000_000, 500_000)
    region("video leaves room for regions", 10_000_000, 4_000_000, 4_500_000)

    def target(name, link, settings, expect):
        cases.append({"fn": "videoTargetBps", "name": name, "linkBps": link,
                      "settingsBps": settings, "expect": lb.video_target_bps(link, settings)})
        assert abs(cases[-1]["expect"] - expect) < 0.5, cases[-1]

    target("half the link", 5_000_000, 50_000_000, 20_000_000)
    target("minimum", 1_000_000, 50_000_000, 6_000_000)
    target("settings cap", 20_000_000, 50_000_000, 50_000_000)
    target("settings below the minimum", 20_000_000, 6_000_000, 6_000_000)
    target("settings under 6 Mb/s cap the target below the floor", 20_000_000, 5_000_000, 5_000_000)
    target("mid link", 3_000_000, 50_000_000, 12_000_000)

    def backlog(name, link, expect):
        cases.append({"fn": "backlogLimit", "name": name, "linkBps": link,
                      "expect": lb.backlog_limit(link)})
        assert cases[-1]["expect"] == expect, cases[-1]

    backlog("link above the minimum", 5_000_000, 200_000)
    backlog("minimum", 1_000_000, 65_536)
    backlog("ceiling link", 37_500_000, 1_500_000)
    backlog("fast link", 40_000_000, 1_600_000)
    return cases


def rate_case(name, config, script, expect_checks=None):
    """script: list of admit/didProcess/mode/reset/fire/stream steps.

    Expectations come from the reference. `fire` is the deferred-frame timer at `nowUs`: it
    processes the stored capture only when it is due, like a one-shot timer that is rescheduled
    while a frame is waiting. `stream` expands a capture timeline (each capture arrives `lagUs`
    after its display time) into admit, didProcess and fire steps in time order.
    """
    governor = RateGovernor(config["slowHz"], config["exitUs"], config["marginUs"],
                            config["motionBlocks"],
                            config.get("captureIntervalUs", 8_333))
    steps = []
    store = {"frameUs": None, "deadline": None, "armed": None}

    def do_admit(frame_us, now_us):
        step = {"op": "admit", "frameUs": frame_us, "nowUs": now_us}
        result, deadline = governor.admit(frame_us, now_us)
        if result == PROCESS:
            step["expect"] = "process"
            store["frameUs"] = None
            store["deadline"] = None
        else:
            step["expect"] = {"deferUntil": deadline}
            store["frameUs"] = frame_us
            store["deadline"] = deadline
            store["armed"] = deadline
        steps.append(step)
        return result

    def do_fire(now_us, motion):
        due = store["frameUs"] is not None and now_us >= store["deadline"]
        step = {"op": "fire", "nowUs": now_us, "motion": motion,
                "expect": store["frameUs"] if due else None}
        if due:
            governor.did_process(store["frameUs"], motion)
        store["frameUs"] = None
        store["deadline"] = None
        store["armed"] = None
        steps.append(step)

    def do_did_process(frame_us, motion):
        steps.append({"op": "didProcess", "frameUs": frame_us, "motion": motion,
                      "expect": governor.did_process(frame_us, motion)})

    for op in script:
        kind = op["op"]
        if kind == "stream":
            lag = op["lagUs"]
            motion = op.get("motion", True)
            frames = op["frames"]
            index = 0
            while index < len(frames) or store["armed"] is not None:
                arrival = frames[index] + lag if index < len(frames) else None
                armed = store["armed"]
                if armed is not None and (arrival is None or armed <= arrival):
                    do_fire(armed, motion)
                else:
                    frame = frames[index]
                    index += 1
                    if do_admit(frame, arrival) == PROCESS:
                        do_did_process(frame, motion)
        elif kind == "admit":
            do_admit(op["frameUs"], op.get("nowUs", op["frameUs"]))
        elif kind == "fire":
            do_fire(op["nowUs"], bool(op.get("motion", False)))
        elif kind == "didProcess":
            do_did_process(op["frameUs"], bool(op["motion"]))
        elif kind == "mode":
            steps.append({"op": "mode", "expect": governor.mode})
        elif kind == "reset":
            governor.reset()
            store["frameUs"] = None
            store["deadline"] = None
            store["armed"] = None
            steps.append({"op": "reset"})
        else:
            raise ValueError(kind)
    case = {"name": name, "config": config, "steps": steps}
    if expect_checks:
        expect_checks(steps)
    return case


def rate_vectors():
    base = {"slowHz": 60, "exitUs": 250_000, "marginUs": 2_000, "motionBlocks": 66,
            "captureIntervalUs": 8_333}
    spacing = 1_000_000 // base["slowHz"] - base["marginUs"]
    interval = base["captureIntervalUs"] + base["marginUs"]
    cases = []

    # Typing: a keystroke every ~16.7 ms and caret blink are not motion, so nothing is deferred
    # and the display rate is used for the whole run.
    script = [{"op": "mode"}]
    for frame_index in range(10):
        moment = 1_000_000 + frame_index * 16_667
        script += [{"op": "admit", "frameUs": moment},
                   {"op": "didProcess", "frameUs": moment, "motion": False}]
    script.append({"op": "mode"})

    def check_typing(steps):
        for step in steps:
            if step["op"] == "admit":
                assert step["expect"] == "process", step
            if step["op"] == "didProcess":
                assert step["expect"] is None, step
        assert steps[-1]["expect"] == FAST, steps[-1]

    cases.append(rate_case("typing stays fast", base, script, check_typing))

    # A drag is motion from its first frame: the mode drops to slow at once, then only frames
    # spacing apart are processed; the rest defer past the next capture's arrival, so a steady
    # stream drops them.
    at = 2_000_000
    script = [
        {"op": "admit", "frameUs": at},
        {"op": "didProcess", "frameUs": at, "motion": True},
        {"op": "mode"},
        {"op": "admit", "frameUs": at + 8_000},
        {"op": "admit", "frameUs": at + 13_000},
        {"op": "admit", "frameUs": at + spacing},
        {"op": "didProcess", "frameUs": at + spacing, "motion": True},
        {"op": "admit", "frameUs": at + spacing + 1_000},
        {"op": "admit", "frameUs": at + 2 * spacing},
        {"op": "didProcess", "frameUs": at + 2 * spacing, "motion": True},
        {"op": "mode"},
    ]

    def check_drag(steps):
        admits = [step for step in steps if step["op"] == "admit"]
        assert admits[0]["expect"] == "process", admits[0]
        assert admits[1]["expect"] == {"deferUntil": max(at + spacing, at + 8_000 + interval)}, admits[1]
        assert admits[2]["expect"] == {"deferUntil": max(at + spacing, at + 13_000 + interval)}, admits[2]
        assert admits[3]["expect"] == "process", admits[3]
        assert admits[4]["expect"] == {"deferUntil": max(at + 2 * spacing,
                                                          at + spacing + 1_000 + interval)}, admits[4]
        assert admits[5]["expect"] == "process", admits[5]
        assert steps[2]["expect"] == SLOW and steps[-1]["expect"] == SLOW
        processed = [step["frameUs"] for step in steps if step["op"] == "didProcess"]
        gaps = [later - earlier for earlier, later in zip(processed, processed[1:])]
        assert all(gap >= 14_000 for gap in gaps), gaps

    cases.append(rate_case("drag enters slow on its first frame and admits 14 ms apart", base, script,
                           check_drag))

    # A steady 120 Hz drag: every other capture is processed at its arrival, because each
    # deferral is superseded by the next capture before its deadline. The stored frames are
    # dropped, never processed late.
    at = 7_000_000
    count = 25
    lag = 1_500
    frames = [at + index * 8_333 for index in range(count)]
    script = [{"op": "stream", "frames": frames, "lagUs": lag}]

    def check_grid(steps):
        admits = [step for step in steps if step["op"] == "admit"]
        processed = [step for step in admits if step["expect"] == "process"]
        assert len(processed) == (count + 1) // 2, len(processed)
        assert [step["frameUs"] for step in processed] == frames[0::2], processed
        for step in processed:
            assert step["nowUs"] - step["frameUs"] == lag, step
        deferred = {step["frameUs"] for step in admits if step["expect"] != "process"}
        assert deferred == set(frames[1::2]), sorted(deferred)
        fires = [step for step in steps if step["op"] == "fire"]
        assert len(fires) == len(frames[1::2]), fires
        assert all(step["expect"] is None for step in fires), fires
        assert not any(step["op"] == "didProcess" and step["frameUs"] in deferred for step in steps)

    cases.append(rate_case("120 Hz grid processes every other capture with no delay", base, script,
                           check_grid))

    # The last capture of a gesture is off-grid: nothing follows, so the armed timer processes it
    # once, at the deadline, one capture interval plus the margin after its arrival.
    at = 9_000_000
    lag = 1_500
    arrival = at + 8_333 + lag
    deadline = max(at + spacing, arrival + interval)
    script = [
        {"op": "admit", "frameUs": at, "nowUs": at + lag},
        {"op": "didProcess", "frameUs": at, "motion": True},
        {"op": "admit", "frameUs": at + 8_333, "nowUs": arrival},
        {"op": "fire", "nowUs": deadline, "motion": True},
        {"op": "mode"},
    ]

    def check_trailing(steps):
        assert steps[2]["expect"] == {"deferUntil": deadline}, steps[2]
        assert deadline <= arrival + interval, steps[2]
        assert steps[3]["expect"] == at + 8_333, steps[3]
        assert steps[4]["expect"] == SLOW, steps[4]

    cases.append(rate_case("trailing capture after motion is processed", base, script,
                           check_trailing))

    # Leaving slow needs 250 ms of quiet: exactly 249,999 us stays slow, 250,000 us goes fast.
    at = 3_000_000
    script = [
        {"op": "admit", "frameUs": at},
        {"op": "didProcess", "frameUs": at, "motion": True},
        {"op": "admit", "frameUs": at + 200_000},
        {"op": "didProcess", "frameUs": at + 200_000, "motion": False},
        {"op": "admit", "frameUs": at + 235_333},
        {"op": "didProcess", "frameUs": at + 235_333, "motion": False},
        {"op": "admit", "frameUs": at + 249_999},
        {"op": "didProcess", "frameUs": at + 249_999, "motion": False},
        {"op": "mode"},
        {"op": "admit", "frameUs": at + 264_665},
        {"op": "didProcess", "frameUs": at + 264_665, "motion": False},
        {"op": "mode"},
    ]

    def check_exit_249(steps):
        assert steps[7]["expect"] is None, steps[7]
        assert steps[8]["expect"] == SLOW, steps[8]
        assert steps[10]["expect"] == "fast", steps[10]
        assert steps[11]["expect"] == FAST, steps[11]

    cases.append(rate_case("249,999 us of quiet stays slow", base, script, check_exit_249))

    # Exactly exitUs of quiet leaves slow immediately.
    at = 4_000_000
    script = [
        {"op": "admit", "frameUs": at},
        {"op": "didProcess", "frameUs": at, "motion": True},
        {"op": "admit", "frameUs": at + 235_333},
        {"op": "didProcess", "frameUs": at + 235_333, "motion": False},
        {"op": "admit", "frameUs": at + 250_000},
        {"op": "didProcess", "frameUs": at + 250_000, "motion": False},
        {"op": "mode"},
    ]

    def check_exit_exact(steps):
        assert steps[5]["expect"] == "fast", steps[5]
        assert steps[6]["expect"] == FAST, steps[6]

    cases.append(rate_case("250,000 us of quiet goes fast", base, script, check_exit_exact))

    # A motion frame during the exit wait restarts it.
    at = 5_000_000
    script = [
        {"op": "admit", "frameUs": at},
        {"op": "didProcess", "frameUs": at, "motion": True},
        {"op": "admit", "frameUs": at + 200_000},
        {"op": "didProcess", "frameUs": at + 200_000, "motion": False},
        {"op": "admit", "frameUs": at + 240_000},
        {"op": "didProcess", "frameUs": at + 240_000, "motion": True},
        {"op": "admit", "frameUs": at + 400_000},
        {"op": "didProcess", "frameUs": at + 400_000, "motion": False},
        {"op": "admit", "frameUs": at + 475_333},
        {"op": "didProcess", "frameUs": at + 475_333, "motion": False},
        {"op": "mode"},
        {"op": "admit", "frameUs": at + 490_000},
        {"op": "didProcess", "frameUs": at + 490_000, "motion": False},
        {"op": "mode"},
    ]

    def check_restart(steps):
        assert steps[9]["expect"] is None, steps[9]
        assert steps[10]["expect"] == SLOW, steps[10]
        assert steps[12]["expect"] == "fast", steps[12]
        assert steps[13]["expect"] == FAST, steps[13]

    cases.append(rate_case("motion during the exit wait restarts it", base, script, check_restart))

    # reset() is fast with no history: the very next capture processes, and motion enters slow again.
    at = 6_000_000
    script = [
        {"op": "admit", "frameUs": at},
        {"op": "didProcess", "frameUs": at, "motion": True},
        {"op": "reset"},
        {"op": "mode"},
        {"op": "admit", "frameUs": at + 1},
        {"op": "didProcess", "frameUs": at + 1, "motion": False},
        {"op": "admit", "frameUs": at + 2},
        {"op": "didProcess", "frameUs": at + 2, "motion": True},
        {"op": "mode"},
    ]

    def check_reset(steps):
        assert steps[3]["expect"] == FAST, steps[3]
        assert steps[4]["expect"] == "process", steps[4]
        assert steps[8]["expect"] == SLOW, steps[8]

    cases.append(rate_case("reset clears the slow mode", base, script, check_reset))
    return cases


def display_hz_vectors():
    rows = [
        ("all conditions hold", True, True, 120, 60, False, 60),
        ("high refresh off", False, True, 120, 60, False, 60),
        ("regions off", True, False, 120, 60, False, 60),
        ("tablet maxFps below 120", True, True, 90, 60, False, 60),
        ("settings fps below 60", True, True, 120, 30, False, 60),
        ("refused this session", True, True, 120, 60, True, 60),
        ("stream already at 120", True, True, 120, 120, False, 120),
        ("stream rate when the condition fails", True, False, 120, 30, False, 30),
        ("stream 120 and condition fails", True, False, 120, 60, False, 120),
    ]
    return [
        {"name": name, "highRefresh": high, "regionsActive": regions, "helloMaxFps": hello_max,
         "settingsFps": fps, "refused": refused, "streamFps": stream,
         "expect": display_hz(high, regions, hello_max, fps, refused, stream)}
        for name, high, regions, hello_max, fps, refused, stream in rows
    ]


def rung_config(**over):
    config = dict(lb.DEFAULT_RUNG_GOVERNOR_CONFIG)
    config.update(over)
    return config


def rung_case(name, rung_count, script, check=None, config=None):
    governor = lb.RungGovernor(rung_count, config=config)
    steps = []
    for op in script:
        step = dict(op)
        kind = op["op"]
        if kind == "skip":
            governor.on_skip(op["nowUs"])
        elif kind == "tick":
            rung, why = governor.tick(op["nowUs"], op["targetBps"], op["blBytes"],
                                      op["backlogLimit"])
            step["expectRung"] = rung
            step["expectWhy"] = why
        else:
            raise ValueError(kind)
        steps.append(step)
    if check:
        check(steps)
    return {"name": name, "rungCount": rung_count, "config": config or rung_config(),
            "steps": steps}


def rung_skip(now):
    return {"op": "skip", "nowUs": now}


def rung_tick(now, target_bps, bl_bytes=0, backlog_limit=100_000):
    return {"op": "tick", "nowUs": now, "targetBps": float(target_bps),
            "blBytes": bl_bytes, "backlogLimit": backlog_limit}


def rung_vectors():
    cases = []
    Mbps = 1_000_000

    def expect(rungs, whys):
        def check(steps):
            ticks = [s for s in steps if s["op"] == "tick"]
            assert [s["expectRung"] for s in ticks] == rungs, ticks
            assert [s["expectWhy"] for s in ticks] == whys, ticks
        return check

    # Target edges: 20 Mb/s is rung 0, 12 Mb/s is rung 1, one bit under each maps a rung worse.
    script = [rung_tick(0, 12 * Mbps - 1), rung_tick(25_000, 12 * Mbps),
              rung_tick(3_025_000, 12 * Mbps), rung_tick(3_050_000, 20 * Mbps - 1),
              rung_tick(3_075_000, 20 * Mbps), rung_tick(6_050_000, 20 * Mbps),
              rung_tick(6_075_000, 20 * Mbps)]
    cases.append(rung_case("target rung at the 12 and 20 Mb/s edges", 3, script,
                           expect([2, 2, 1, 1, 1, 1, 0],
                                  ["link", None, "up", None, None, None, "up"])))

    # 10 skips in the window keep the rung; the 11th moves it down at once.
    script = [rung_tick(0, 30 * Mbps)]
    script += [rung_skip(i * 20_000) for i in range(1, 11)]
    script += [rung_tick(250_000, 30 * Mbps), rung_skip(275_000), rung_tick(300_000, 30 * Mbps)]
    cases.append(rung_case("immediate downshift on the 11th skip", 3, script,
                           expect([0, 0, 1], [None, None, "skips"])))

    # Backlog above the limit for 500 ms moves a rung down; below the limit clears it.
    script = [rung_tick(0, 30 * Mbps, 200_000), rung_tick(499_999, 30 * Mbps, 200_000),
              rung_tick(500_000, 30 * Mbps, 200_000), rung_tick(525_000, 30 * Mbps, 50_000)]
    cases.append(rung_case("downshift on a sustained backlog", 3, script,
                           expect([0, 0, 1, 1], [None, None, "backlog", None])))

    # Down fast, up slow: one rung at exactly 3 s, and one rung per dwell.
    script = [rung_tick(0, 10 * Mbps), rung_tick(25_000, 30 * Mbps),
              rung_tick(3_024_999, 30 * Mbps), rung_tick(3_025_000, 30 * Mbps),
              rung_tick(3_050_000, 30 * Mbps), rung_tick(6_050_000, 30 * Mbps)]
    cases.append(rung_case("upshift after exactly 3 s, one rung per dwell", 3, script,
                           expect([2, 2, 2, 1, 1, 0],
                                  ["link", None, None, "up", None, "up"])))

    # A skip during the wait restarts it: the original 3 s deadline no longer holds.
    script = [rung_tick(0, 10 * Mbps), rung_tick(25_000, 30 * Mbps), rung_skip(2_000_000),
              rung_tick(2_025_000, 30 * Mbps), rung_tick(2_525_000, 30 * Mbps),
              rung_tick(3_024_999, 30 * Mbps), rung_tick(5_525_000, 30 * Mbps)]
    cases.append(rung_case("a skip during the wait restarts it", 3, script,
                           expect([2, 2, 2, 2, 2, 1],
                                  ["link", None, None, None, None, "up"])))

    # Down one rung at a time when the target has not moved: a middle rung takes one hit.
    script = [rung_tick(0, 10 * Mbps), rung_tick(25_000, 15 * Mbps),
              rung_tick(3_025_000, 15 * Mbps)]
    script += [rung_skip(3_050_000 + i * 20_000) for i in range(11)]
    script += [rung_tick(3_300_000, 15 * Mbps)]
    cases.append(rung_case("skips step down one rung when the target does not move", 3, script,
                           expect([2, 2, 1, 2], ["link", None, "up", "skips"])))

    # One rung: nothing moves, and skips or backlog at the bottom consume themselves.
    script = [rung_tick(0, 10 * Mbps)]
    script += [rung_skip(20_000 + i * 20_000) for i in range(11)]
    script += [rung_tick(250_000, 10 * Mbps), rung_tick(800_000, 10 * Mbps, 200_000),
               rung_tick(1_300_000, 10 * Mbps, 200_000), rung_tick(4_300_000, 30 * Mbps)]
    cases.append(rung_case("a one-rung ladder stays at rung 0", 1, script,
                           expect([0, 0, 0, 0, 0], [None] * 5)))

    # One rung and a 12-20 Mb/s target: rung 1 does not exist, so nothing moves or logs.
    script = [rung_tick(0, 15 * Mbps), rung_tick(25_000, 15 * Mbps), rung_tick(3_025_000, 30 * Mbps)]
    cases.append(rung_case("a one-rung ladder ignores the rung 1 band", 1, script,
                           expect([0, 0, 0], [None] * 3)))

    # Two rungs: everything below 20 Mb/s maps to the last rung, 1.
    script = [rung_tick(0, 5 * Mbps), rung_tick(25_000, 15 * Mbps),
              rung_tick(50_000, 30 * Mbps), rung_tick(3_050_000, 30 * Mbps)]
    cases.append(rung_case("a two-rung ladder maps both lower bands to rung 1", 2, script,
                           expect([1, 1, 1, 0], ["link", None, None, "up"])))
    return cases


def generate():
    return {
        "version": 1,
        "spec": "docs/specs/01-lossless-regions.md",
        "pattern": {"R": "(7*x + 3*y) & 255", "G": "(x ^ y) & 255", "B": "(x*y + 11) & 255",
                    "note": "x, y are canvas pixel coordinates"},
        "patternNext": {"R": "(5*x + 11*y) & 255", "G": "(x + 3*y) & 255", "B": "((7*x) ^ y) & 255",
                        "note": "rect pixels of copyMessages; the starting canvas uses pattern"},
        "limits": {"block": 64, "maxRects": 2048, "maxChunks": 64, "maxChunkRaw": MAX_CHUNK_RAW,
                   "hostChunkRaw": 262144, "headerBytes": "12 + 8*rectCount + 2 + 8*chunkCount"},
        "messages": messages(RAW),
        "zstdMessages": messages(ZSTD) + [
            dict(messages(ZSTD, zstd_content_size=False)[1], name="two rects, frames without content size")],
        "lz4Messages": messages(LZ4),
        "invalid": invalid_vectors(),
        "planner": planner_vectors(),
        "copyMessages": copy_messages(),
        "copyInvalid": copy_invalid_vectors(),
        "copyPlanner": copy_planner_vectors(),
        "linkMeter": link_meter_vectors(),
        "bucket": bucket_vectors(),
        "settle": settle_vectors(),
        "budget": budget_vectors(),
        "rate": rate_vectors(),
        "displayHz": display_hz_vectors(),
        "rung": rung_vectors(),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--out", default=DEFAULT_OUT)
    args = ap.parse_args()
    text = json.dumps(generate(), indent=1, sort_keys=True) + "\n"
    if args.check:
        with open(args.out) as f:
            if f.read() != text:
                print("regions-v1.json is stale; run tools/gen_region_vectors.py", file=sys.stderr)
                sys.exit(1)
        print("ok")
        return
    with open(args.out, "w") as f:
        f.write(text)
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
