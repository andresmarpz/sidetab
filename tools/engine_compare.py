#!/usr/bin/env python3
"""Compare two Sidetab engines with the fake source, round by round.

The engines are started one at a time on the same host (alternating old/new order each pair),
always with --fake-source, and driven by tools/probe.py through tools/stream_check.py.

Gate design (fixed before a run; never extended after seeing a result):
- Planned paired-round looks are 20, 40, 80, 160 and 320 accepted pairs (the Windows
  self-test stops at 80: one of its rounds takes about 25 s).
- A row is tested only while undecided. Its two-sided confidence interval uses
  alpha = 0.05 / (number of looks * number of rows) (Bonferroni over planned looks and
  rows), so family-wise error over all looks and rows is at most 5%. A row stops at the
  first look whose interval decides it: fail (ci_low > floor), or within tolerance
  (ci_high <= the pass limit; reported as worse-within-tolerance when ci_low > 0).
  A row with a resolution limit (RESOLUTION_LIMITS_MS, hosted Windows only) that is neither
  keeps sampling to the last look, so a real loss can still be proven; there it passes as
  "not resolved" when ci_high is below the limit. Those rows are listed apart: not proof.
  Rows still undecided after the last look are
  inconclusive, and any inconclusive row makes the gate exit 2 (blocked).
- Paired rows use the exact distribution-free interval for the median difference (the
  order statistics of the sign test).
- Which side runs first is random but balanced: two pairs of each order in every block of
  four (seeded by the scenario name). Strict alternation repeats every four launches, and on
  a 4-core Windows runner one launch in four has several times more long frame gaps, which
  then lands on the same side every time and reports identical engines as slower.
- The startup scenario measures process start to first protocol reply from several launches
  per side and pair; streaming scenarios do not report that row.
- Tail frame-interval rows pool every raw interval from each side's accepted rounds and
  bootstrap whole paired rounds (paired cluster bootstrap of the pooled p50/p95 change),
  instead of taking a median of per-round p95 values.
- Every paired round is watched by an independent host-stall watcher process
  (tools/host_watch.py). If the watcher sees a scheduling gap >= HOST_STALL_THRESHOLD_MS,
  the whole pair is rejected and both sides are repeated, up to HOST_STALL_MAX_RETRIES
  times per pair and HOST_STALL_SCENARIO_BUDGET rejections per scenario; every rejected
  attempt and its reason is kept in the results JSON and logs.
- A late first frame (a slow host disk flush during HELLO) is waited for and stays in the
  data as a sample; it does not break the run.
- CPU time on Windows comes from QueryProcessCycleTime cycles calibrated against QPC
  (not GetProcessTimes' 15.6 ms scheduler ticks); macOS uses proc_pid_rusage nanoseconds.
- The floors in METRICS are fixed and kept unless A/A data justifies a written proposal.

Exit codes: 0 pass, 1 slower, 2 inconclusive or broken.
"""
import argparse
import ctypes
import datetime
import json
import math
import os
import platform
import random
import re
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
def shared_monotonic_ns():
    if hasattr(time, "clock_gettime_ns"):
        try:
            return time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        except (AttributeError, OSError):
            pass
    return time.perf_counter_ns()


sys.path.insert(0, HERE)
import stream_check  # reuses EngineProcess, run_probe and the check error type

# "startup" only launches engines and handshakes; the others stream.
SCENARIOS = ("startup", "classic", "hybrid", "stills", "tiled", "regions")

# Gate design constants (fixed before a run; CLI overrides exist for local harness tests only).
GATE_ALPHA = 0.05
PLANNED_LOOKS = (20, 40, 80, 160, 320)
SELFTEST_MAX_LOOK = 80
# One engine launch is cheap and noisy, so each pair takes the median of several per side.
STARTUP_LAUNCHES = 8
# Rows the hosted Windows runner cannot resolve (measured with identical engines). A row still
# fails when its interval lies above the floor; otherwise it may pass below this limit, in ms.
RESOLUTION_LIMITS_MS = {
    ("classic", "connect_first_frame_ms"): 6.0,
    ("stills", "connect_first_frame_ms"): 6.0,
    ("tiled", "quit_ms"): 20.0,
    ("tiled", "frame_interval_p95_ms"): 9.0,
    ("regions", "frame_interval_p95_ms"): 10.0,
}
# Engine load alone delays the watcher by up to 54 ms on hosted runners, so only longer gaps count.
HOST_STALL_THRESHOLD_MS = 100.0
HOST_STALL_INTERVAL_MS = 5.0
HOST_STALL_MAX_RETRIES = 2
HOST_STALL_SCENARIO_BUDGET = 10
BOOTSTRAP_ITERATIONS = 8000
FIRST_FRAME_GRACE_S = 8.0
SELFTEST_ROWS = 30

SCOPE_NOTE = (
    "Fake source only: the picture is generated in CPU memory at about 24 fps with pauses by "
    "design (the generator is clamped to 10-30 fps with 7 of 40 ticks idle). These numbers "
    "cover startup, connection, encode, encryption, sending, CPU and memory. They do not "
    "cover real screen capture, display presentation or a real graphics card. The fake "
    "source content, 2400x1600 canvas layout and frame rate were checked in the source of "
    "both engines."
)

SCRIPTED_SCOPE_NOTE = (
    "Fake source only: a scripted deterministic scene from engine/lab_scene.blood runs in "
    "CPU memory at the requested 60 or 120 capture rate; the old unscripted 24 fps pattern "
    "is not used. These numbers cover startup, connection, encode, encryption, sending, "
    "CPU and memory. They do not cover real screen capture, display presentation or a real "
    "graphics card. The scripted content and timestamp band were checked by the latency lab."
)

SCRIPTED_GATE_NOTE = (
    "Gate streams run with --no-idle-refresh on both engines with the same scripted scene, "
    "seed and capture fps. Both engines in a Blood-baseline comparison must support "
    "SIDETAB_FAKE_SCENARIO; comparisons against the old engine keep the common unscripted "
    "pattern because that engine ignores the scripted-source variables."
)

TELEMETRY_NOTE = (
    "Per-frame pipeline telemetry is left out: the old Windows engine prints [perf] stage "
    "summaries from its own encoder/send timers every second, while the new Blood engine "
    "prints JSONL sent/frame lines only through the flight recorder socket and does not "
    "run that socket on Windows; the fields and meanings are not shared, so they are not "
    "comparable. On macOS the old Swift engine at the legacy commit has no --fake-source "
    "path, so the legacy macOS stream comparison did not run; the macOS gate uses the last "
    "accepted Blood engine as its baseline."
)

GATE_NOTE = (
    "Gate streams run with --no-idle-refresh on both engines. The fake source pauses trigger "
    "idle-refresh frames whose OS timer jitter dominates the p95 frame gap; with idle refresh "
    "off the pauses are about 3% of intervals and p95 measures steady frame gaps. Idle refresh "
    "itself is covered by the end-to-end stream checks, not by this gate."
)

SELFTEST_NOTE = (
    "Native Windows self-test stage gate on software WARP only: capture variants compare "
    "full-cpu (old path) with stale-cpu (production path on WARP), software encode compares "
    "before with after, and timers compare the old wait with the production queue wait. A "
    "real graphics card is not covered."
)

METRICS = [
    # (key, label, unit, higher_is_worse, absolute_floor)
    ("protocol_reply_ms", "Process start to first protocol reply", "ms", True, 0.5),
    ("connect_first_frame_ms", "TCP connect to first video frame", "ms", True, 0.5),
    ("connect_first_still_ms", "TCP connect to first still", "ms", True, 0.5),
    ("cpu_per_stream_s", "Engine CPU per second of stream (user+system)", "s/s", True, 0.005),
    ("cpu_per_frame_ms", "Engine CPU per frame", "ms", True, 0.5),
    ("peak_mem_mb", "Peak memory", "MB", True, 0.5),
    ("steady_mem_mb", "Steady memory", "MB", True, 0.5),
    ("fps", "Frames per second received", "fps", False, 0.5),
    ("frame_interval_p50_ms", "Time between frames p50", "ms", True, 0.5),
    ("frame_interval_p95_ms", "Time between frames p95", "ms", True, 0.5),
    ("quit_ms", "Quit time", "ms", True, 0.5),
    ("exe_size_bytes", "Executable size", "bytes", True, 0.0),
]
METRIC_DEFS = {item[0]: item for item in METRICS}

if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _psapi = ctypes.WinDLL("psapi", use_last_error=True)

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    try:
        _kernel32.QueryProcessCycleTime.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(ctypes.c_ulonglong)]
        _kernel32.QueryProcessCycleTime.restype = wintypes.BOOL
    except AttributeError:
        pass
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL


_CPU_COUNTER = {
    "method": "ps",
    "cycles_per_second": None,
    "calibrated": False,
}


def _filetime_seconds(ft):
    return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7


def init_cpu_counter():
    """Set up the host's fine-grained process CPU counter before measuring."""
    global _CPU_COUNTER
    if os.name == "nt":
        query = getattr(_kernel32, "QueryProcessCycleTime", None)
        if query is not None:
            handle = _kernel32.GetCurrentProcess()
            readings = []
            for _ in range(3):
                before = ctypes.c_ulonglong(0)
                after = ctypes.c_ulonglong(0)
                if not query(handle, ctypes.byref(before)):
                    break
                t0 = time.perf_counter()
                while time.perf_counter() - t0 < 0.12:
                    pass
                t1 = time.perf_counter()
                if not query(handle, ctypes.byref(after)):
                    break
                if after.value > before.value and t1 > t0:
                    readings.append((after.value - before.value) / (t1 - t0))
            if readings:
                readings.sort()
                rate = readings[len(readings) // 2]
                if 1e8 < rate < 1e12:
                    _CPU_COUNTER = {
                        "method": "win_query_process_cycle_time",
                        "cycles_per_second": rate,
                        "calibrated": True,
                    }
                    return _CPU_COUNTER
        _CPU_COUNTER = {"method": "win_get_process_times", "cycles_per_second": None, "calibrated": True}
        return _CPU_COUNTER
    if sys.platform == "darwin":
        _CPU_COUNTER = {"method": "darwin_proc_pid_rusage", "cycles_per_second": None, "calibrated": True}
        return _CPU_COUNTER
    _CPU_COUNTER = {"method": "ps", "cycles_per_second": None, "calibrated": True}
    return _CPU_COUNTER


def cpu_counter_info():
    return dict(_CPU_COUNTER)


_MAC_LIBPROC = None
_MAC_TIMEBASE = None


def _mac_cpu_seconds(pid):
    global _MAC_LIBPROC, _MAC_TIMEBASE
    try:
        if _MAC_LIBPROC is None:
            lib = ctypes.CDLL("/usr/lib/libproc.dylib")
            lib.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            lib.proc_pid_rusage.restype = ctypes.c_int
            _MAC_LIBPROC = lib
            class _Timebase(ctypes.Structure):
                _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]
            timebase = _Timebase()
            libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            libsystem.mach_timebase_info.argtypes = [ctypes.POINTER(_Timebase)]
            libsystem.mach_timebase_info.restype = ctypes.c_int
            if libsystem.mach_timebase_info(ctypes.byref(timebase)) == 0 and timebase.denom:
                _MAC_TIMEBASE = (timebase.numer, timebase.denom)
            else:
                _MAC_TIMEBASE = (1, 1)
        buffer = ctypes.create_string_buffer(4096)
        if _MAC_LIBPROC.proc_pid_rusage(int(pid), 4, buffer) != 0:
            return None
        user_ticks, system_ticks = struct.unpack_from("<QQ", buffer.raw, 16)
        numer, denom = _MAC_TIMEBASE
        return (user_ticks + system_ticks) * numer / (denom * 1e9)
    except Exception:
        return None


def _parse_ps_time(text):
    parts = [p for p in text.strip().split(":") if p != ""]
    if not parts:
        return None
    seconds = 0.0
    for part in parts:
        try:
            seconds = seconds * 60.0 + float(part)
        except ValueError:
            return None
    return seconds


def sample_process(proc):
    """Engine CPU seconds (user+system), current working set and peak working set."""
    if proc is None or proc.poll() is not None:
        return None
    if os.name == "nt":
        handle = wintypes.HANDLE(int(proc._handle))
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if not _psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        cpu_s = None
        if _CPU_COUNTER["method"] == "win_query_process_cycle_time":
            cycles = ctypes.c_ulonglong(0)
            if _kernel32.QueryProcessCycleTime(handle, ctypes.byref(cycles)):
                cpu_s = cycles.value / _CPU_COUNTER["cycles_per_second"]
        if cpu_s is None:
            creation = _FILETIME()
            exit_time = _FILETIME()
            kernel = _FILETIME()
            user = _FILETIME()
            if not _kernel32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_time),
                ctypes.byref(kernel), ctypes.byref(user)
            ):
                return None
            cpu_s = _filetime_seconds(kernel) + _filetime_seconds(user)
        return {
            "cpu_s": cpu_s,
            "rss_bytes": int(counters.WorkingSetSize),
            "peak_bytes": int(counters.PeakWorkingSetSize),
        }
    try:
        result = subprocess.run(
            ["ps", "-o", "rss=,time=", "-p", str(proc.pid)],
            capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = result.stdout.strip()
    if result.returncode != 0 or not line:
        return None
    parts = line.split(None, 1)
    if len(parts) != 2:
        return None
    try:
        rss_kb = int(parts[0])
    except ValueError:
        return None
    cpu_s = _mac_cpu_seconds(proc.pid) if sys.platform == "darwin" else None
    if cpu_s is None:
        cpu_s = _parse_ps_time(parts[1])
    if cpu_s is None:
        return None
    return {
        "cpu_s": cpu_s,
        "rss_bytes": rss_kb * 1024,
        "peak_bytes": rss_kb * 1024,
    }


def wait_for_listening(port, started_mono, timeout=15.0):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(0.05)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return (time.perf_counter() - started_mono) * 1000.0
        finally:
            sock.close()
        time.sleep(0)
    raise stream_check.CheckFailure("engine did not listen on port %d within %.0fs" % (port, timeout))


def probe_args_for(scenario, seconds, out_dir, no_cursor=False, probe_size=None):
    if scenario == "classic":
        args = ["--seconds", str(seconds)]
    elif scenario == "hybrid":
        args = ["--hybrid", "--seconds", str(seconds)]
    elif scenario == "stills":
        args = ["--stills", "--seconds", str(seconds)]
    elif scenario == "tiled":
        args = [
            "--modes",
            '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]',
            "--seconds", str(seconds),
        ]
    elif scenario == "regions":
        args = ["--hybrid", "--regions", "--seconds", str(seconds)]
    else:
        raise ValueError("unknown scenario %s" % scenario)
    if no_cursor:
        args.append("--no-cursor")
    if probe_size:
        args.extend(["--size", probe_size])
    args.extend(["--first-frame-grace", str(FIRST_FRAME_GRACE_S)])
    return args + [
        "--out", os.path.join(out_dir, "out.h264"),
        "--timings", os.path.join(out_dir, "timings.json"),
    ]


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, max(0, int(math.ceil(p * len(sorted_values))) - 1))
    return sorted_values[index]


def run_one(engine_path, engine_name, scenario, round_number, seconds, port, extra_engine_args=(), keep_intervals=False, probe_no_cursor=False, template_dir=None, probe_template_dir=None, engine_env=None, probe_size=None):
    out_dir = tempfile.mkdtemp(prefix="sidetab-engine-compare-")
    engine_data_dir = os.path.join(out_dir, "engine")
    probe_data_dir = os.path.join(out_dir, "probe")
    for source_dir, target_dir in ((template_dir, engine_data_dir), (probe_template_dir, probe_data_dir)):
        if source_dir and os.path.isdir(source_dir):
            os.makedirs(target_dir, exist_ok=True)
            for name in os.listdir(source_dir):
                source = os.path.join(source_dir, name)
                if os.path.isfile(source):
                    shutil.copy2(source, os.path.join(target_dir, name))
    record = {
        "engine": engine_name,
        "round": round_number,
        "scenario": scenario,
        "port": port,
        "ok": False,
        "error": None,
    }
    engine_proc = None
    probe_proc = None
    probe_log = None
    probe_log_path = None
    try:
        ready_file = os.path.join(out_dir, "probe.ready")
        start_file = os.path.join(out_dir, "engine.start")
        probe_args = probe_args_for(scenario, seconds, out_dir, probe_no_cursor, probe_size)
        probe_carrier = argparse.Namespace(port=port, probe_args=probe_args)
        probe_proc, probe_log_path, probe_log = stream_check.start_probe(
            probe_carrier, out_dir, sys.executable, high_priority=True,
            extra_args=("--ready-file", ready_file, "--start-file", start_file),
        )
        ready_deadline = time.perf_counter() + 20.0
        while not os.path.exists(ready_file):
            if probe_proc.poll() is not None:
                tail = stream_check.read_text(probe_log_path)[-1200:] if probe_log_path else ""
                raise stream_check.CheckFailure(
                    "probe exited with code %s before becoming ready; log: %s" %
                    (probe_proc.returncode, tail))
            if time.perf_counter() >= ready_deadline:
                raise stream_check.CheckFailure("probe did not become ready within 20s")
            time.sleep(0.0005)
        argv = [
            os.path.abspath(engine_path),
            "--control-stdio",
            "--fake-source",
            "--no-bonjour",
            "--port", str(port),
            "--data-dir", engine_data_dir,
        ] + list(extra_engine_args)
        started = shared_monotonic_ns()

        def release_probe():
            temp_path = start_file + ".tmp"
            with open(temp_path, "w", encoding="utf-8") as handle:
                handle.write(str(started))
            os.replace(temp_path, start_file)

        if scenario != "regions":
            release_probe()
        engine_proc = stream_check.EngineProcess(
            argv, out_dir, high_priority=True, env=engine_env)
        engine_proc.wait_ready()
        engine_proc.ensure_running("after ready")
        if scenario == "regions":
            engine_proc.send_command({"cmd": "configure", "regions": True})
            if not engine_proc.wait_log_contains("regions true", 2.0):
                time.sleep(0.2)
            engine_proc.ensure_running("after configure")
            release_probe()

        before = sample_process(engine_proc.proc)
        if before is None:
            raise stream_check.CheckFailure("could not read engine CPU/memory before the probe")

        samples = []
        stop_flag = threading.Event()

        def sampler():
            while not stop_flag.is_set():
                sample = sample_process(engine_proc.proc)
                if sample is not None:
                    samples.append(sample)
                stop_flag.wait(0.1)

        sampler_thread = threading.Thread(target=sampler, daemon=True)
        sampler_thread.start()

        code, probe_log_path, run_error = stream_check.finish_probe(
            probe_proc, probe_log, probe_log_path)
        probe_log = None
        probe_proc = None
        stop_flag.set()
        sampler_thread.join(timeout=2.0)
        after = sample_process(engine_proc.proc)

        probe_text = stream_check.read_text(probe_log_path) if probe_log_path else ""
        timings_path = os.path.join(out_dir, "timings.json")
        timings = None
        if os.path.isfile(timings_path):
            try:
                with open(timings_path, "r", encoding="utf-8") as handle:
                    timings = json.load(handle)
            except (OSError, ValueError):
                timings = None

        if run_error:
            raise stream_check.CheckFailure(run_error)
        if code != 0:
            raise stream_check.CheckFailure(
                "probe exited with code %s; log tail: %s" % (code, probe_text[-1200:])
            )
        if engine_proc.proc.poll() is not None:
            raise stream_check.CheckFailure(
                "engine exited with code %s during the probe" % engine_proc.proc.returncode
            )
        if timings is None:
            raise stream_check.CheckFailure("probe did not write timing data")
        if after is None:
            raise stream_check.CheckFailure("could not read engine CPU/memory after the probe")

        stream_seconds = float(timings.get("stream_seconds") or 0.0)
        frame_count = int(timings.get("frame_count") or 0)
        intervals = sorted(float(x) for x in (timings.get("frame_intervals_ms") or []))
        cpu_delta = max(0.0, after["cpu_s"] - before["cpu_s"])
        record["cpu_seconds_during_probe"] = cpu_delta
        record["stream_seconds"] = stream_seconds
        record["frame_count"] = frame_count
        record["still_count"] = int(timings.get("still_count") or 0)
        record["protocol_reply_ms"] = timings.get("protocol_reply_ms")
        record["listen_ms"] = timings.get("listen_ms")
        record["handshake_done_ms"] = timings.get("handshake_done_ms")
        record["paired_ms"] = timings.get("paired_ms")
        record["client_hello_ms"] = timings.get("client_hello_ms")
        record["config_received_ms"] = timings.get("config_received_ms")
        record["connect_first_frame_ms"] = timings.get("first_frame_ms")
        record["connect_first_still_ms"] = timings.get("first_still_ms")
        record["cpu_per_stream_s"] = cpu_delta / stream_seconds if stream_seconds > 0.0 else None
        record["cpu_per_frame_ms"] = (
            cpu_delta * 1000.0 / frame_count if frame_count > 0 else None
        )

        steady_candidates = [s["rss_bytes"] for s in samples]
        if not steady_candidates and after is not None:
            steady_candidates = [after["rss_bytes"]]
        steady_bytes = statistics.median(steady_candidates) if steady_candidates else None
        peak_candidates = [s["peak_bytes"] for s in samples]
        peak_candidates.append(after["peak_bytes"])
        if os.name != "nt":
            peak_candidates.extend(s["rss_bytes"] for s in samples)
        peak_bytes = max(peak_candidates) if peak_candidates else None
        record["peak_mem_mb"] = peak_bytes / (1024.0 * 1024.0) if peak_bytes is not None else None
        record["steady_mem_mb"] = (
            steady_bytes / (1024.0 * 1024.0) if steady_bytes is not None else None
        )
        record["fps"] = frame_count / stream_seconds if stream_seconds > 0.0 else None
        record["frame_interval_p50_ms"] = percentile(intervals, 0.5)
        record["frame_interval_p95_ms"] = percentile(intervals, 0.95)
        if keep_intervals:
            record["frame_intervals_ms"] = intervals
        record["exe_size_bytes"] = os.path.getsize(engine_path)
        config_gap = None
        if (record.get("config_received_ms") is not None
                and record.get("client_hello_ms") is not None):
            config_gap = record["config_received_ms"] - record["client_hello_ms"]
        if ((record.get("connect_first_frame_ms") or 0.0) > 120.0
                or (config_gap is not None and config_gap > 80.0)):
            try:
                record["engine_log_tail"] = engine_proc.log_text()[-3000:]
            except Exception:
                pass

        quit_elapsed = engine_proc.quit()
        record["quit_ms"] = quit_elapsed * 1000.0
        record["ok"] = True
    except Exception as error:
        record["error"] = "%s: %s" % (type(error).__name__, error)
        if engine_proc is not None:
            try:
                record["engine_log_tail"] = engine_proc.log_text()[-1200:]
            except Exception:
                pass
    finally:
        if probe_proc is not None:
            try:
                probe_proc.kill()
                probe_proc.wait(timeout=5)
            except Exception:
                pass
        if probe_log is not None:
            try:
                probe_log.close()
            except OSError:
                pass
        if engine_proc is not None:
            engine_proc.stop()
            engine_proc.close_files()
        shutil.rmtree(out_dir, ignore_errors=True)
    return record


def summarize(values):
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    sorted_values = sorted(clean)
    return {
        "n": len(sorted_values),
        "median": statistics.median(sorted_values),
        "p95": percentile(sorted_values, 0.95),
        "min": sorted_values[0],
        "max": sorted_values[-1],
        "spread": sorted_values[-1] - sorted_values[0],
    }


HOST_WATCH_SCRIPT = os.path.join(HERE, "host_watch.py")


def start_host_watch(threshold_ms=HOST_STALL_THRESHOLD_MS, interval_ms=HOST_STALL_INTERVAL_MS):
    directory = tempfile.mkdtemp(prefix="sidetab-host-watch-")
    out_path = os.path.join(directory, "watch.json")
    ready_path = os.path.join(directory, "ready")
    stop_path = os.path.join(directory, "stop")
    log_path = os.path.join(directory, "watch.log")
    log = open(log_path, "w", encoding="utf-8")
    argv = [
        sys.executable, HOST_WATCH_SCRIPT,
        "--out", out_path, "--ready", ready_path, "--stop", stop_path,
        "--threshold-ms", str(threshold_ms), "--interval-ms", str(interval_ms),
        "--max-seconds", "300",
    ]
    try:
        popen_extra = {}
        if os.name == "nt":
            # The watcher uses <0.1% CPU; high priority keeps it from being starved by
            # the engines while still freezing when the host/VM itself stalls.
            popen_extra["creationflags"] = subprocess.HIGH_PRIORITY_CLASS
        proc = subprocess.Popen(
            argv, stdout=log, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", **popen_extra)
    except OSError as error:
        log.close()
        shutil.rmtree(directory, ignore_errors=True)
        raise stream_check.CheckFailure("could not start host watcher: %s" % error)
    deadline = time.perf_counter() + 10.0
    while not os.path.exists(ready_path):
        if proc.poll() is not None:
            tail = stream_check.read_text(log_path)[-1200:]
            log.close()
            shutil.rmtree(directory, ignore_errors=True)
            raise stream_check.CheckFailure(
                "host watcher exited with code %s before ready: %s" % (proc.returncode, tail))
        if time.perf_counter() >= deadline:
            proc.kill()
            proc.wait(timeout=5)
            log.close()
            shutil.rmtree(directory, ignore_errors=True)
            raise stream_check.CheckFailure("host watcher did not become ready within 10s")
        time.sleep(0.0005)
    return {
        "proc": proc, "log": log, "directory": directory,
        "out_path": out_path, "stop_path": stop_path, "log_path": log_path,
        "threshold_ms": threshold_ms, "interval_ms": interval_ms,
        "started_monotonic_ns": time.monotonic_ns(),
    }


def stop_host_watch(handle):
    if handle is None:
        return None
    proc = handle["proc"]
    try:
        with open(handle["stop_path"], "w", encoding="utf-8") as stop_file:
            stop_file.write("stop\n")
    except OSError as error:
        try:
            proc.kill()
        except OSError:
            pass
        result = {
            "error": "could not write host watcher stop file: %s" % error,
            "threshold_ms": handle["threshold_ms"], "interval_ms": handle["interval_ms"],
            "gaps": [], "max_gap_ms": None, "stopped_by_timeout": True,
        }
    else:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        result = None
        if os.path.isfile(handle["out_path"]):
            try:
                with open(handle["out_path"], "r", encoding="utf-8") as watch_file:
                    result = json.load(watch_file)
            except (OSError, ValueError) as error:
                result = {"error": "could not read host watcher output: %s" % error}
        if result is None:
            result = {
                "error": "host watcher wrote no output (exit code %s)" % proc.returncode,
                "threshold_ms": handle["threshold_ms"], "interval_ms": handle["interval_ms"],
                "gaps": [], "max_gap_ms": None, "stopped_by_timeout": True,
            }
        result.setdefault("gaps", [])
        result.setdefault("threshold_ms", handle["threshold_ms"])
        result.setdefault("interval_ms", handle["interval_ms"])
        result["log_tail"] = stream_check.read_text(handle["log_path"])[-800:]
    try:
        handle["log"].close()
    except OSError:
        pass
    shutil.rmtree(handle["directory"], ignore_errors=True)
    return result


def median_ci(diffs, alpha=GATE_ALPHA):
    """Exact two-sided interval for the median: [d(k), d(n-k+1)] with P(Bin(n, 1/2) < k) <= alpha/2."""
    ordered = sorted(diffs)
    n = len(ordered)
    total = 2 ** n
    below = 0
    k = 0
    while k < n // 2:
        below += math.comb(n, k)
        if below > total * alpha / 2.0:
            break
        k += 1
    if k == 0:
        return -math.inf, math.inf
    return ordered[k - 1], ordered[n - k]


def classify_gate(old_median, new_median, paired_diff_median, ci_low, ci_high, floor, pass_pct=0.05):
    """Positive paired difference means new is worse (slower or bigger)."""
    pass_limit = max(floor, abs(old_median) * pass_pct)
    if ci_low > floor:
        status = "fail"
    elif ci_high <= pass_limit:
        status = "worse_within_tolerance" if ci_low > 0.0 else "pass"
    else:
        status = "inconclusive"
    if ci_low > 0.0:
        direction = "slower"
    elif ci_high < 0.0:
        direction = "faster"
    else:
        direction = "same"
    return {
        "status": status,
        "direction": direction,
        "paired_diff_median": paired_diff_median,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "floor": floor,
        "pass_limit": pass_limit,
    }


def paired_gate(old_values, new_values, higher_is_worse, abs_floor, pct_floor,
                pass_pct=0.05, alpha=GATE_ALPHA):
    """Gate one metric from paired values; positive difference means new is worse."""
    if not old_values and not new_values:
        return {"status": "not_applicable", "reason": "no values in this scenario",
                "alpha": alpha}
    if len(old_values) != len(new_values) or not old_values:
        return {"status": "broken", "reason": "paired values missing", "alpha": alpha}
    diffs = []
    for old_value, new_value in zip(old_values, new_values):
        old_value = float(old_value)
        new_value = float(new_value)
        diffs.append((new_value - old_value) if higher_is_worse else (old_value - new_value))
    old_median = statistics.median(float(v) for v in old_values)
    new_median = statistics.median(float(v) for v in new_values)
    ci_low, ci_high = median_ci(diffs, alpha)
    floor = max(abs_floor, abs(old_median) * pct_floor)
    result = classify_gate(
        old_median, new_median, statistics.median(diffs), ci_low, ci_high, floor, pass_pct
    )
    result.update({
        "n": len(diffs),
        "old_median": old_median,
        "new_median": new_median,
        "alpha": alpha,
    })
    return result


def pooled_interval_gates(old_runs, new_runs, seed_key, alpha=GATE_ALPHA, look=None):
    """Pool raw frame intervals per side; paired cluster bootstrap of pooled p50 and p95."""
    old_by_round = {r["round"]: r for r in old_runs if r.get("ok")}
    new_by_round = {r["round"]: r for r in new_runs if r.get("ok")}
    pairs = []
    for round_number in sorted(set(old_by_round) | set(new_by_round)):
        old_record = old_by_round.get(round_number)
        new_record = new_by_round.get(round_number)
        if not old_record or not new_record:
            error = {"status": "broken", "reason": "a paired round failed or missed frame intervals",
                     "alpha": alpha}
            return {"frame_interval_p50_ms": dict(error),
                    "frame_interval_p95_ms": dict(error)}
        old_intervals = old_record.get("frame_intervals_ms")
        new_intervals = new_record.get("frame_intervals_ms")
        if not old_intervals or not new_intervals:
            error = {"status": "broken", "reason": "frame intervals missing", "alpha": alpha}
            return {"frame_interval_p50_ms": dict(error),
                    "frame_interval_p95_ms": dict(error)}
        pairs.append((sorted(float(x) for x in old_intervals),
                      sorted(float(x) for x in new_intervals)))
    if not pairs:
        error = {"status": "broken", "reason": "no frame intervals", "alpha": alpha}
        return {"frame_interval_p50_ms": dict(error),
                "frame_interval_p95_ms": dict(error)}
    old_all = sorted(value for pair in pairs for value in pair[0])
    new_all = sorted(value for pair in pairs for value in pair[1])
    stats = {}
    for quantile, key in ((0.5, "frame_interval_p50_ms"), (0.95, "frame_interval_p95_ms")):
        old_stat = percentile(old_all, quantile)
        new_stat = percentile(new_all, quantile)
        stats[key] = {
            "quantile": quantile, "old_stat": old_stat, "new_stat": new_stat,
            "point": new_stat - old_stat, "boot": [],
        }
    rng = random.Random(zlib.crc32(("engine:pooled:%s:%d" % (seed_key, len(pairs))).encode("utf-8")))
    n = len(pairs)
    for _ in range(BOOTSTRAP_ITERATIONS):
        old_pool = []
        new_pool = []
        for _ in range(n):
            old_values, new_values = pairs[rng.randrange(n)]
            old_pool.extend(old_values)
            new_pool.extend(new_values)
        old_pool.sort()
        new_pool.sort()
        stats["frame_interval_p50_ms"]["boot"].append(
            percentile(new_pool, 0.5) - percentile(old_pool, 0.5))
        stats["frame_interval_p95_ms"]["boot"].append(
            percentile(new_pool, 0.95) - percentile(old_pool, 0.95))
    result = {}
    for key, data in stats.items():
        boot = sorted(data["boot"])
        ci_low = percentile(boot, alpha / 2.0)
        ci_high = percentile(boot, 1.0 - alpha / 2.0)
        floor = max(0.5, abs(data["old_stat"]) * 0.02)
        entry = classify_gate(
            data["old_stat"], data["new_stat"], data["point"], ci_low, ci_high, floor, 0.05)
        entry.update({
            "n": n,
            "old_median": data["old_stat"],
            "new_median": data["new_stat"],
            "pooled": True,
            "raw_samples_old": len(old_all),
            "raw_samples_new": len(new_all),
            "alpha": alpha,
        })
        result[key] = entry
    return result


def evaluate_engine_gate(old_runs, new_runs, alpha, decided=None, look=None, active_keys=None,
                         limits=None, final=False):
    gate = {}
    decided = {} if decided is None else decided
    old_by_round = {r["round"]: r for r in old_runs}
    new_by_round = {r["round"]: r for r in new_runs}
    if active_keys is None:
        active_keys = [item[0] for item in METRICS]
    pooled_entries = None
    if any(key in active_keys and key not in decided
           for key in ("frame_interval_p50_ms", "frame_interval_p95_ms")):
        pooled_entries = pooled_interval_gates(
            old_runs, new_runs, "engine:look:%d:%d" % (look, len(old_runs)), alpha, look=look)
    for key, label, unit, higher_is_worse, abs_floor in METRICS:
        if key not in active_keys:
            gate[key] = {"status": "not_applicable", "reason": "not measured in this scenario",
                         "alpha": alpha}
            continue
        if key in decided:
            gate[key] = dict(decided[key])
            continue
        if key in ("frame_interval_p50_ms", "frame_interval_p95_ms") and pooled_entries is not None:
            entry = pooled_entries[key]
        else:
            old_values = []
            new_values = []
            missing = False
            for round_number in sorted(set(old_by_round) | set(new_by_round)):
                old_record = old_by_round.get(round_number)
                new_record = new_by_round.get(round_number)
                if not old_record or not new_record or not old_record.get("ok") or not new_record.get("ok"):
                    missing = True
                    continue
                old_value = old_record.get(key)
                new_value = new_record.get(key)
                if old_value is None and new_value is None:
                    continue
                if old_value is None or new_value is None:
                    missing = True
                    continue
                old_values.append(old_value)
                new_values.append(new_value)
            if missing:
                entry = {"status": "broken", "reason": "a paired round failed or missed this metric",
                         "alpha": alpha}
            else:
                entry = paired_gate(
                    old_values, new_values, higher_is_worse, abs_floor, 0.02, alpha=alpha)
        limit = (limits or {}).get(key)
        if limit:
            entry["resolution_limit"] = limit
            if final and entry["status"] == "inconclusive" and entry.get("ci_high", limit) < limit:
                entry["status"] = "pass_unresolved"
        if entry["status"] not in ("inconclusive", "not_applicable", "broken"):
            entry["decided_at_look"] = look
            decided[key] = dict(entry)
        gate[key] = entry
    statuses = [entry["status"] for entry in gate.values()
                if entry["status"] not in ("not_applicable",)]
    if "broken" in statuses:
        overall = "broken"
    elif "fail" in statuses:
        overall = "fail"
    elif "inconclusive" in statuses:
        overall = "inconclusive"
    else:
        overall = "pass"
    return gate, decided, overall


def build_scenario_summary(old_runs, new_runs):
    metrics = {}
    for key, label, unit, higher_is_worse, _ in METRICS:
        old_stats = summarize([r.get(key) for r in old_runs if r.get("ok")])
        new_stats = summarize([r.get(key) for r in new_runs if r.get("ok")])
        entry = {
            "label": label,
            "unit": unit,
            "higher_is_worse": higher_is_worse,
            "old": old_stats,
            "new": new_stats,
        }
        if old_stats and new_stats:
            diff = new_stats["median"] - old_stats["median"]
            spread = max(old_stats["spread"], new_stats["spread"])
            real = abs(diff) > spread
            worse_new = (diff > 0.0) if higher_is_worse else (diff < 0.0)
            entry.update({
                "diff_median": diff,
                "diff_percent": (diff / old_stats["median"] * 100.0)
                    if old_stats["median"] != 0.0 else None,
                "threshold_spread": spread,
                "real": real,
                "direction": ("new_slower" if worse_new else "new_faster") if real
                    else ("same" if diff == 0.0 else "noise"),
            })
        metrics[key] = entry
    return metrics


def _parse_selftest_output(text):
    old_values = {}
    new_values = {}
    in_capture = False
    scenario = None
    for line in text.splitlines():
        if line.startswith("capture_bench ("):
            in_capture = True
            scenario = None
            continue
        if in_capture:
            if line and not line.startswith(" "):
                in_capture = False
            else:
                match = re.match(r"^  ([^\s].*):\s*$", line)
                if match:
                    scenario = match.group(1).strip()
                    continue
                match = re.match(r"^\s{4}(full-cpu|stale-cpu)\s+total\s+([\d.]+)/([\d.]+)", line)
                if match and scenario:
                    side = "old" if match.group(1) == "full-cpu" else "new"
                    target = old_values if side == "old" else new_values
                    target["selftest/capture/%s/total_p50_ms" % scenario] = float(match.group(2))
                    target["selftest/capture/%s/total_p95_ms" % scenario] = float(match.group(3))
                    continue
        match = re.match(
            r"^(before|after)\s+(\d+)x(\d+)\s+\|\s*([\d.]+)\s*/\s*([\d.]+)\s*"
            r"\|\s*([\d.]+)\s*/\s*([\d.]+)\s*\|\s*([\d.]+)\s*/\s*([\d.]+)\s*"
            r"\|\s*([\d.]+)\s*/\s*([\d.]+)",
            line,
        )
        if match:
            side = "old" if match.group(1) == "before" else "new"
            target = old_values if side == "old" else new_values
            size = "%sx%s" % (match.group(2), match.group(3))
            conv_p50, _conv_p95 = float(match.group(4)), float(match.group(5))
            enc_p50, _enc_p95 = float(match.group(6)), float(match.group(7))
            _copy_p50, _copy_p95 = float(match.group(8)), float(match.group(9))
            total_p50, total_p95 = float(match.group(10)), float(match.group(11))
            target["selftest/encode/%s/conversion_p50_ms" % size] = conv_p50
            target["selftest/encode/%s/encode_p50_ms" % size] = enc_p50
            target["selftest/encode/%s/total_p50_ms" % size] = total_p50
            target["selftest/encode/%s/total_p95_ms" % size] = total_p95
            continue
        match = re.match(
            r"^wait (\d+)us lateness: old p50 [\d.-]+ p95 [\d.-]+ max [\d.-]+ us; "
            r"old\+1ms p50 ([\d.-]+) p95 ([\d.-]+) max [\d.-]+ us; "
            r"new p50 ([\d.-]+) p95 ([\d.-]+) max [\d.-]+ us",
            line,
        )
        if match:
            target_us = match.group(1)
            old_values["selftest/timer/wait_%sus_p50_ms" % target_us] = float(match.group(2)) / 1000.0
            old_values["selftest/timer/wait_%sus_p95_ms" % target_us] = float(match.group(3)) / 1000.0
            new_values["selftest/timer/wait_%sus_p50_ms" % target_us] = float(match.group(4)) / 1000.0
            new_values["selftest/timer/wait_%sus_p95_ms" % target_us] = float(match.group(5)) / 1000.0
            continue
        match = re.match(
            r"^post to wake: old p50 ([\d.-]+) p95 ([\d.-]+) max [\d.-]+ us; "
            r"new p50 ([\d.-]+) p95 ([\d.-]+) max [\d.-]+ us",
            line,
        )
        if match:
            old_values["selftest/timer/post_to_wake_p50_ms"] = float(match.group(1)) / 1000.0
            old_values["selftest/timer/post_to_wake_p95_ms"] = float(match.group(2)) / 1000.0
            new_values["selftest/timer/post_to_wake_p50_ms"] = float(match.group(3)) / 1000.0
            new_values["selftest/timer/post_to_wake_p95_ms"] = float(match.group(4)) / 1000.0
    return old_values, new_values


def selftest_round(selftest_path, round_number):
    """Run the native self-test once; returns (old_values, new_values)."""
    env = os.environ.copy()
    env["SIDETAB_REGIONS_WARP"] = "1"
    env["SIDETAB_CAPTURE_VARIANT"] = "full-cpu,stale-cpu"
    popen_extra = {}
    if os.name == "nt":
        popen_extra["creationflags"] = subprocess.HIGH_PRIORITY_CLASS
    try:
        result = subprocess.run(
            [selftest_path], capture_output=True, text=True, timeout=600, env=env, **popen_extra)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise stream_check.CheckFailure("selftest round %d failed to run: %s" % (round_number, error))
    output = result.stdout + "\n" + result.stderr
    if result.returncode != 0:
        raise stream_check.CheckFailure("selftest round %d exited with code %s; tail: %s" % (
            round_number, result.returncode, output[-1500:]))
    old_values, new_values = _parse_selftest_output(output)
    if not old_values or set(old_values) != set(new_values):
        raise stream_check.CheckFailure("selftest round %d lacked paired stage values" % round_number)
    if len(old_values) != SELFTEST_ROWS:
        raise stream_check.CheckFailure("selftest round %d produced %d rows, expected %d" % (
            round_number, len(old_values), SELFTEST_ROWS))
    return old_values, new_values


def merged_selftest_rounds(paths):
    """Rounds collected by parallel jobs, interleaved so every look spans all hosts."""
    shards = []
    for path in paths:
        with open(path, "r", encoding="utf-8") as handle:
            shards.append(json.load(handle)["rounds"])
    for index in range(max(len(shard) for shard in shards)):
        for shard in shards:
            if index < len(shard):
                yield shard[index]


def run_selftest_gate(rounds, looks, selftest_path):
    looks = list(looks)
    alpha = GATE_ALPHA / (len(looks) * SELFTEST_ROWS)
    section = {
        "path": selftest_path,
        "looks": looks,
        "alpha": alpha,
        "confidence": 1.0 - alpha,
        "rounds_measured": 0,
        "note": SELFTEST_NOTE,
        "metrics": {},
        "look_trace": [],
        "status": "broken",
        "error": None,
    }
    per_round = []
    decided = {}
    last_gate = {}
    # The design is in the module docstring: fixed looks, Bonferroni over looks and rows.
    rounds = iter(rounds)
    for round_number in range(1, looks[-1] + 1):
        try:
            old_values, new_values = next(rounds)
        except stream_check.CheckFailure as error:
            section["error"] = str(error)
            return section
        except StopIteration:
            section["error"] = "selftest has only %d rounds, needs %d" % (len(per_round), looks[-1])
            return section
        per_round.append((old_values, new_values))
        section["rounds_measured"] = len(per_round)
        print("selftest round %d: %d paired stage metrics" % (round_number, len(old_values)),
              flush=True)
        if round_number not in looks:
            continue
        keys = sorted(per_round[0][0])
        current_gate = {}
        for key in keys:
            if key in decided:
                current_gate[key] = dict(decided[key])
                continue
            old_vals = [item[0][key] for item in per_round]
            new_vals = [item[1][key] for item in per_round]
            if "/timer/" in key:
                abs_floor = 0.05 if key.endswith("_p95_ms") else 0.02
            else:
                abs_floor = 0.05
            gate = paired_gate(
                old_vals, new_vals, True, abs_floor, 0.05, pass_pct=0.0, alpha=alpha,
            )
            gate["old_values"] = old_vals
            gate["new_values"] = new_vals
            if gate["status"] not in ("inconclusive", "not_applicable", "broken"):
                gate["decided_at_look"] = round_number
                decided[key] = dict(gate)
            current_gate[key] = gate
        last_gate = current_gate
        section["look_trace"].append({
            "look": round_number,
            "decided": [key for key in keys
                        if current_gate[key].get("decided_at_look") == round_number],
            "statuses": {key: current_gate[key]["status"] for key in keys},
        })
        if all(key in decided for key in keys):
            break
    if not last_gate:
        section["error"] = "selftest produced no planned look"
        return section
    section["metrics"] = last_gate
    statuses = [entry["status"] for entry in last_gate.values()]
    if "broken" in statuses:
        section["status"] = "broken"
    elif "fail" in statuses:
        section["status"] = "fail"
    elif "inconclusive" in statuses:
        section["status"] = "inconclusive"
    else:
        section["status"] = "pass"
    return section

def format_value(value, key):
    if value is None:
        return "n/a"
    if key == "exe_size_bytes":
        return "%d" % round(value)
    if key == "cpu_per_stream_s":
        return "%.3f" % value
    if key in ("cpu_per_frame_ms", "frame_interval_p50_ms", "frame_interval_p95_ms"):
        return "%.2f" % value
    if key.startswith("selftest/timer/"):
        return "%.3f" % value
    return "%.2f" % value


def _gate_table_row(key, label, unit, entry):
    old_stats = entry.get("old")
    new_stats = entry.get("new")
    gate = entry.get("gate") or {}
    status = gate.get("status", "noise")
    if status == "not_applicable":
        verdict = "n/a"
    elif status == "pass":
        verdict = "pass (new faster)" if gate.get("direction") == "faster" else "pass"
    elif status == "worse_within_tolerance":
        verdict = "worse, within tolerance"
    elif status == "pass_unresolved":
        verdict = "pass, not resolved below %g ms" % gate["resolution_limit"]
    elif status == "fail":
        verdict = "fail (new slower)"
    elif status == "inconclusive":
        verdict = "inconclusive"
    elif status == "broken":
        verdict = "broken"
    else:
        verdict = status
    if gate.get("decided_at_look") is not None and status not in ("not_applicable", "broken"):
        verdict += " @%s" % gate["decided_at_look"]
    ci_text = "n/a"
    if gate.get("ci_low") is not None:
        ci_text = "%s .. %s" % (format_value(gate["ci_low"], key), format_value(gate["ci_high"], key))
    return (
        "| %s (%s) | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |"
        % (
            label, unit,
            format_value(old_stats["median"], key) if old_stats else "n/a",
            format_value(old_stats["p95"], key) if old_stats else "n/a",
            format_value(old_stats["spread"], key) if old_stats else "n/a",
            format_value(new_stats["median"], key) if new_stats else "n/a",
            format_value(new_stats["p95"], key) if new_stats else "n/a",
            format_value(new_stats["spread"], key) if new_stats else "n/a",
            format_value(gate.get("paired_diff_median"), key) if gate.get("paired_diff_median") is not None else "n/a",
            ci_text,
            format_value(gate.get("floor"), key) if gate.get("floor") is not None else "n/a",
            verdict,
        )
    )


def render_markdown(results):
    gate_mode = results.get("gate", {}).get("enabled", False)
    lines = ["# Engine comparison", ""]
    lines.append("- Mode: `--fake-source` only in CPU memory%s." % ("; gate mode" if gate_mode else ""))
    if results.get("old") and results.get("new"):
        lines.append("- Planned rounds / looks: %s; stream seconds per run: %s." % (
            results.get("looks") or results["rounds"], results["seconds"]))
        lines.append("- Old (baseline `%s`): `%s` (%d bytes); New: `%s` (%d bytes)." % (
            results["old"].get("name", os.path.basename(results["old"]["path"])),
            results["old"]["path"], results["old"]["size_bytes"],
            results["new"]["path"], results["new"]["size_bytes"]))
    else:
        lines.append("- Self-test-only gate; planned looks: %s." % (results.get("looks"),))
    if results.get("engine_env"):
        lines.append("- Scripted source environment: `%s`." % json.dumps(results["engine_env"], sort_keys=True))
    lines.append("- Host: %s (%s); CPU counter: %s." % (
        results["host"]["platform"], results["host"]["machine"],
        results["host"].get("cpu_counter", {}).get("method", "unknown")))
    lines.append("- Scope: %s" % results.get("scope", SCOPE_NOTE))
    lines.append("- Pipeline telemetry: %s" % TELEMETRY_NOTE)
    if results.get("probe_no_cursor"):
        lines.append("- Probe HELLO omits the client-side cursor offer so both engines use the same path.")
    if gate_mode:
        design = results["gate"].get("design") or {}
        lines.append("- Gate configuration: %s" % results.get("gate", {}).get("configuration_note", GATE_NOTE))
        if design:
            lines.append(
                "- Gate design: fixed looks `%s`; family alpha %s; engine row alpha %s "
                "(%d rows); self-test row alpha %s (%d rows); host-stall threshold %s ms, "
                "max retries %s per pair, %s per scenario; rejected pairs retained in results JSON." % (
                    design.get("planned_looks"), design.get("family_alpha"),
                    design.get("engine_row_alpha"), design.get("engine_rows"),
                    design.get("selftest_row_alpha"), design.get("selftest_rows"),
                    design.get("host_stall_threshold_ms"), design.get("host_stall_max_retries"),
                    design.get("host_stall_scenario_budget")))
        lines.append("- Gate result: **%s** (exit %s)." % (
            results["gate"]["status"].upper(), results["gate"]["exit_code"]))
    lines.append("")

    regressions = []
    improvements = []
    gate_failures = []
    gate_tolerance = []
    gate_inconclusive = []
    gate_unresolved = []
    for scenario, data in results["scenarios"].items():
        for key, label, unit, higher_is_worse, _ in METRICS:
            entry = data["summary"][key]
            if gate_mode:
                gate = data.get("gate", {}).get(key, {})
                if gate.get("status") == "fail":
                    gate_failures.append((scenario, key, entry, gate))
                elif gate.get("status") == "worse_within_tolerance":
                    gate_tolerance.append((scenario, key, entry, gate))
                elif gate.get("status") == "inconclusive":
                    gate_inconclusive.append((scenario, key, entry, gate))
                elif gate.get("status") == "pass_unresolved":
                    gate_unresolved.append((scenario, key, entry, gate))
                continue
            if entry.get("real") and entry.get("direction") == "new_slower":
                regressions.append((scenario, key, entry))
            elif entry.get("real") and entry.get("direction") == "new_faster":
                improvements.append((scenario, key, entry))
    selftest = results.get("selftest")
    if gate_mode and selftest:
        for key, gate in selftest.get("metrics", {}).items():
            fake_entry = {"label": key.replace("selftest/", ""), "unit": ""}
            if gate.get("status") == "fail":
                gate_failures.append(("selftest", key, fake_entry, gate))
            elif gate.get("status") == "worse_within_tolerance":
                gate_tolerance.append(("selftest", key, fake_entry, gate))
            elif gate.get("status") == "inconclusive":
                gate_inconclusive.append(("selftest", key, fake_entry, gate))
    if gate_mode:
        lines.append("## Gate failures where the new engine is slower")
        if gate_failures:
            for scenario, key, entry, gate in gate_failures:
                lines.append(
                    "- `%s` / %s: old median %s %s vs new median %s %s; paired median %+g, "
                    "95%% CI %s .. %s, floor %s." % (
                        scenario, entry["label"],
                        format_value(gate["old_median"], key), entry["unit"],
                        format_value(gate["new_median"], key), entry["unit"],
                        gate["paired_diff_median"], format_value(gate["ci_low"], key),
                        format_value(gate["ci_high"], key), format_value(gate["floor"], key)))
        else:
            lines.append("- None.")
        lines.append("")
        lines.append("## Not resolved below the limit (passed only through it; not proof of no loss)")
        for scenario, key, entry, gate in gate_unresolved:
            lines.append("- `%s` / %s: not resolved below %g ms; estimate %+g ms, 95%% CI %s .. %s "
                         "(floor %s)." % (
                             scenario, entry["label"], gate["resolution_limit"],
                             gate.get("paired_diff_median"), format_value(gate["ci_low"], key),
                             format_value(gate["ci_high"], key), format_value(gate["floor"], key)))
        if not gate_unresolved:
            lines.append("- None.")
        lines.append("")
        lines.append("## New engine worse, within tolerance (not failing the exit code)")
        if gate_tolerance:
            for scenario, key, entry, gate in gate_tolerance:
                lines.append(
                    "- `%s` / %s: old median %s %s vs new median %s %s; paired median %+g, "
                    "95%% CI %s .. %s, floor %s." % (
                        scenario, entry["label"],
                        format_value(gate["old_median"], key), entry["unit"],
                        format_value(gate["new_median"], key), entry["unit"],
                        gate["paired_diff_median"], format_value(gate["ci_low"], key),
                        format_value(gate["ci_high"], key), format_value(gate["floor"], key)))
        else:
            lines.append("- None.")
        lines.append("")
    else:
        lines.append("## Real differences where the new engine is slower")
        if regressions:
            for scenario, key, entry in regressions:
                lines.append("- `%s` / %s: old median %s %s (spread %s) vs new median %s %s (spread %s)." % (
                    scenario, entry["label"],
                    format_value(entry["old"]["median"], key), entry["unit"],
                    format_value(entry["old"]["spread"], key),
                    format_value(entry["new"]["median"], key), entry["unit"],
                    format_value(entry["new"]["spread"], key)))
        else:
            lines.append("- None.")
        lines.append("")
        lines.append("## Real differences where the new engine is faster")
        if improvements:
            for scenario, key, entry in improvements:
                lines.append("- `%s` / %s: old median %s %s (spread %s) vs new median %s %s (spread %s)." % (
                    scenario, entry["label"],
                    format_value(entry["old"]["median"], key), entry["unit"],
                    format_value(entry["old"]["spread"], key),
                    format_value(entry["new"]["median"], key), entry["unit"],
                    format_value(entry["new"]["spread"], key)))
        else:
            lines.append("- None.")
        lines.append("")
        lines.append("## Inconclusive at the final planned look (blocked)")
        if gate_inconclusive:
            for scenario, key, entry, gate in gate_inconclusive:
                lines.append(
                    "- `%s` / %s: old median %s %s vs new median %s %s; paired delta %+g, "
                    "CI %s .. %s, floor %s." % (
                        scenario, entry["label"],
                        format_value(gate.get("old_median"), key), entry["unit"],
                        format_value(gate.get("new_median"), key), entry["unit"],
                        gate["paired_diff_median"], format_value(gate["ci_low"], key),
                        format_value(gate["ci_high"], key), format_value(gate["floor"], key)))
        else:
            lines.append("- None.")
        lines.append("")

    baseline_name = results.get("old", {}).get("name", os.path.basename(results.get("old", {}).get("path", "")))
    for scenario, data in results["scenarios"].items():
        lines.append("### Scenario `%s` with baseline `%s`" % (scenario, baseline_name))
        lines.append("")
        old_failed = [r for r in data["rounds"] if r["engine"] == "old" and not r["ok"]]
        new_failed = [r for r in data["rounds"] if r["engine"] == "new" and not r["ok"]]
        lines.append("Rounds measured per engine: %d; failed old %d, new %d; host-stall pairs rejected: %d; stopped at look: %s." % (
            data.get("rounds_measured", results["rounds"]), len(old_failed), len(new_failed),
            data.get("host_stalls_rejected", 0), data.get("stopped_at_look")))
        if data.get("status"):
            lines.append("")
            lines.append("Gate scenario status: **%s**." % data["status"].upper())
        if old_failed or new_failed:
            for record in old_failed + new_failed:
                lines.append("- FAILED %s round %s: %s" % (
                    record["engine"], record["round"], record["error"]))
        lines.append("")
        if gate_mode:
            lines.append("| Metric | Old median | Old p95 | Old spread | New median | New p95 | New spread | Paired delta | CI | Floor | Gate |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
            order = sorted(
                METRICS,
                key=lambda m: (
                    0 if data.get("gate", {}).get(m[0], {}).get("status") == "fail" else
                    1 if data.get("gate", {}).get(m[0], {}).get("status") == "worse_within_tolerance" else
                    2 if data.get("gate", {}).get(m[0], {}).get("status") == "inconclusive" else
                    3 if data.get("gate", {}).get(m[0], {}).get("status") == "broken" else
                    4 if data.get("gate", {}).get(m[0], {}).get("status") == "pass" else 5,
                    METRICS.index(m),
                ),
            )
            for key, label, unit, _, _ in order:
                entry = data["summary"][key].copy()
                entry["gate"] = data.get("gate", {}).get(key, {})
                lines.append(_gate_table_row(key, label, unit, entry))
        else:
            lines.append("| Metric | Old median | Old p95 | Old spread | New median | New p95 | New spread | New - Old | Verdict |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
            order = sorted(
                METRICS,
                key=lambda m: (
                    0 if data["summary"][m[0]].get("direction") == "new_slower" else
                    1 if data["summary"][m[0]].get("direction") == "new_faster" else 2,
                    METRICS.index(m),
                ),
            )
            for key, label, unit, _, _ in order:
                entry = data["summary"][key]
                old_stats, new_stats = entry["old"], entry["new"]
                if not old_stats and not new_stats:
                    lines.append("| %s (%s) | n/a | n/a | n/a | n/a | n/a | n/a | n/a | n/a |" % (
                        label, unit))
                    continue
                verdict = entry.get("direction", "noise")
                if entry.get("real"):
                    verdict = "real (new slower)" if entry.get("direction") == "new_slower" \
                        else "real (new faster)"
                elif verdict != "same":
                    verdict = "noise"
                lines.append("| %s (%s) | %s | %s | %s | %s | %s | %s | %s | %s |" % (
                    label, unit,
                    format_value(old_stats["median"], key) if old_stats else "n/a",
                    format_value(old_stats["p95"], key) if old_stats else "n/a",
                    format_value(old_stats["spread"], key) if old_stats else "n/a",
                    format_value(new_stats["median"], key) if new_stats else "n/a",
                    format_value(new_stats["p95"], key) if new_stats else "n/a",
                    format_value(new_stats["spread"], key) if new_stats else "n/a",
                    format_value(entry["diff_median"], key) if entry.get("diff_median") is not None else "n/a",
                    verdict))
        lines.append("")

    if selftest:
        lines.append("## Windows native self-test stage gate (software WARP)")
        lines.append("")
        lines.append(SELFTEST_NOTE)
        lines.append("")
        lines.append("Status: **%s**; planned looks: `%s`; row alpha: %s." % (
            selftest.get("status", "broken").upper(), selftest.get("looks"),
            format_value(selftest.get("alpha"), "cpu_per_stream_s") if selftest.get("alpha") is not None else "n/a"))
        if selftest.get("error"):
            lines.append("")
            lines.append("Error: %s" % selftest["error"])
        lines.append("")
        lines.append("| Stage metric | Old median | Old spread | New median | New spread | Paired delta | CI | Floor | Gate |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
        keys = sorted(
            selftest.get("metrics", {}).keys(),
            key=lambda k: (
                0 if selftest["metrics"][k].get("status") == "fail" else
                1 if selftest["metrics"][k].get("status") == "worse_within_tolerance" else
                2 if selftest["metrics"][k].get("status") == "inconclusive" else 3,
                k,
            ),
        )
        for key in keys:
            gate = selftest["metrics"][key]
            old_vals = gate.get("old_values") or []
            new_vals = gate.get("new_values") or []
            old_spread = (max(old_vals) - min(old_vals)) if old_vals else None
            new_spread = (max(new_vals) - min(new_vals)) if new_vals else None
            status = gate.get("status", "broken")
            verdict = {
                "fail": "fail (new slower)",
                "worse_within_tolerance": "worse, within tolerance",
                "pass": "pass (new faster)" if gate.get("direction") == "faster" else "pass",
                "inconclusive": "inconclusive",
                "broken": "broken",
            }.get(status, status)
            if gate.get("decided_at_look") is not None:
                verdict += " @%s" % gate["decided_at_look"]
            lines.append("| %s | %s | %s | %s | %s | %s | %s .. %s | %s | %s |" % (
                key.replace("selftest/", ""),
                format_value(gate.get("old_median"), key),
                format_value(old_spread, key) if old_spread is not None else "n/a",
                format_value(gate.get("new_median"), key),
                format_value(new_spread, key) if new_spread is not None else "n/a",
                format_value(gate.get("paired_diff_median"), key),
                format_value(gate.get("ci_low"), key),
                format_value(gate.get("ci_high"), key),
                format_value(gate.get("floor"), key),
                verdict,
            ))
        lines.append("")
    return "\n".join(lines)


def startup_run(engine_path, engine_name, round_number, ports, template_dir, probe_template_dir,
                engine_env=None, extra_engine_args=()):
    """Median process-start-to-first-protocol-reply over one launch per port."""
    import contextlib
    import io
    import probe

    record = {"engine": engine_name, "round": round_number, "scenario": "startup",
              "port": ports[0], "ok": False, "error": None}
    samples = []
    for port in ports:
        out_dir = tempfile.mkdtemp(prefix="sidetab-engine-startup-")
        engine_proc = None
        connection = None
        output = io.StringIO()
        try:
            data_dir = os.path.join(out_dir, "engine")
            shutil.copytree(template_dir, data_dir)
            probe_dir = os.path.join(out_dir, "probe")
            shutil.copytree(probe_template_dir, probe_dir)
            store = probe.ClientIdentityStore(probe_dir)
            argv = [os.path.abspath(engine_path), "--control-stdio", "--fake-source",
                    "--no-bonjour", "--port", str(port), "--data-dir", data_dir]
            probe._TIMING.clear()
            probe._TIMING["start_ns"] = shared_monotonic_ns()
            engine_proc = stream_check.EngineProcess(
                argv + list(extra_engine_args), out_dir, high_priority=True, env=engine_env)
            with contextlib.redirect_stdout(output):
                connection, _ = probe.connect_and_handshake(
                    "127.0.0.1", port, store, "probe")
            reply_ns = probe._TIMING["protocol_reply_ns"] - probe._TIMING["start_ns"]
            samples.append(reply_ns / 1_000_000.0)
        except (Exception, SystemExit) as error:
            record["error"] = "%s: %s; %s" % (type(error).__name__, error, output.getvalue()[-600:])
            if engine_proc is not None:
                record["engine_log_tail"] = engine_proc.log_text()[-1200:]
            return record
        finally:
            if connection is not None:
                connection.close()
            if engine_proc is not None:
                engine_proc.stop()
                engine_proc.close_files()
            shutil.rmtree(out_dir, ignore_errors=True)
    record["protocol_reply_samples_ms"] = [round(x, 3) for x in samples]
    record["protocol_reply_ms"] = statistics.median(samples)
    record["ok"] = True
    return record


def scenario_run(engine_path, engine_name, scenario, round_number, seconds, port,
                 extra_engine_args=(), keep_intervals=False, probe_no_cursor=False,
                 template_dir=None, probe_template_dir=None, engine_env=None, probe_size=None):
    return run_one(
        engine_path, engine_name, scenario, round_number, seconds, port,
        extra_engine_args, keep_intervals, probe_no_cursor, template_dir, probe_template_dir,
        engine_env=engine_env, probe_size=probe_size)


class QuietLock:
    """A shared measurement lock (flock, like lockf(1)), held for a short block of pairs.

    One pair per turn starves this run when other holders keep the lock for minutes.
    """

    def __init__(self, path, block_s):
        self.path = path
        self.block_s = block_s
        self.handle = None
        self.waited_s = 0.0
        self.longest_hold_s = 0.0

    def __enter__(self):
        if self.path and not self.handle:
            import fcntl
            self.handle = open(self.path, "a")
            started = time.monotonic()
            fcntl.flock(self.handle, fcntl.LOCK_EX)
            self.held_since = time.monotonic()
            self.waited_s += self.held_since - started
        return self

    def __exit__(self, *_):
        if self.handle and time.monotonic() - self.held_since >= self.block_s:
            self.release()
        return False

    def release(self):
        if self.handle:
            self.longest_hold_s = max(self.longest_hold_s, time.monotonic() - self.held_since)
            self.handle.close()
            self.handle = None
            time.sleep(1.0)  # let a waiting process take its turn


def _parse_looks(text):
    try:
        values = [int(part.strip()) for part in text.split(",") if part.strip()]
    except ValueError:
        raise argparse.ArgumentTypeError("looks must be comma-separated integers")
    if not values or values[0] < 1 or any(b <= a for a, b in zip(values, values[1:])):
        raise argparse.ArgumentTypeError("looks must be positive and strictly increasing")
    return tuple(values)


def _look_status(gate_entries):
    statuses = [entry.get("status") for entry in gate_entries.values()]
    if "broken" in statuses:
        return "broken"
    if "fail" in statuses:
        return "fail"
    if "inconclusive" in statuses:
        return "inconclusive"
    return "pass"


def main(argv):
    parser = argparse.ArgumentParser(
        description="Interleaved old/new engine comparison with the fake source.")
    parser.add_argument("--old", default=None, help="path to the old engine executable")
    parser.add_argument("--new", default=None, help="path to the new engine executable")
    parser.add_argument("--rounds", type=int, default=10,
                        help="measured paired rounds in non-gate comparison mode")
    parser.add_argument("--looks", default=",".join(str(x) for x in PLANNED_LOOKS),
                        help="fixed planned accepted-pair looks for gate mode (default 20,40,80,160,320)")
    parser.add_argument("--out", required=True, help="path to write results JSON")
    parser.add_argument("--seconds", type=float, default=4.0,
                        help="stream seconds per probe run (default 4)")
    parser.add_argument("--port-base", type=int, default=7960,
                        help="first port; ten ports from here are used (default 7960)")
    parser.add_argument("--scenarios", default="startup,classic,hybrid,stills,tiled",
                        help="comma list of: " + ", ".join(SCENARIOS))
    parser.add_argument("--gate", action="store_true",
                        help="gate mode: exit 0 pass, 1 slower, 2 inconclusive or broken")
    parser.add_argument("--baseline-name", default=None,
                        help="name of the old/baseline engine shown in tables")
    parser.add_argument("--no-cursor", action="store_true",
                        help="do not offer the client-side cursor in probe HELLO")
    parser.add_argument("--fake-scenario", default=None,
                        help="set SIDETAB_FAKE_SCENARIO for both engines (scripted Blood source)")
    parser.add_argument("--fake-seed", default=None, help="set SIDETAB_FAKE_SEED when scripted")
    parser.add_argument("--capture-fps", type=int, default=None,
                        help="set SIDETAB_CAPTURE_FPS (60 or 120) for scripted scenes")
    parser.add_argument("--probe-size", default=None,
                        help="pass WxH to probe.py --size (same for both engines)")
    parser.add_argument("--selftest", default=None,
                        help="Windows native self-test executable for WARP stage gate metrics")
    parser.add_argument("--selftest-only", action="store_true",
                        help="only run the sequential Windows self-test gate")
    parser.add_argument("--selftest-collect", type=int, default=None,
                        help="only run this many self-test rounds and save them to --out")
    parser.add_argument("--selftest-rounds", nargs="+", default=None,
                        help="gate the self-test rounds saved by --selftest-collect jobs")
    parser.add_argument("--stall-threshold-ms", type=float, default=HOST_STALL_THRESHOLD_MS,
                        help="host watcher gap threshold in ms (default 100)")
    parser.add_argument("--stall-max-retries", type=int, default=HOST_STALL_MAX_RETRIES,
                        help="max host-stall retries per pair (default 2)")
    parser.add_argument("--quiet-lock", default=None,
                        help="gate mode: take this shared lock file for blocks of pairs, not the whole run")
    parser.add_argument("--quiet-block-s", type=float, default=180.0,
                        help="release the quiet lock after this many seconds (default 180)")
    args = parser.parse_args(argv)
    try:
        looks = _parse_looks(args.looks)
    except argparse.ArgumentTypeError as error:
        parser.error(str(error))
    if args.rounds < 1:
        parser.error("--rounds must be at least 1")
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    if args.capture_fps is not None and args.capture_fps not in (60, 120):
        parser.error("--capture-fps must be 60 or 120")
    if args.stall_threshold_ms <= 0:
        parser.error("--stall-threshold-ms must be positive")
    if args.stall_max_retries < 0:
        parser.error("--stall-max-retries must not be negative")
    if args.selftest_collect:
        if not args.selftest:
            parser.error("--selftest-collect requires --selftest")
        rounds = [selftest_round(args.selftest, n) for n in range(1, args.selftest_collect + 1)]
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump({"rounds": rounds}, handle)
        print("collected %d self-test rounds" % len(rounds))
        return 0
    if args.selftest_rounds:
        args.selftest_only = True
    if args.selftest_only:
        if not args.selftest and not args.selftest_rounds:
            parser.error("--selftest-only requires --selftest")
    else:
        if not args.old or not args.new:
            parser.error("--old and --new are required unless --selftest-only is used")
        for path in (args.old, args.new):
            if not os.path.isfile(path):
                parser.error("engine not found: %s" % path)
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    for scenario in scenarios:
        if scenario not in SCENARIOS:
            parser.error("unknown scenario %r (choose from %s)" % (scenario, ", ".join(SCENARIOS)))
    if args.selftest and not os.path.isfile(args.selftest):
        parser.error("selftest not found: %s" % args.selftest)

    cpu_counter = init_cpu_counter()
    started_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    engine_alpha = GATE_ALPHA / (len(looks) * len(METRICS))
    results = {
        "started_at": started_at,
        "host": {
            "platform": platform.platform(),
            "system": platform.system(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python": platform.python_version(),
            "cpu_counter": cpu_counter,
        },
        "rounds": looks[-1] if args.gate else args.rounds,
        "looks": list(looks),
        "seconds": args.seconds,
        "scope": SCOPE_NOTE,
        "pipeline_telemetry": {"included": False, "reason": TELEMETRY_NOTE},
        "scenarios": {},
        "probe_no_cursor": bool(args.no_cursor),
        "gate": {
            "enabled": bool(args.gate or args.selftest_only),
            "status": "pass",
            "exit_code": 0,
            "design": {
                "planned_looks": list(looks),
                "family_alpha": GATE_ALPHA,
                "engine_rows": len(METRICS),
                "engine_row_alpha": engine_alpha,
                "selftest_rows": SELFTEST_ROWS,
                "selftest_row_alpha": GATE_ALPHA / (
                    len([x for x in looks if x <= SELFTEST_MAX_LOOK]) * SELFTEST_ROWS),
                "host_stall_threshold_ms": args.stall_threshold_ms,
                "host_stall_max_retries": args.stall_max_retries,
                "host_stall_scenario_budget": HOST_STALL_SCENARIO_BUDGET,
                "bootstrap_iterations": BOOTSTRAP_ITERATIONS,
            },
            "engine_args": ["--no-idle-refresh"] if args.gate else [],
        },
    }
    if args.probe_size:
        results["probe_size"] = args.probe_size
    if not args.selftest_only:
        results["old"] = {
            "path": args.old,
            "name": args.baseline_name or os.path.basename(args.old),
            "size_bytes": os.path.getsize(args.old),
        }
        results["new"] = {
            "path": args.new,
            "size_bytes": os.path.getsize(args.new),
        }
        if args.fake_scenario or args.capture_fps is not None:
            results["engine_env"] = {}
            if args.fake_scenario:
                results["engine_env"]["SIDETAB_FAKE_SCENARIO"] = args.fake_scenario
                results["engine_env"]["SIDETAB_FAKE_SEED"] = str(args.fake_seed or "1")
            if args.capture_fps is not None:
                results["engine_env"]["SIDETAB_CAPTURE_FPS"] = str(args.capture_fps)

    engine_env = None
    scripted = bool(args.fake_scenario or args.capture_fps is not None)
    if scripted:
        results["scope"] = SCRIPTED_SCOPE_NOTE
        results["gate"]["configuration_note"] = SCRIPTED_GATE_NOTE
    elif args.gate or args.selftest_only:
        results["gate"]["configuration_note"] = GATE_NOTE
    if scripted:
        engine_env = os.environ.copy()
        if args.fake_scenario:
            engine_env["SIDETAB_FAKE_SCENARIO"] = args.fake_scenario
            engine_env["SIDETAB_FAKE_SEED"] = str(args.fake_seed or "1")
        if args.capture_fps is not None:
            engine_env["SIDETAB_CAPTURE_FPS"] = str(args.capture_fps)

    port_counter = 0
    any_failure = False
    quiet = QuietLock(args.quiet_lock, args.quiet_block_s)

    def next_port():
        nonlocal port_counter
        port = args.port_base + (port_counter % 10)
        port_counter += 1
        return port

    def prepared_pair():
        import base64
        import hashlib
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551

        def new_identity(directory):
            directory = tempfile.mkdtemp(prefix=directory)
            while True:
                value = int.from_bytes(os.urandom(32), "big")
                if 1 <= value < order:
                    break
            path = os.path.join(directory, "identity.key")
            with open(path, "wb") as handle:
                handle.write(value.to_bytes(32, "big"))
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            key = ec.derive_private_key(value, ec.SECP256R1())
            pub = key.public_key().public_bytes(
                serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
            return directory, pub, hashlib.sha256(pub).digest()[:16].hex()

        engine_dir, host_pub, host_id = new_identity("sidetab-engine-prepared-")
        probe_dir, client_pub, client_id = new_identity("sidetab-probe-prepared-")
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        trusted = {"clients": [{
            "id": client_id,
            "name": "probe",
            "publicKey": base64.b64encode(client_pub).decode("ascii"),
            "pairedAt": now,
            "lastSeen": now,
        }]}
        hosts = {"hosts": [{
            "id": host_id,
            "name": "engine",
            "publicKey": base64.b64encode(host_pub).decode("ascii"),
            "lastAddress": "127.0.0.1",
            "lastPort": args.port_base,
            "pairedAt": now,
            "lastSeen": now,
        }]}
        for directory, name, obj in ((engine_dir, "trusted.json", trusted),
                                      (probe_dir, "hosts.json", hosts)):
            with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
                json.dump(obj, handle, sort_keys=True, indent=2)
        return engine_dir, probe_dir

    if args.selftest and (args.gate or args.selftest_only):
        # The engine family and self-test family are each Bonferroni-corrected over their
        # planned looks and rows; running the self-test after the engine scenarios keeps
        # the WARP measurement free of streaming CPU contention.
        pass

    if not args.selftest_only:
        prepared_engine, prepared_probe = prepared_pair()
    else:
        prepared_engine = prepared_probe = None
    try:
        if args.gate:
            for scenario in scenarios:
                warmup_records = []
                warmup_extra = ["--no-idle-refresh"]
                for side, engine_path in (("old", args.old), ("new", args.new)):
                    port = next_port()
                    with quiet:
                        if scenario == "startup":
                            warmup = startup_run(
                                engine_path, side, 0, [port], prepared_engine, prepared_probe,
                                engine_env, warmup_extra)
                        else:
                            warmup = scenario_run(
                                engine_path, side, scenario, 0, min(1.0, args.seconds), port,
                                warmup_extra, False, args.no_cursor, prepared_engine,
                                prepared_probe, engine_env=engine_env, probe_size=args.probe_size)
                    warmup_records.append({
                        "engine": side,
                        "ok": warmup.get("ok"),
                        "error": warmup.get("error"),
                    })
                    print("%s warmup %s: %s" % (
                        scenario, side,
                        "ok" if warmup.get("ok") else "FAILED: %s" % warmup.get("error")),
                        flush=True)
                accepted_records = []
                rejected_pairs = []
                look_trace = []
                decided = {}
                if scenario == "startup":
                    active_keys = ["protocol_reply_ms"]
                else:
                    active_keys = [key for key, _, _, _, _ in METRICS
                                   if key != "protocol_reply_ms"
                                   and not (key == "connect_first_still_ms"
                                            and scenario not in ("stills", "hybrid"))]
                gate_entries = {
                    key: ({"status": "inconclusive", "reason": "no look reached"}
                          if key in active_keys else
                          {"status": "not_applicable", "reason": "not measured in this scenario"})
                    for key, _, _, _, _ in METRICS
                }
                scenario_status = "broken"
                stopped_at_look = None
                pair_broken = False
                max_attempts = 1 + args.stall_max_retries
                limits = {key: value for (name, key), value in RESOLUTION_LIMITS_MS.items()
                          if name == scenario and os.name == "nt"}
                order_rng = random.Random(zlib.crc32(("order:" + scenario).encode("utf-8")))
                first_sides = []
                for pair_index in range(1, looks[-1] + 1):
                    if pair_broken:
                        break
                    if not first_sides:
                        first_sides = ["old", "old", "new", "new"]
                        order_rng.shuffle(first_sides)
                    order = [("old", args.old), ("new", args.new)]
                    if first_sides.pop() == "new":
                        order.reverse()
                    accepted_this_pair = None
                    for attempt in range(1, max_attempts + 1):
                        with quiet:
                            watch_handle = start_host_watch(
                                args.stall_threshold_ms, HOST_STALL_INTERVAL_MS)
                            watch_result = None
                            pair_records = []
                            failed_here = False
                            try:
                                for side, engine_path in order:
                                    if scenario == "startup":
                                        record = startup_run(
                                            engine_path, side, pair_index,
                                            [next_port() for _ in range(STARTUP_LAUNCHES)],
                                            prepared_engine, prepared_probe, engine_env,
                                            warmup_extra)
                                    else:
                                        record = scenario_run(
                                            engine_path, side, scenario, pair_index, args.seconds,
                                            next_port(), warmup_extra, True, args.no_cursor,
                                            prepared_engine, prepared_probe, engine_env=engine_env,
                                            probe_size=args.probe_size)
                                    record["round"] = pair_index
                                    record["attempt"] = attempt
                                    record["order"] = "first" if side == order[0][0] else "second"
                                    pair_records.append(record)
                                    print("%s pair %d attempt %d %-3s: %s" % (
                                        scenario, pair_index, attempt, side,
                                        "ok" if record["ok"] else "FAILED: %s" % record["error"]),
                                        flush=True)
                                    if not record["ok"]:
                                        failed_here = True
                                        break
                            finally:
                                watch_result = stop_host_watch(watch_handle)
                        if failed_here:
                            any_failure = True
                            pair_broken = True
                            rejected_pairs.append({
                                "round": pair_index,
                                "attempt": attempt,
                                "reason": "run_failed",
                                "records": pair_records,
                                "host_watch": watch_result,
                            })
                            for record in pair_records:
                                record["host_watch"] = watch_result
                            break
                        gaps = watch_result.get("gaps") or []
                        watch_error = watch_result.get("error")
                        if watch_error:
                            any_failure = True
                            pair_broken = True
                            rejected_pairs.append({
                                "round": pair_index,
                                "attempt": attempt,
                                "reason": "watcher_error: %s" % watch_error,
                                "records": pair_records,
                                "host_watch": watch_result,
                            })
                            break
                        watch_summary = {
                            "method": watch_result.get("method"),
                            "threshold_ms": watch_result.get("threshold_ms"),
                            "interval_ms": watch_result.get("interval_ms"),
                            "samples": watch_result.get("samples"),
                            "max_gap_ms": watch_result.get("max_gap_ms"),
                            "max_late_ms": watch_result.get("max_late_ms"),
                            "gaps": gaps,
                        }
                        for record in pair_records:
                            record["host_watch"] = watch_summary
                        stalled = bool(gaps)
                        budget_left = len(rejected_pairs) < HOST_STALL_SCENARIO_BUDGET
                        if stalled and attempt < max_attempts and budget_left:
                            reason = "host_stall max_gap_ms=%.1f max_late_ms=%s gaps=%d threshold_ms=%.1f" % (
                                watch_result.get("max_gap_ms") or 0.0,
                                watch_result.get("max_late_ms"), len(gaps),
                                watch_result.get("threshold_ms") or args.stall_threshold_ms)
                            rejected_pairs.append({
                                "round": pair_index,
                                "attempt": attempt,
                                "reason": reason,
                                "records": pair_records,
                                "host_watch": watch_result,
                            })
                            print("%s pair %d attempt %d REJECTED: %s; repeating both sides" % (
                                scenario, pair_index, attempt, reason), flush=True)
                            continue
                        if stalled:
                            reason = "host_stall not repeated (retry cap or budget) max_gap_ms=%.1f max_late_ms=%s gaps=%d" % (
                                watch_result.get("max_gap_ms") or 0.0,
                                watch_result.get("max_late_ms"), len(gaps))
                            for record in pair_records:
                                record["host_stall_exhausted"] = reason
                            print("%s pair %d attempt %d accepted WITH WARNING: %s" % (
                                scenario, pair_index, attempt, reason), flush=True)
                        accepted_this_pair = pair_records
                        break
                    if pair_broken:
                        break
                    if accepted_this_pair is None:
                        any_failure = True
                        pair_broken = True
                        break
                    accepted_records.extend(accepted_this_pair)
                    if pair_index in looks:
                        old_runs = [r for r in accepted_records if r["engine"] == "old"]
                        new_runs = [r for r in accepted_records if r["engine"] == "new"]
                        gate_entries, decided, _ = evaluate_engine_gate(
                            old_runs, new_runs, engine_alpha, decided=decided, look=pair_index,
                            active_keys=active_keys, limits=limits,
                            final=pair_index == looks[-1])
                        statuses = {key: entry.get("status") for key, entry in gate_entries.items()}
                        newly_decided = [key for key, entry in gate_entries.items()
                                         if entry.get("decided_at_look") == pair_index]
                        undecided = [key for key in active_keys
                                     if key not in decided
                                     and gate_entries.get(key, {}).get("status") == "inconclusive"]
                        look_trace.append({
                            "look": pair_index,
                            "accepted_pairs": len(new_runs),
                            "decided": newly_decided,
                            "undecided": undecided,
                            "statuses": statuses,
                        })
                        print("%s look %d (%d accepted pairs): decided %s; undecided %s" % (
                            scenario, pair_index, len(new_runs),
                            ",".join("%s=%s" % (key, gate_entries[key]["status"])
                                     for key in newly_decided) or "none",
                            ",".join(undecided) or "none"), flush=True)
                        if not undecided and "broken" not in statuses.values():
                            stopped_at_look = pair_index
                            break
                old_runs = [r for r in accepted_records if r["engine"] == "old"]
                new_runs = [r for r in accepted_records if r["engine"] == "new"]
                if not pair_broken and accepted_records:
                    gate_entries, decided, _ = evaluate_engine_gate(
                        old_runs, new_runs, engine_alpha, decided=decided,
                        look=len(new_runs), active_keys=active_keys, limits=limits,
                        final=len(new_runs) == looks[-1])
                if pair_broken or any(entry.get("status") == "broken"
                                      for entry in gate_entries.values()):
                    scenario_status = "broken"
                else:
                    scenario_status = _look_status(gate_entries)
                results["scenarios"][scenario] = {
                    "rounds": accepted_records,
                    "rounds_measured": len(new_runs),
                    "rejected_pairs": rejected_pairs,
                    "pairs_attempted": len(new_runs) + len(rejected_pairs),
                    "host_stalls_rejected": len(rejected_pairs),
                    "looks": list(looks),
                    "look_trace": look_trace,
                    "stopped_at_look": stopped_at_look,
                    "summary": build_scenario_summary(old_runs, new_runs),
                    "gate": gate_entries,
                    "status": scenario_status,
                    "warmup": warmup_records,
                    "alpha": engine_alpha,
                }
                if any_failure or scenario_status == "broken":
                    break
            if any_failure or any(sc.get("status") == "broken"
                                  for sc in results["scenarios"].values()):
                results["gate"]["status"] = "broken"
                results["gate"]["exit_code"] = 2
            elif any(sc.get("status") == "fail" for sc in results["scenarios"].values()):
                results["gate"]["status"] = "fail"
                results["gate"]["exit_code"] = 1
            elif any(sc.get("status") == "inconclusive" for sc in results["scenarios"].values()):
                results["gate"]["status"] = "inconclusive"
                results["gate"]["exit_code"] = 2
            else:
                results["gate"]["status"] = "pass"
                results["gate"]["exit_code"] = 0
        elif not args.selftest_only:
            for scenario in scenarios:
                rounds = []
                for round_index in range(args.rounds):
                    if round_index % 2 == 0:
                        order = [("old", args.old), ("new", args.new)]
                    else:
                        order = [("new", args.new), ("old", args.old)]
                    for side, engine_path in order:
                        port = next_port()
                        record = scenario_run(
                            engine_path, side, scenario, round_index + 1, args.seconds, port,
                            (), False, args.no_cursor, prepared_engine, prepared_probe,
                            engine_env=engine_env, probe_size=args.probe_size)
                        record["order"] = "first" if side == order[0][0] else "second"
                        print("%s round %d %-3s: %s" % (
                            scenario, round_index + 1, side,
                            "ok" if record["ok"] else "FAILED: %s" % record["error"]),
                            flush=True)
                        if not record["ok"]:
                            any_failure = True
                        rounds.append(record)
                old_runs = [r for r in rounds if r["engine"] == "old"]
                new_runs = [r for r in rounds if r["engine"] == "new"]
                results["scenarios"][scenario] = {
                    "rounds": rounds,
                    "rounds_measured": len(new_runs),
                    "summary": build_scenario_summary(old_runs, new_runs),
                }
        if (args.selftest or args.selftest_rounds) and (args.gate or args.selftest_only):
            rounds = (merged_selftest_rounds(args.selftest_rounds) if args.selftest_rounds else
                      (selftest_round(args.selftest, n) for n in range(1, SELFTEST_MAX_LOOK + 1)))
            selftest = run_selftest_gate(
                rounds, [x for x in looks if x <= SELFTEST_MAX_LOOK],
                args.selftest or "merged rounds")
            results["selftest"] = selftest
            if args.selftest_only:
                if selftest["status"] == "fail":
                    results["gate"]["status"] = "fail"
                    results["gate"]["exit_code"] = 1
                elif selftest["status"] in ("broken", "inconclusive"):
                    results["gate"]["status"] = "inconclusive" if selftest["status"] == "inconclusive" else "broken"
                    results["gate"]["exit_code"] = 2
                else:
                    results["gate"]["status"] = "pass"
                    results["gate"]["exit_code"] = 0
            elif selftest["status"] == "fail" and results["gate"]["exit_code"] == 0:
                results["gate"]["status"] = "fail"
                results["gate"]["exit_code"] = 1
            elif selftest["status"] in ("broken", "inconclusive") and results["gate"]["exit_code"] == 0:
                results["gate"]["status"] = "inconclusive" if selftest["status"] == "inconclusive" else "broken"
                results["gate"]["exit_code"] = 2
    finally:
        if prepared_engine:
            shutil.rmtree(prepared_engine, ignore_errors=True)
        if prepared_probe:
            shutil.rmtree(prepared_probe, ignore_errors=True)

    quiet.release()
    if args.quiet_lock:
        results["quiet_lock"] = {"path": args.quiet_lock, "waited_s": round(quiet.waited_s, 1),
                                 "longest_hold_s": round(quiet.longest_hold_s, 1)}
    markdown = render_markdown(results)
    results["markdown"] = markdown
    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(results, handle, indent=2)
        handle.write("\n")
    print()
    print(markdown)
    print()
    print("wrote %s" % args.out)
    if args.gate or args.selftest_only:
        return results["gate"]["exit_code"]
    return 1 if any_failure else 0

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
