#!/usr/bin/env python3
"""Independent host-stall watcher for tools/engine_compare.py.

Sleeps in short high-resolution ticks and records any tick whose wall-clock gap exceeds the
configured threshold. A stalled host pauses this process too, so its overshoot is visible
without instrumenting the engines or the probe.

Usage (spawned by engine_compare.py for one paired round attempt):
    python3 tools/host_watch.py --out watch.json --ready ready --stop stop \
        --threshold-ms 20 --interval-ms 2 --max-seconds 120
"""
import argparse
import ctypes
import json
import os
import sys
import time


class HighResTicker:
    """1-2 ms ticks without changing the process-wide timer resolution."""

    def __init__(self):
        self.method = "sleep"
        self.kernel32 = None
        self.timer = None
        self.wait_fn = None
        if os.name == "nt":
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CreateWaitableTimerExW.argtypes = [
                    ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32]
                kernel32.CreateWaitableTimerExW.restype = ctypes.c_void_p
                kernel32.SetWaitableTimer.argtypes = [
                    ctypes.c_void_p, ctypes.POINTER(ctypes.c_longlong), ctypes.c_long,
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
                kernel32.SetWaitableTimer.restype = ctypes.c_int
                kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
                kernel32.WaitForSingleObject.restype = ctypes.c_uint32
                handle = kernel32.CreateWaitableTimerExW(
                    None, None, 0x00000002, 0x001F0003)  # high resolution, TIMER_ALL_ACCESS
                if handle:
                    self.kernel32 = kernel32
                    self.timer = handle
                    self.method = "waitable_timer_high_resolution"
            except Exception:
                self.kernel32 = None
                self.timer = None

    def tick(self, interval_ms):
        if self.timer:
            due = ctypes.c_longlong(-int(interval_ms * 10000))
            if self.kernel32.SetWaitableTimer(self.timer, ctypes.byref(due), 0, None, None, 0):
                self.kernel32.WaitForSingleObject(self.timer, 0xFFFFFFFF)
                return
        time.sleep(interval_ms / 1000.0)

    def close(self):
        if self.timer and self.kernel32:
            try:
                self.kernel32.CloseHandle(self.timer)
            except Exception:
                pass
            self.timer = None


def write_json_atomic(path, data):
    temp = path + ".tmp-%d" % os.getpid()
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(temp, path)


def main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--ready", required=True)
    parser.add_argument("--stop", required=True)
    parser.add_argument("--threshold-ms", type=float, default=20.0)
    parser.add_argument("--interval-ms", type=float, default=2.0)
    parser.add_argument("--max-seconds", type=float, default=180.0)
    parser.add_argument("--io-probe-ms", type=float, default=200.0,
                        help="interval between tiny atomic write+flush probes; 0 disables")
    parser.add_argument("--io-threshold-ms", type=float, default=30.0,
                        help="flush latency that counts as a host storage stall")
    args = parser.parse_args(argv)

    ticker = HighResTicker()
    try:
        os.unlink(args.stop)
    except OSError:
        pass
    started = time.perf_counter()
    started_ns = time.monotonic_ns()
    last = started
    gaps = []
    io_stalls = []
    io_samples = 0
    io_max_ms = 0.0
    last_io = started
    io_target = args.out + ".io-target"
    io_temp = args.out + ".io-tmp-%d" % os.getpid()
    samples = 0
    max_gap = 0.0
    # Let the ticker settle before declaring ready.
    ticker.tick(min(max(args.interval_ms, 1.0), 5.0))
    write_json_atomic(args.ready, {
        "pid": os.getpid(), "method": ticker.method,
        "threshold_ms": args.threshold_ms, "interval_ms": args.interval_ms,
        "started_monotonic_ns": started_ns,
    })
    limit = started + max(args.max_seconds, 1.0)
    try:
        while not os.path.exists(args.stop):
            ticker.tick(args.interval_ms)
            now = time.perf_counter()
            gap_ms = (now - last) * 1000.0
            if gap_ms > max_gap:
                max_gap = gap_ms
            if gap_ms >= args.threshold_ms:
                gaps.append({
                    "at_ms": round((now - started) * 1000.0, 3),
                    "gap_ms": round(gap_ms, 3),
                })
            last = now
            samples += 1
            if args.io_probe_ms > 0 and (now - last_io) * 1000.0 >= args.io_probe_ms:
                io_start = time.perf_counter()
                try:
                    with open(io_temp, "wb") as io_file:
                        io_file.write(b"host-watch\n")
                        io_file.flush()
                        os.fsync(io_file.fileno())
                    os.replace(io_temp, io_target)
                except OSError:
                    try:
                        os.unlink(io_temp)
                    except OSError:
                        pass
                io_elapsed = (time.perf_counter() - io_start) * 1000.0
                io_samples += 1
                if io_elapsed > io_max_ms:
                    io_max_ms = io_elapsed
                if io_elapsed >= args.io_threshold_ms:
                    io_stalls.append({
                        "at_ms": round((io_start - started) * 1000.0, 3),
                        "elapsed_ms": round(io_elapsed, 3),
                    })
                last_io = time.perf_counter()
            if now >= limit:
                break
    finally:
        ticker.close()
        for path in (io_target, io_temp):
            try:
                os.unlink(path)
            except OSError:
                pass
    elapsed = time.perf_counter() - started
    result = {
        "method": ticker.method,
        "interval_ms": args.interval_ms,
        "threshold_ms": args.threshold_ms,
        "samples": samples,
        "elapsed_ms": round(elapsed * 1000.0, 3),
        "max_gap_ms": round(max_gap, 3),
        "gaps": gaps,
        "io_probe_ms": args.io_probe_ms,
        "io_threshold_ms": args.io_threshold_ms,
        "io_samples": io_samples,
        "io_max_ms": round(io_max_ms, 3),
        "io_stalls": io_stalls,
        "stopped_by_timeout": not os.path.exists(args.stop),
    }
    write_json_atomic(args.out, result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
