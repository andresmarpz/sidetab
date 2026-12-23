#!/usr/bin/env python3
"""Generates the cross-language test vectors for the hybrid motion policy (spec section 5).

Every number in docs/test-vectors/hybrid-policy.json comes from running
`tools/hybrid_policy.MotionPolicy`, the reference implementation. The Blood tests read the
JSON, replay each case through `core/motion_policy.blood` and must reproduce every decide
result.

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
N_DWELL = ("n", None, "dwell")
N_NEAR = ("n", None, "near")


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


def heavy_onset(start=0, step=25_000, count=21, p=4, a=0.9, unknown=False):
    """21 frames at 40 Hz (500 ms span): 20 dwells, then onset on the 21st."""
    return [dec(start + step * i, p, a, unknown) for i in range(count)]


def warm_acks(start, rep, unit, cls, tablet_us, turnaround_us, nbytes,
              count=3, decode_us=None):
    """Consume SWITCH_WARMUP (3) cold acks plus `count` steady samples."""
    return [ack(start + i * 1_000, rep, unit, cls, tablet_us, turnaround_us,
                nbytes, decode_us=decode_us) for i in range(3 + count)]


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
        "small edits and panel drags stay native",
        cfg(),
        [
            dec(0, 1, 0.04),
            dec(16_667, 1, 0.12),
            dec(33_334, 2, 0.24),
            dec(50_001, 4, 0.35),
            dec(66_668, 4, 0.49),
            dec(83_335, 2, 0.12),
        ],
        [N_FITS] * 6,
    ))

    cases.append(replay(
        "short full-screen blip and slow typing stay native",
        cfg(),
        prime_enc_s0() + [
            # Single full-screen window open, then 8 Hz typing (never hits ONSET_MIN_FRAMES or heavy area).
            dec(0, 4, 1.0),
            dec(120_000, 1, 0.01),
            dec(240_000, 1, 0.01),
            # Short 250 ms full-screen burst (15 frames < 20 and < 500 ms) stays native.
        ] + [dec(500_000 + i * 16_667, 4, 0.9) for i in range(15)] + [
            # Pause resets dwell streak.
            dec(1_000_000, 4, 0.9),
        ],
        [N_DWELL, N_FITS, N_FITS] + [N_DWELL] * 15 + [N_DWELL],
    ))

    cases.append(replay(
        "sustained heavy motion onsets to scaled rung 0 after dwell",
        cfg(),
        prime_enc_s0() + heavy_onset(start=100_000) + [dec(625_000, 1, 0.04)],
        [N_DWELL] * 20 + [("s", 0, "onset"), ("s", 0, "hold")],
    ))

    cases.append(replay(
        "rest gap returns to native and ignores cold-decoder warmup acks",
        cfg(),
        prime_enc_s0()
        + heavy_onset(start=0)
        + [
            # 250 ms gap returns to native with warmup_left=3.
            dec(750_000, 1, 0.04),
            # Three 55 ms cold-decoder acks must not poison native cost tables.
            ack(760_000, "n", 1, 0, 55_000, 60_000, 2_000, decode_us=45_000),
            ack(770_000, "n", 1, 0, 55_000, 60_000, 2_000, decode_us=45_000),
            ack(780_000, "n", 1, 0, 55_000, 60_000, 2_000, decode_us=45_000),
            dec(800_000, 1, 0.04),
            dec(816_667, 4, 0.9),
        ],
        [N_DWELL] * 20 + [("s", 0, "onset"), N_FITS, N_FITS, N_DWELL],
    ))

    cases.append(replay(
        "stay scaled during video without flip-flop then return when motion ends",
        cfg(),
        prime_enc_s0()
        + heavy_onset(start=0)
        # Keep scaled alive for MIN_DWELL_SCALED (3 s) on full-screen video (no flip-flop).
        + [dec(500_000 + 200_000 * i, 4, 0.9) for i in range(1, 16)]
        # Heavy motion ends at 3_700_000; must hold light for HOLD_UP_NATIVE (1 s).
        + [dec(3_700_000 + 200_000 * i, 1, 0.04) for i in range(5)]
        + [dec(4_700_000, 1, 0.04)],
        ([N_DWELL] * 20
         + [("s", 0, "onset")]
         + [("s", 0, "hold")] * 15
         + [("s", 0, "hold")] * 5
         + [("n", None, "motionEnded")]),
    ))

    warm = prime_enc_s0() + heavy_onset(start=0)
    warm += warm_acks(510_000, "s", 0, 3, 20_000, 22_000, 40_000)
    warm += [dec(600_000, 4, 0.9), dec(750_000, 4, 0.9)]
    warm += warm_acks(760_000, "s", 1, 3, 20_000, 22_000, 40_000)
    warm += [dec(950_000, 4, 0.9), dec(1_000_000, 4, 0.9), dec(1_050_000, 4, 0.9)]
    cases.append(replay(
        "warm drift steps down rung by rung within the down gap",
        cfg(),
        warm,
        ([N_DWELL] * 20
         + [("s", 0, "onset"), ("s", 0, "hold"), ("s", 1, "down"),
            ("s", 1, "hold"), ("s", 2, "down"), ("s", 2, "hold")]),
    ))

    rung_up = heavy_onset(start=0) + prime_enc_s0()
    rung_up += warm_acks(520_000, "s", 0, 3, 8_000, 9_000, 20_000)
    rung_up += [dec(500_000 + 200_000 * i, 4, 0.9) for i in range(1, 15)]
    rung_up += [dec(3_500_000, 4, 0.9)]
    rung_up += [dec(3_500_000 + 200_000 * i, 4, 0.9) for i in range(1, 10)]
    rung_up += [dec(5_500_000, 4, 0.9), dec(5_700_000, 4, 0.9)]
    cases.append(replay(
        "rung up after dwell and hold",
        cfg(),
        rung_up,
        ([N_DWELL] * 20 + [("s", 1, "onset")]
         + [("s", 1, "hold")] * 24
         + [("s", 0, "up"), ("s", 0, "hold")]),
    ))

    near_sw = [enc("n", 4, 12_000, 30_000) for _ in range(3)]
    near_sw += [ack(1_000 + i, "n", 4, 3, 34_000, 40_000, 30_000, decode_us=34_000)
                for i in range(3)]
    near_sw += [enc("s", 0, 30_000, 40_000) for _ in range(3)]
    near_sw += [enc("s", 1, 30_000, 40_000) for _ in range(3)]
    near_sw += [enc("s", 2, 35_000, 40_000) for _ in range(3)]
    near_sw += [dec(100_000 + i * 25_000, 4, 0.9) for i in range(5)]
    cases.append(replay(
        "switch cost blocks onset when saving does not pay back switch hitch",
        cfg(),
        near_sw,
        [N_NEAR] * 5,
    ))

    # Native sustaining 60 fps (pipelined decode 21 ms, tab 28 ms, enc 14 ms, lat 47 ms) stays native
    # even on sustained full-screen motion.
    sust = [enc("n", 4, 14_000, 20_000) for _ in range(3)]
    sust += [ack(1_000 + i, "n", 4, 3, 28_000, 32_000, 20_000, decode_us=21_000)
             for i in range(3)]
    sust += heavy_onset(start=100_000)
    cases.append(replay(
        "sustainable native full-screen motion stays native",
        cfg(),
        sust,
        [N_FITS] * 21,
    ))

    # Sustained skip pressure on large area triggers scaled after dwell; on small area stays native.
    pres_events = prime_enc_s0() + [
        dec(0, 1, 0.04),
        skip(100_000),
        skip(150_000),
        skip(200_000),
        dec(220_000, 1, 0.04),  # small area stays native even under skips
    ]
    # Now full-screen with skips during dwell -> onsets on 21st frame at 750_000.
    for i in range(21):
        t = 250_000 + i * 25_000
        if i in (0, 5, 10, 15, 19):
            pres_events.append(skip(t))
        pres_events.append(dec(t, 4, 0.9))
    cases.append(replay(
        "pressure from skips triggers scaled only on sustained heavy area",
        cfg(),
        pres_events,
        [N_FITS, N_FITS] + [N_DWELL] * 20 + [("s", 0, "onset")],
    ))

    bl_events = prime_enc_s0() + [
        dec(0, 1, 0.04),
        backlog(100_000, 300_000),
        dec(350_000, 1, 0.04),  # small area stays native
    ] + heavy_onset(start=400_000)
    cases.append(replay(
        "pressure from backlog triggers scaled on sustained heavy area",
        cfg(),
        bl_events,
        [N_FITS, N_FITS] + [N_DWELL] * 20 + [("s", 0, "onset")],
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
        prime_enc_s0() + heavy_onset(start=0)
        + warm_acks(510_000, "s", 0, 3, 20_000, 22_000, 40_000)
        + [dec(600_000, 4, 0.9), dec(800_000, 4, 0.9)],
        [N_DWELL] * 20 + [("s", 0, "onset"), ("s", 0, "hold"), ("s", 0, "hold")],
    ))

    wifi = cfg(transport="wifi", native_tiles=1, native_tile_mp=0.0,
               native_untiled_mp=1.775616)
    wifi_events = [enc("n", 1, 12600, 80000) for _ in range(3)]
    wifi_events += [ack(1000 + i * 1000, "n", 1, 3, 13300, 28300, 80000)
                    for i in range(3)]
    wifi_events += [dec(0, 1, 1.0), dec(100_000, 1, 1.0)]
    wifi_events += [skip(150_000), skip(160_000), skip(170_000)]
    wifi_events += heavy_onset(start=200_000, p=1, a=1.0)
    wifi_events += [dec(725_000, 1, 1.0)]
    cases.append(replay(
        "wifi constants",
        wifi,
        wifi_events,
        [N_FITS, N_FITS] + [N_DWELL] * 20 + [("s", 1, "onset"), ("s", 1, "hold")],
    ))

    cases.append(replay(
        "unknown dirty info requires sustained dwell",
        cfg(),
        heavy_onset(start=0, p=0, a=0.0, unknown=True) + [dec(525_000, 0, 0.0, True)],
        [N_DWELL] * 20 + [("s", 1, "onset"), ("s", 1, "hold")],
    ))

    cases.append(replay(
        "unclean acks do not feed the tables",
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
