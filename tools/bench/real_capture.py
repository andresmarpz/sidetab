#!/usr/bin/env python3
"""Real-capture perf bench for the Windows engine (VDD monitor + DXGI + MF encoders).

Starts sidetab-engine (control-stdio, loopback port), connects tools/probe.py as a 2400x1600 2x2
tiled client with stills, runs tools/bench/workload.ps1 on the virtual monitor while streaming, then
quits the engine cleanly (so the VDD path is detached) and summarizes the engine's `[perf]` lines.

    python tools/bench/real_capture.py --mode scroll --seconds 15 --label before

Per-stage output: median of the per-second p50, median and worst of the per-second p95, sample count.
The first 3 seconds (attach, first keyframe) are skipped.
"""
import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ENGINE = os.path.join(ROOT, "windows", "target", "release", "sidetab-engine.exe")
PROBE = os.path.join(ROOT, "tools", "probe.py")
WORKLOAD = os.path.join(ROOT, "tools", "bench", "workload.ps1")

PERF_RE = re.compile(r"\[perf\] fps=(\d+) skipped=(\d+) inflight=(\d+) (.*)$")
STAGE_RE = re.compile(r"(\S+)=([\d.]+)/([\d.]+)/([\d.]+)\(n(\d+)\)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["scroll", "drag", "idle"], default="scroll")
    ap.add_argument("--seconds", type=float, default=15)
    ap.add_argument("--port", type=int, default=7879)
    ap.add_argument("--label", default="run")
    ap.add_argument("--out-dir", default=os.path.join(tempfile.gettempdir(), "sidetab-bench"))
    ap.add_argument("--keyframe-request-at", type=float, default=6.0)
    ap.add_argument("--engine-arg", action="append", default=[])
    a = ap.parse_args()

    os.makedirs(a.out_dir, exist_ok=True)
    log_path = os.path.join(a.out_dir, "%s-%s-engine.log" % (a.label, a.mode))
    probe_log = os.path.join(a.out_dir, "%s-%s-probe.log" % (a.label, a.mode))
    data_dir = os.path.join(a.out_dir, "engine-data")
    probe_dir = os.path.join(a.out_dir, "probe-data")

    log_f = open(log_path, "w", encoding="utf-8")
    engine = subprocess.Popen(
        [ENGINE, "--control-stdio", "--no-bonjour", "--port", str(a.port), "--data-dir", data_dir]
        + a.engine_arg,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log_f, text=True, bufsize=1)
    stats = []

    def read_stdout():
        for line in engine.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("event") == "stats":
                stats.append(ev)

    threading.Thread(target=read_stdout, daemon=True).start()
    time.sleep(1.5)

    workload = None
    if a.mode != "idle":
        workload = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", WORKLOAD,
             "-Mode", a.mode, "-Seconds", str(a.seconds + 2), "-WaitSeconds", "30"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    modes = json.dumps([{"widthPx": 2400, "heightPx": 1600, "maxFps": 60, "tilesX": 2, "tilesY": 2}])
    probe_cmd = [sys.executable, PROBE, "--host", "127.0.0.1", "--port", str(a.port),
                 "--data-dir", probe_dir, "--pair", "auto", "--size", "2400x1600", "--stills",
                 "--seconds", str(a.seconds), "--modes", modes,
                 "--out", os.path.join(a.out_dir, "probe.h264"),
                 "--png", os.path.join(a.out_dir, "%s-%s.png" % (a.label, a.mode))]
    if a.keyframe_request_at is not None:
        probe_cmd += ["--keyframe-request-at", str(a.keyframe_request_at)]
    with open(probe_log, "w", encoding="utf-8") as pf:
        probe_rc = subprocess.call(probe_cmd, stdout=pf, stderr=subprocess.STDOUT)

    if workload is not None:
        try:
            out, _ = workload.communicate(timeout=15)
            print(out.strip())
        except subprocess.TimeoutExpired:
            workload.kill()
    try:
        engine.stdin.write('{"cmd":"quit"}\n')
        engine.stdin.flush()
        engine.wait(timeout=10)
    except Exception:
        engine.kill()
    log_f.close()

    summarize(log_path, probe_log, stats, probe_rc, a)


def summarize(log_path, probe_log, stats, probe_rc, a):
    rows = []
    with open(log_path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = PERF_RE.search(line)
            if m:
                rows.append((int(m.group(1)), int(m.group(2)), int(m.group(3)),
                             {s[0]: tuple(map(float, s[1:5])) + (int(s[4]),)
                              for s in STAGE_RE.findall(m.group(4))}))
    rows = rows[3:]
    print("== %s / %s: %d perf seconds, probe rc=%d (logs: %s)" % (a.label, a.mode, len(rows), probe_rc, log_path))
    if not rows:
        return
    fps = [r[0] for r in rows]
    print("fps: median %.0f min %d max %d | skipped/s median %.0f" % (
        statistics.median(fps), min(fps), max(fps), statistics.median([r[1] for r in rows])))
    stages = sorted({k for r in rows for k in r[3]})
    print("%-14s %8s %8s %8s %7s" % ("stage", "p50", "p95", "p95max", "n"))
    for st in stages:
        vals = [r[3][st] for r in rows if st in r[3]]
        p50 = statistics.median(v[0] for v in vals)
        p95 = statistics.median(v[1] for v in vals)
        p95max = max(v[1] for v in vals)
        n = sum(v[4] for v in vals)
        print("%-14s %8.2f %8.2f %8.2f %7d" % (st, p50, p95, p95max, n))
    enc = [s.get("encodeMs", 0) for s in stats[3:]]
    if enc:
        print("stats.encodeMs median %.1f max %.1f" % (statistics.median(enc), max(enc)))
    with open(probe_log, encoding="utf-8", errors="replace") as f:
        for line in f:
            if any(k in line for k in ("KEYFRAME_REQUEST satisfied", "sets=", "frames=", "stills=", "ERROR")):
                print("probe:", line.strip())


if __name__ == "__main__":
    main()
