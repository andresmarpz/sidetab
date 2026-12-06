#!/usr/bin/env python3
"""Generates docs/test-vectors/regions-v1.json: the contract between the Mac engine, the tablet
(Kotlin parser + Rust decoder) and the later Windows port for lossless regions
(docs/specs/01-lossless-regions.md §3.1, §4.4, §8).

    python3 tools/gen_region_vectors.py            # writes the JSON
    python3 tools/gen_region_vectors.py --check    # exit 1 if the JSON is stale

Sections:
  pattern       how to synthesise the test pixels: R=(7x+3y)&255, G=(x^y)&255, B=(x*y+11)&255
  messages      raw-codec REGION payloads. Swift must ENCODE them byte for byte from
                (pts, flags, codec, rects, chunkRawBytes, pattern). Kotlin must parse them.
                Rust must decode them to rgbaSha256 (rects in order, row-major, RGBA, A=255).
  zstdMessages  zstd payloads (made with the zstd CLI, level 1). Everyone decodes and checks
                rgbaSha256. Encoder byte equality across zstd builds is NOT required.
  lz4Messages   LZ4 block payloads (literal-only blocks, a valid LZ4 block). Decode + sha.
  invalid       payloads that must be rejected. stage "parse": the header/rect/chunk rules,
                which Kotlin parseRegion, Swift parseRegion and Rust (header check) reject.
                stage "decode": only fail at decompression (Rust and Swift decoders).
  planner       step sequences for RegionPlanner (tools/region_planner.py is the reference).
  rate          step sequences for RateGovernor (tools/region_planner.py is the reference).
  displayHz     rows of the §3 enable condition, with the display rate it produces.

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
                      config["budgetBytes"], config["videoBytesPerBlock"], config["hotBlocksMax"])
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


def cfg(vbb=2048, budget=262_144, settle=100_000, hot_max=None):
    return {"blocksX": 6, "blocksY": 4, "hotMin": 5, "settleUs": settle, "budgetBytes": budget,
            "videoBytesPerBlock": vbb, "hotBlocksMax": hot_max}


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
    return cases


def rate_case(name, config, script, expect_checks=None):
    """script: list of admit/didProcess/mode/reset steps. Expectations come from the reference."""
    governor = RateGovernor(config["slowHz"], config["exitUs"], config["marginUs"], config["motionBlocks"])
    steps = []
    for op in script:
        kind = op["op"]
        step = dict(op)
        if kind == "admit":
            result, deadline = governor.admit(op["frameUs"])
            step["expect"] = "process" if result == PROCESS else {"deferUntil": deadline}
        elif kind == "didProcess":
            step["expect"] = governor.did_process(op["frameUs"], bool(op["motion"]))
        elif kind == "mode":
            step["expect"] = governor.mode
        elif kind == "reset":
            governor.reset()
        else:
            raise ValueError(kind)
        steps.append(step)
    case = {"name": name, "config": config, "steps": steps}
    if expect_checks:
        expect_checks(steps)
    return case


def rate_vectors():
    base = {"slowHz": 60, "exitUs": 250_000, "marginUs": 2_000, "motionBlocks": 66}
    spacing = 1_000_000 // base["slowHz"] - base["marginUs"]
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
    # spacing apart are processed; the rest defer to the deadline of the last processed frame.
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
        assert admits[1]["expect"] == {"deferUntil": at + spacing}, admits[1]
        assert admits[2]["expect"] == {"deferUntil": at + spacing}, admits[2]
        assert admits[3]["expect"] == "process", admits[3]
        assert admits[4]["expect"] == {"deferUntil": at + 2 * spacing}, admits[4]
        assert admits[5]["expect"] == "process", admits[5]
        assert steps[2]["expect"] == SLOW and steps[-1]["expect"] == SLOW
        processed = [step["frameUs"] for step in steps if step["op"] == "didProcess"]
        gaps = [later - earlier for earlier, later in zip(processed, processed[1:])]
        assert all(gap >= 14_000 for gap in gaps), gaps

    cases.append(rate_case("drag enters slow on its first frame and admits 14 ms apart", base, script,
                           check_drag))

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


def generate():
    return {
        "version": 1,
        "spec": "docs/specs/01-lossless-regions.md",
        "pattern": {"R": "(7*x + 3*y) & 255", "G": "(x ^ y) & 255", "B": "(x*y + 11) & 255",
                    "note": "x, y are canvas pixel coordinates"},
        "limits": {"block": 64, "maxRects": 2048, "maxChunks": 64, "maxChunkRaw": MAX_CHUNK_RAW,
                   "hostChunkRaw": 262144, "headerBytes": "12 + 8*rectCount + 2 + 8*chunkCount"},
        "messages": messages(RAW),
        "zstdMessages": messages(ZSTD) + [
            dict(messages(ZSTD, zstd_content_size=False)[1], name="two rects, frames without content size")],
        "lz4Messages": messages(LZ4),
        "invalid": invalid_vectors(),
        "planner": planner_vectors(),
        "rate": rate_vectors(),
        "displayHz": display_hz_vectors(),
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
