#!/usr/bin/env python3
"""Generates the cross-language test vectors for the hybrid motion policy (spec section 5).

Every number in docs/test-vectors/hybrid-policy.json comes from running
`tools/hybrid_policy.MotionPolicy`, the reference implementation. Swift and Rust tests read
the JSON, replay each case through their port and must reproduce every decide result.

    python3 tools/gen_policy_vectors.py > docs/test-vectors/hybrid-policy.json
    python3 tools/gen_policy_vectors.py --check    # exit 1 if the JSON is stale

Each case is replayed against declared expectations before it is written, so a vector only
exists when it actually exercises the branch its name claims.
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hybrid_policy import MotionPolicy  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(REPO, "docs", "test-vectors", "hybrid-policy.json")

RUNG_MPS = [1.775616, 1.3824, 0.96]
N_FITS = ("n", None, "fits")


def cfg(transport="usb", has_native=True, native_tiles=4, native_tile_mp=0.96,
        native_untiled_mp=0.0):
    return {
        "fps": 60,
        "transport": transport,
        "has_native": has_native,
        "native_tiles": native_tiles,
        "native_tile_mp": native_tile_mp,
        "native_untiled_mp": native_untiled_mp,
        "rung_mps": list(RUNG_MPS),
    }


def dec(now, p, a, unknown=False):
    return {"type": "decide", "now": now, "p": p, "a": a, "unknown": unknown}


def enc(rep, unit, encode_us, nbytes):
    return {"type": "encoded", "rep": rep, "unit": unit, "encodeUs": encode_us,
            "bytes": nbytes}


def ack(now, rep, unit, cls, tablet_us, turnaround_us, nbytes, clean=True, decode_us=None):
    event = {"type": "ack", "now": now, "rep": rep, "unit": unit, "cls": cls,
             "tabletUs": tablet_us, "turnaroundUs": turnaround_us, "bytes": nbytes,
             "clean": clean}
    if decode_us is not None:
        event["decodeUs"] = decode_us
    return event


def skip(now):
    return {"type": "skip", "now": now}


def backlog(now, nbytes):
    return {"type": "backlog", "now": now, "bytes": nbytes}


def prime_enc_s0():
    return [enc("s", 0, 12000, 40000) for _ in range(3)]


def hold_chain(step=249_000, count=40):
    """Keep the policy scaled: never native-up eligible, never past REST_GAP."""
    return [dec(step * i, 2, 0.12) for i in range(1, count + 1)]


def replay(name, config, events, expect):
    policy = MotionPolicy(**config)
    decide_count = sum(1 for event in events if event["type"] == "decide")
    assert decide_count == len(expect), "%s: %d decides, %d expectations" % (
        name, decide_count, len(expect))
    results = []
    seen = 0
    for index, event in enumerate(events):
        kind = event["type"]
        if kind == "decide":
            got = policy.decide(event["now"], event["p"], event["a"], event["unknown"])
            assert got == expect[seen], "%s: decide %d is %r, expected %r" % (
                name, seen, got, expect[seen])
            seen += 1
            results.append({"index": index, "rep": got[0], "rung": got[1],
                            "reason": got[2]})
        elif kind == "encoded":
            policy.on_encoded(event["rep"], event["unit"], event["encodeUs"],
                              event["bytes"])
        elif kind == "ack":
            policy.on_ack(event["now"], event["rep"], event["unit"], event["cls"],
                          event["tabletUs"], event["turnaroundUs"], event["bytes"],
                          event["clean"], event.get("decodeUs"))
        elif kind == "skip":
            policy.on_skip(event["now"])
        elif kind == "backlog":
            policy.on_backlog(event["now"], event["bytes"])
        else:
            raise ValueError("unknown event type %r" % kind)
    return {"name": name, "config": config, "events": events, "expect": results}


def build():
    cases = []

    cases.append(replay(
        "small edits stay native",
        cfg(),
        [
            dec(0, 1, 0.04),
            dec(16_667, 1, 0.12),
            dec(33_334, 1, 0.3),
            dec(50_001, 1, 0.9),
            dec(66_668, 2, 0.05),
            dec(83_335, 2, 0.12),
        ],
        [N_FITS] * 6,
    ))

    cases.append(replay(
        "onset to scaled rung 0 on a full frame",
        cfg(),
        prime_enc_s0() + [
            dec(100_000, 4, 0.9),
            dec(116_667, 1, 0.04),
        ],
        [("s", 0, "onset"), ("s", 0, "hold")],
    ))

    cases.append(replay(
        "rest gap returns to native",
        cfg(),
        prime_enc_s0() + [
            dec(0, 1, 0.04),
            dec(100_000, 4, 0.9),
            dec(350_000, 1, 0.04),
            dec(366_667, 1, 0.04),
        ],
        [N_FITS, ("s", 0, "onset"), N_FITS, N_FITS],
    ))

    cases.append(replay(
        "hold up native after mixed frames",
        cfg(),
        prime_enc_s0() + [
            dec(0, 4, 0.9),
            dec(16_667, 1, 0.04),
            dec(33_334, 2, 0.9),
            dec(50_001, 1, 0.04),
            dec(200_000, 1, 0.04),
            dec(350_001, 1, 0.04),
        ],
        [
            ("s", 0, "onset"),
            ("s", 0, "hold"),
            ("s", 0, "hold"),
            ("s", 0, "hold"),
            ("s", 0, "hold"),
            ("n", None, "motionEnded"),
        ],
    ))

    warm = prime_enc_s0() + [dec(0, 4, 0.9)]
    warm += [ack(10_000 + i * 10_000, "s", 0, 3, 20000, 22000, 40000)
             for i in range(3)]
    warm += [dec(100_000, 4, 0.9)]
    warm += [ack(120_000 + i * 10_000, "s", 1, 3, 20000, 22000, 40000)
             for i in range(3)]
    warm += [dec(270_000, 4, 0.9), dec(300_000, 4, 0.9),
             dec(530_000, 4, 0.9), dec(600_000, 4, 0.9)]
    cases.append(replay(
        "warm drift steps down rung by rung within the down gap",
        cfg(),
        warm,
        [
            ("s", 0, "onset"),
            ("s", 0, "hold"),
            ("s", 1, "down"),
            ("s", 1, "hold"),
            ("s", 2, "down"),
            ("s", 2, "hold"),
        ],
    ))

    rung_up = [dec(0, 4, 0.9)] + prime_enc_s0()
    rung_up += [ack(100_000 + i * 10_000, "s", 0, 3, 8000, 9000, 20000)
                for i in range(3)]
    rung_up += [dec(200_000 * i, 4, 0.9) for i in range(1, 15)]
    rung_up += [dec(3_000_000, 4, 0.9)]
    rung_up += [dec(3_000_000 + 200_000 * i, 4, 0.9) for i in range(1, 10)]
    rung_up += [dec(5_000_000, 4, 0.9), dec(5_200_000, 4, 0.9)]
    cases.append(replay(
        "rung up after dwell and hold",
        cfg(),
        rung_up,
        ([("s", 1, "onset")] + [("s", 1, "hold")] * 24
         + [("s", 0, "up"), ("s", 0, "hold")]),
    ))

    probe_events = prime_enc_s0() + [dec(0, 4, 0.9)] + hold_chain()
    probe_events.append(dec(10_000_000, 2, 0.12))
    probe_events += [enc("n", 2, 5000, 6000) for _ in range(30)]
    for i in range(30):
        if i < 5:
            probe_events.append(ack(10_001_000 + i * 1000, "n", 2, 1,
                                    20000, 22000, 6000))
        else:
            probe_events.append(ack(10_001_000 + i * 1000, "n", 2, 1,
                                    5000, 8000, 6000))
    probe_events += [dec(10_000_000 + 16_667 * i, 2, 0.12) for i in range(1, 31)]
    probe_events.append(dec(10_516_677, 2, 0.12))
    cases.append(replay(
        "probe succeeds after the native budget",
        cfg(),
        probe_events,
        ([("s", 0, "onset")] + [("s", 0, "hold")] * 40
         + [("n", None, "probe")] + [("n", None, "probe")] * 29
         + [("n", None, "probeOk"), N_FITS]),
    ))

    fail_events = prime_enc_s0() + [dec(0, 4, 0.9)] + hold_chain()
    fail_events.append(dec(10_000_000, 2, 0.12))
    fail_events += [ack(10_001_000 + i * 1000, "n", 2, 1, 20000, 22000, 6000)
                    for i in range(6)]
    fail_events += [dec(10_016_667, 2, 0.12), dec(10_033_334, 2, 0.12)]
    cases.append(replay(
        "probe fails after probe skip",
        cfg(),
        fail_events,
        ([("s", 0, "onset")] + [("s", 0, "hold")] * 40
         + [("n", None, "probe"), ("s", 0, "probeFailed"), ("s", 0, "hold")]),
    ))

    cases.append(replay(
        "pressure from skips",
        cfg(),
        prime_enc_s0() + [
            dec(0, 1, 0.04),
            skip(100_000),
            skip(150_000),
            dec(200_000, 1, 0.04),
            skip(250_000),
            dec(300_000, 1, 0.04),
            dec(316_667, 1, 0.04),
            dec(557_000, 1, 0.04),
        ],
        [N_FITS, N_FITS, ("s", 0, "onset"), ("s", 0, "hold"), ("s", 0, "hold")],
    ))

    cases.append(replay(
        "pressure from backlog",
        cfg(),
        prime_enc_s0() + [
            dec(0, 1, 0.04),
            backlog(100_000, 300_000),
            dec(200_000, 1, 0.04),
            dec(300_000, 1, 0.04),
            backlog(350_000, 262_144),
            dec(450_000, 1, 0.04),
            dec(600_000, 1, 0.04),
            dec(750_000, 1, 0.04),
        ],
        [N_FITS, N_FITS, ("s", 0, "onset"), ("s", 0, "hold"),
         ("s", 0, "hold"), ("n", None, "motionEnded")],
    ))

    cases.append(replay(
        "no native never returns native",
        cfg(has_native=False, native_tiles=1, native_tile_mp=0.0, native_untiled_mp=0.0),
        prime_enc_s0() + [
            dec(0, 1, 0.04),
            dec(100_000, 1, 0.04),
            dec(2_000_000, 1, 0.04),
            dec(20_000_000, 4, 0.9),
        ],
        [("s", 0, "onset"), ("s", 0, "hold"), ("s", 0, "hold"), ("s", 0, "hold")],
    ))

    single = cfg()
    single["rung_mps"] = [RUNG_MPS[0]]
    cases.append(replay(
        "single rung never moves",
        single,
        prime_enc_s0() + [dec(0, 4, 0.9)]
        + [ack(10_000 + i * 10_000, "s", 0, 3, 20000, 22000, 40000) for i in range(3)]
        + [dec(100_000, 4, 0.9), dec(300_000, 4, 0.9)],
        [("s", 0, "onset"), ("s", 0, "hold"), ("s", 0, "hold")],
    ))

    wifi = cfg(transport="wifi", native_tiles=1, native_tile_mp=0.0,
               native_untiled_mp=1.775616)
    wifi_events = [enc("n", 1, 12600, 80000) for _ in range(3)]
    wifi_events += [ack(1000 + i * 1000, "n", 1, 3, 13300, 28300, 80000)
                    for i in range(3)]
    wifi_events += [
        dec(0, 1, 1.0),
        dec(100_000, 1, 1.0),
        skip(200_000),
        skip(250_000),
        dec(260_000, 1, 1.0),
        skip(300_000),
        dec(400_000, 1, 1.0),
        dec(416_667, 1, 1.0),
    ]
    cases.append(replay(
        "wifi constants",
        wifi,
        wifi_events,
        [N_FITS, N_FITS, N_FITS, ("s", 1, "onset"), ("s", 1, "hold")],
    ))

    cases.append(replay(
        "unknown dirty info",
        cfg(),
        [
            dec(0, 0, 0.0, True),
            dec(100_000, 0, 0.0, True),
            dec(200_000, 0, 0.0, True),
        ],
        [("s", 1, "onset"), ("s", 1, "hold"), ("s", 1, "hold")],
    ))

    cases.append(replay(
        "untiled native",
        cfg(native_tiles=1, native_tile_mp=0.0, native_untiled_mp=1.775616),
        [
            dec(0, 1, 0.9),
            ack(10_000, "n", 1, 3, 8000, 12000, 40000),
            dec(100_000, 1, 0.95),
            skip(150_000),
            skip(200_000),
            skip(250_000),
            dec(300_000, 1, 0.9),
            dec(316_667, 1, 0.9),
        ],
        [N_FITS, N_FITS, ("s", 1, "onset"), ("s", 1, "hold")],
    ))

    # Wi-Fi tablet where nothing fits TAB_MAX: s2 measures 16.5 ms, a 1-tile native update
    # 18 ms (within NATIVE_NEAR), a 4-tile update 35 ms.
    near = []
    near += [ack(1_000 + i, "s", 2, 0, 16_500, 30_000, 8_000) for i in range(3)]
    near += [ack(2_000 + i, "s", 2, 3, 16_500, 30_000, 20_000) for i in range(3)]
    near += [ack(3_000 + i, "n", 1, 0, 18_000, 30_000, 1_000) for i in range(3)]
    near += [ack(4_000 + i, "n", 4, 3, 35_000, 50_000, 60_000) for i in range(3)]
    cases.append(replay(
        "native near the only rung stays native",
        cfg(transport="wifi", native_tile_mp=0.24),
        near + [
            dec(100_000, 1, 0.01),
            dec(220_000, 1, 0.01),
            dec(340_000, 4, 0.9),
            dec(356_667, 1, 0.01),
            dec(500_000, 1, 0.01),
            dec(660_000, 1, 0.01),
            dec(700_000, 1, 0.01),
        ],
        [("n", None, "near"), ("n", None, "near"), ("s", 2, "onset"),
         ("s", 2, "hold"), ("s", 2, "hold"), ("n", None, "motionEnded"),
         ("n", None, "near")],
    ))

    def measured(decode):
        d = (lambda x: x) if decode else (lambda x: None)
        events = []
        events += [ack(1_000 + i, "s", 2, 3, 15_600, 30_000, 24_000, decode_us=d(8_800))
                   for i in range(3)]
        events += [ack(2_000 + i, "s", 1, 3, 18_600, 33_000, 34_000, decode_us=d(10_600))
                   for i in range(3)]
        events += [ack(3_000 + i, "n", 4, 3, 30_500, 45_000, 60_000, decode_us=d(20_200))
                   for i in range(3)]
        events += [ack(4_000 + i, "n", 1, 0, 18_000, 26_000, 2_000, decode_us=d(11_000))
                   for i in range(3)]
        return events

    cases.append(replay(
        "pipelined: a rung whose slowest stage fits is used",
        cfg(transport="wifi", native_tile_mp=0.24),
        measured(True) + [dec(100_000, 4, 0.9)],
        [("s", 1, "onset")],
    ))

    cases.append(replay(
        "pipelined: without decode times the whole tablet time gates",
        cfg(transport="wifi", native_tile_mp=0.24),
        measured(False) + [dec(100_000, 4, 0.9)],
        [("s", 2, "onset")],
    ))

    cases.append(replay(
        "pipelined: latency still gates the rung",
        cfg(transport="usb", native_tile_mp=0.24),
        measured(True) + [dec(100_000, 4, 0.9)],
        [("s", 2, "onset")],
    ))

    cases.append(replay(
        "pipelined: a small native update fits on its slowest stage",
        cfg(transport="wifi", native_tile_mp=0.24),
        measured(True) + [dec(100_000, 1, 0.01)],
        [N_FITS],
    ))

    cases.append(replay(
        "unclean acks don't feed the tables",
        cfg(),
        [ack(1_000 + i, "n", 1, 0, 90_000, 120_000, 500_000, False) for i in range(3)]
        + [dec(100_000, 1, 0.04)],
        [N_FITS],
    ))

    return {"version": 1, "cases": cases}


def render(vectors):
    return (json.dumps(vectors, indent=2, sort_keys=True, ensure_ascii=False)
            + "\n").encode("utf-8")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=None,
                        help="write here instead of stdout (default stdout)")
    parser.add_argument("--check", action="store_true",
                        help="do not write; exit 1 if the file differs")
    args = parser.parse_args()

    data = render(build())
    if args.check:
        try:
            with open(DEFAULT_OUT, "rb") as handle:
                current = handle.read()
        except OSError as error:
            print("FAIL: cannot read %s: %s" % (DEFAULT_OUT, error))
            return 1
        if current != data:
            print("FAIL: %s is stale; rerun tools/gen_policy_vectors.py" % DEFAULT_OUT)
            return 1
        print("OK: %s matches the generator" % DEFAULT_OUT)
        return 0

    if args.out:
        with open(args.out, "wb") as handle:
            handle.write(data)
    else:
        sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main())
