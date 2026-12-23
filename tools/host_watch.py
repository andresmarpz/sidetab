#!/usr/bin/env python3
"""Independent host-stall watcher for tools/engine_compare.py.

Sleeps in short high-resolution ticks and records any tick whose wall-clock gap exceeds the
configured threshold. A stalled host pauses this process too, so its overshoot is visible
without instrumenting the engines or the probe.

Usage (spawned by engine_compare.py for one paired round attempt):
    python3 tools/host_watch.py --out watch.json --ready ready --stop stop \
        --threshold-ms 100 --interval-ms 5 --max-seconds 300
"""
import argparse
import ctypes
import json
import os
import sys
import time


class HighResTicker:
    """Short ticks without changing the process-wide timer resolution."""

    def __init__(self):
        self.method = "sleep"
        self.kernel32 = None
        self.timer = None
        self.wait_fn = None
        self.mac_wait = None
        self.mac_now = None
        self.mac_timebase = (1, 1)
        if sys.platform == "darwin":
            try:
                libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
                libsystem.mach_absolute_time.restype = ctypes.c_uint64
                libsystem.mach_wait_until.argtypes = [ctypes.c_uint64]
                libsystem.mach_wait_until.restype = ctypes.c_int
                class Timebase(ctypes.Structure):
                    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]
                timebase = Timebase()
                libsystem.mach_timebase_info.argtypes = [ctypes.POINTER(Timebase)]
                libsystem.mach_timebase_info.restype = ctypes.c_int
                if (libsystem.mach_timebase_info(ctypes.byref(timebase)) == 0
                        and timebase.denom):
                    self.mac_wait = libsystem.mach_wait_until
                    self.mac_now = libsystem.mach_absolute_time
                    self.mac_timebase = (timebase.numer, timebase.denom)
                    self.method = "mach_wait_until"
                    self._make_realtime(libsystem)
            except Exception:
                self.mac_wait = None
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

    def _make_realtime(self, libsystem):
        """macOS stretches the timers of a background process by tens of ms; a real-time thread is exempt."""
        class TimeConstraint(ctypes.Structure):
            _fields_ = [("period", ctypes.c_uint32), ("computation", ctypes.c_uint32),
                        ("constraint", ctypes.c_uint32), ("preemptible", ctypes.c_int)]
        numer, denom = self.mac_timebase
        ticks_per_ms = 1_000_000.0 * denom / numer
        policy = TimeConstraint(int(5 * ticks_per_ms), int(0.2 * ticks_per_ms),
                                int(1 * ticks_per_ms), 1)
        libsystem.mach_thread_self.restype = ctypes.c_uint32
        libsystem.thread_policy_set.argtypes = [
            ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libsystem.thread_policy_set.restype = ctypes.c_int
        time_constraint_policy = 2
        if libsystem.thread_policy_set(libsystem.mach_thread_self(), time_constraint_policy,
                                       ctypes.byref(policy), 4) == 0:
            self.method = "mach_wait_until_realtime"

    def tick(self, interval_ms):
        if self.mac_wait is not None:
            numer, denom = self.mac_timebase
            delta_ns = interval_ms * 1_000_000.0
            ticks = max(1, int(delta_ns * denom / numer))
            self.mac_wait(self.mac_now() + ticks)
            return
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
    parser.add_argument("--threshold-ms", type=float, default=100.0)
    parser.add_argument("--interval-ms", type=float, default=5.0)
    parser.add_argument("--max-seconds", type=float, default=180.0)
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
    samples = 0
    max_gap = 0.0
    # Let the ticker settle before declaring ready.
    ticker.tick(min(max(args.interval_ms, 1.0), 5.0))
    write_json_atomic(args.ready, {
        "pid": os.getpid(), "method": ticker.method,
        "threshold_ms": args.threshold_ms, "interval_ms": args.interval_ms,
        "started_monotonic_ns": started_ns,
    })
    last = time.perf_counter()
    limit = started + max(args.max_seconds, 1.0)
    try:
        while not os.path.exists(args.stop):
            ticker.tick(args.interval_ms)
            now = time.perf_counter()
            gap_ms = (now - last) * 1000.0
            late_ms = max(0.0, gap_ms - args.interval_ms)
            if gap_ms > max_gap:
                max_gap = gap_ms
            if late_ms >= args.threshold_ms:
                gaps.append({
                    "at_ms": round((now - started) * 1000.0, 3),
                    "gap_ms": round(gap_ms, 3),
                    "late_ms": round(late_ms, 3),
                })
            last = now
            samples += 1
            if now >= limit:
                break
    finally:
        ticker.close()
    elapsed = time.perf_counter() - started
    result = {
        "method": ticker.method,
        "interval_ms": args.interval_ms,
        "threshold_ms": args.threshold_ms,
        "max_late_ms": round(max_gap - args.interval_ms, 3) if max_gap > args.interval_ms else 0.0,
        "samples": samples,
        "elapsed_ms": round(elapsed * 1000.0, 3),
        "max_gap_ms": round(max_gap, 3),
        "gaps": gaps,
        "stopped_by_timeout": not os.path.exists(args.stop),
    }
    write_json_atomic(args.out, result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
