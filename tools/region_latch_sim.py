"""Deterministic planner simulation for the sticky latch (shadow-ring 2026-12-06, bug 2).

Drives tools/region_planner.py the way Session.handleRegionFrame and regionSettleTick do, with the
session's config (2400x1600 -> 38x25 blocks, videoBytesPerBlock None, hotBlocksMax 40% = 380,
budget 256 KB, settle 100 ms, exclusive), at 60 captures/s with a 25 ms settle tick.

Scenarios (10 s each):
  latch      a 700-block change at t=0 (app switch, 280 KB: over the budget, goes video), then a 2-block
             spinner that changes every capture, and typing (1 block) every 150 ms.
  winvideo   a 300-block window playing video (1000 B/block: over the budget -> video) beside
             the same typing. Must stay video (exclusive: the typing rides it; documented cost).
  fullvideo  900 blocks change every capture (hot cap). Must stay video.

Usage: python3 tools/region_latch_sim.py [--check]
"""
import argparse
import sys

from region_planner import RegionPlanner

BX, BY = 38, 25
N = BX * BY
P = 16_667
SETTLE_TICK = 25_000
DURATION = 10_000_000


def planner(sticky_min):
    return RegionPlanner(BX, BY, hot_min=5, settle_us=100_000, budget_bytes=262_144,
                         video_bytes_per_block=None, hot_blocks_max=N * 2 // 5,
                         exclusive=True, sticky_min=sticky_min)


def scenario(name, t, frame):
    typing = {300} if t % 150_000 < P else set()
    if name == "latch":
        changed = set(range(100, 800)) if frame == 0 else {700, 701}
        return changed | typing, typing, 400
    if name == "winvideo":
        return set(range(400, 700)) | typing, typing, 1000
    if name == "fullvideo":
        return set(range(0, 900)), set(), 400
    raise ValueError(name)


def run(name, sticky_min):
    p = planner(sticky_min)
    stats = {"captures": 0, "video": 0, "typing": 0, "typing_lossless": 0, "settles": 0}
    next_tick = SETTLE_TICK
    t = 0
    frame = 0
    while t < DURATION:
        while next_tick <= t:
            due = p.settle_due(next_tick)
            if due:
                p.commit(due, set())
                stats["settles"] += 1
            next_tick += SETTLE_TICK
        changed, typing, per_block = scenario(name, t, frame)
        sticky, hot, cold = p.observe(changed, t)
        lossless, video = p.decide(sticky, hot, per_block * len(hot), cold, per_block * len(cold))
        p.commit(lossless, video)
        stats["captures"] += 1
        stats["video"] += 1 if video else 0
        if typing:
            stats["typing"] += 1
            stats["typing_lossless"] += 1 if typing <= lossless else 0
        t += P
        frame += 1
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    results = {}
    for name in ("latch", "winvideo", "fullvideo"):
        for label, sticky_min in (("old", None), ("stickyMin16", 16)):
            s = run(name, sticky_min)
            results[(name, label)] = s
            print(f"{name:9s} {label:11s} video captures {s['video']:4d}/{s['captures']} "
                  f"typing lossless {s['typing_lossless']:3d}/{s['typing']:3d} settles {s['settles']}")
    if args.check:
        new = results[("latch", "stickyMin16")]
        old = results[("latch", "old")]
        ok = (old["typing_lossless"] == 0 and old["video"] > 590
              and new["typing_lossless"] >= new["typing"] - 1 and new["video"] <= 1
              and results[("winvideo", "stickyMin16")]["video"] == results[("winvideo", "old")]["video"]
              and results[("fullvideo", "stickyMin16")]["video"] == results[("fullvideo", "old")]["video"])
        print("LATCH SIM", "OK" if ok else "FAIL")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
