#!/usr/bin/env python3
"""Checks the encoded H.264 reference chain and picture quality on scripted pauses.

Runs the real engine with the fake scripted source and the timestamped tablet model:
video bursts, quiet captures and small lossless edits. Every sent P frame must follow the
previous sent frame in frame_num, every frame must decode, and picture error must stay within
the normal lossy-video tolerance.
"""
import argparse
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import latency_lab as lab

MAX_PICTURE_ERROR_PCT = 15.0
MAX_FRAME_ERROR_PCT = 25.0


def check(engine, scenario, link, seed, seconds):
    sim = lab.SimTablet(engine, scenario, link, seed, seconds=seconds)
    run = sim.run()
    try:
        result = lab.score_run(run)
    finally:
        shutil.rmtree(run["out_dir"], ignore_errors=True)
    errors = {k: v for k, v in result["errors"].items() if v}
    print("%s/%s seed %d: errors=%s picture_error=%.2f%% max=%.2f%% mae_samples=%d" % (
        scenario, link, seed, errors, result["picture_error_pct"],
        result["picture_error_max_pct"], result["mae_samples"]))
    if errors:
        for example in result["error_examples"]:
            print("  " + example)
        return False
    if result["picture_error_pct"] > MAX_PICTURE_ERROR_PCT:
        print("  picture error above %.1f%%" % MAX_PICTURE_ERROR_PCT)
        return False
    if (result["picture_error_max_pct"] or 0.0) > MAX_FRAME_ERROR_PCT:
        print("  single frame error above %.1f%%" % MAX_FRAME_ERROR_PCT)
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--scenarios", default="video_pause")
    ap.add_argument("--links", default="usb")
    ap.add_argument("--seeds", default="1")
    ap.add_argument("--seconds", type=float, default=3.4)
    args = ap.parse_args()
    ok = True
    for scenario in args.scenarios.split(","):
        for link in args.links.split(","):
            for seed in [int(x) for x in args.seeds.split(",")]:
                ok = check(args.engine, scenario, link, seed, args.seconds) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
