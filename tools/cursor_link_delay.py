#!/usr/bin/env python3
"""How long does video delay cursor messages on the shared connection?

Runs the latency lab's client and link model against a fake-source engine that sends scripted
cursor positions, once with full-screen video (the lab's fullvideo scene, looped) and once with
a static picture. Each CURSOR_POS
carries the engine's send time; arrival is the modeled arrival at the tablet. The difference
between the two is the most a second connection for small messages could win.

  lockf -k $TMPDIR/opencode/quiet.lock .venv/bin/python tools/cursor_link_delay.py \
    --engine build/sidetab-engine
"""
import argparse
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import latency_lab as lab  # noqa: E402

LOADS = ["endlessvideo", "no-video"]
WARMUP_US = 1_000_000


def run(engine, link, load, seed, seconds):
    os.environ["SIDETAB_FAKE_STATIC"] = "1" if load == "no-video" else "0"
    sim = lab.SimTablet(engine, load, link, seed, seconds=seconds)
    res = sim.run()
    start = res["session_start_us"] + WARMUP_US
    delays = []
    for event in res["raw_events"]:
        if event["kind"] != lab.CURSOR_POS or event["t_arrive"] < start:
            continue
        sent = struct.unpack(">Q", event["payload"][9:17])[0]
        delays.append((event["t_arrive"] - res["offset_us"] - sent) / 1000.0)
    total = sum(res["wire_bytes_by_kind"].values())
    mbps = total * 8 / 1e6 / seconds
    return delays, mbps


def pct(values, q):
    values = sorted(values)
    at = (len(values) - 1) * q
    low = int(at)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (at - low)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--links", default="usb,wifi,badwifi")
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--seconds", type=float, default=8.0)
    ap.add_argument("--cursor-hz", type=int, default=250)
    args = ap.parse_args()
    os.environ["SIDETAB_FAKE_CURSOR_HZ"] = str(args.cursor_hz)
    for link in args.links.split(","):
        delays = {load: [] for load in LOADS}
        mbps = {load: [] for load in LOADS}
        seed_p95 = {load: [] for load in LOADS}
        for seed in range(1, args.seeds + 1):
            # Alternate which load runs first, so machine drift hits both alike.
            for load in LOADS if seed % 2 else LOADS[::-1]:
                got, rate = run(args.engine, link, load, seed, args.seconds)
                if not got:
                    raise RuntimeError("no cursor messages: %s %s seed %d" % (link, load, seed))
                delays[load] += got
                mbps[load].append(rate)
                seed_p95[load].append(pct(got, 0.95))
        for load in LOADS:
            values = delays[load]
            print("%-8s %-9s n=%d p50=%.2f p95=%.2f p99=%.2f ms  wire=%.1f Mbps  p95 per seed=%s" % (
                link, load, len(values), pct(values, 0.5), pct(values, 0.95), pct(values, 0.99),
                sum(mbps[load]) / len(mbps[load]),
                "/".join("%.1f" % v for v in seed_p95[load])), flush=True)
        video, still = delays["endlessvideo"], delays["no-video"]
        print("%-8s difference p50=%.2f p95=%.2f p99=%.2f ms" % (
            link, pct(video, 0.5) - pct(still, 0.5), pct(video, 0.95) - pct(still, 0.95),
            pct(video, 0.99) - pct(still, 0.99)), flush=True)


if __name__ == "__main__":
    main()
