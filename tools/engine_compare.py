#!/usr/bin/env python3
"""Compare two Sidetab engines with the fake source, round by round.

The engines are started one at a time on the same machine (old, new, new, old, ...), always
with --fake-source, and driven by tools/probe.py through tools/stream_check.py. It measures
startup, connect to first frame and first still, CPU, memory, received frame rate, frame
interval spread, quit time and executable size.

With --gate it becomes a build gate: paired bootstrap 95% intervals of the median difference
per metric, with a small floor per metric. Exit codes: 0 pass, 1 slower, 2 inconclusive or
broken. Rounds are fixed before the run; a wide interval is reported as inconclusive instead
of being re-rolled until it turns green.

Usage:
    python3 tools/engine_compare.py --old PATH --new PATH --rounds 10 --out results.json
    python3 tools/engine_compare.py --old PATH --new PATH --gate --out results.json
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

SCENARIOS = ("classic", "hybrid", "stills", "tiled", "regions")

SCOPE_NOTE = (
    "Fake source only: the picture is generated in CPU memory at about 24 fps with pauses by "
    "design (the generator is clamped to 10-30 fps with 7 of 40 ticks idle). These numbers "
    "cover startup, connection, encode, encryption, sending, CPU and memory. They do not "
    "cover real screen capture, display presentation or a real graphics card. The fake "
    "source content, 2400x1600 canvas layout and frame rate were checked in the source of "
    "both engines."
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
    _psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    _psapi.GetProcessMemoryInfo.restype = wintypes.BOOL


def _filetime_seconds(ft):
    return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7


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
        creation = _FILETIME()
        exit_time = _FILETIME()
        kernel = _FILETIME()
        user = _FILETIME()
        if not _kernel32.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_time),
            ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(counters)
        if not _psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return {
            "cpu_s": _filetime_seconds(kernel) + _filetime_seconds(user),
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


def probe_args_for(scenario, seconds, out_dir, no_cursor=False):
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
    return args + [
        "--out", os.path.join(out_dir, "out.h264"),
        "--timings", os.path.join(out_dir, "timings.json"),
    ]


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, max(0, int(math.ceil(p * len(sorted_values))) - 1))
    return sorted_values[index]


def run_one(engine_path, engine_name, scenario, round_number, seconds, port, extra_engine_args=(), keep_intervals=False, probe_no_cursor=False, template_dir=None, probe_template_dir=None):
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
        probe_args = probe_args_for(scenario, seconds, out_dir, probe_no_cursor)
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
        engine_proc = stream_check.EngineProcess(argv, out_dir, high_priority=True)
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


def bootstrap_median_ci(diffs, seed_key, iterations=4000):
    if not diffs:
        return None, None
    rng = random.Random(zlib.crc32(seed_key.encode("utf-8")))
    medians = []
    n = len(diffs)
    for _ in range(iterations):
        sample = [diffs[rng.randrange(n)] for _ in range(n)]
        medians.append(statistics.median(sample))
    medians.sort()
    return percentile(medians, 0.025), percentile(medians, 0.975)


def classify_gate(old_median, new_median, paired_diff_median, ci_low, ci_high, floor, pass_pct=0.05):
    """Positive paired difference means new is worse (slower or bigger)."""
    pass_limit = max(floor, abs(old_median) * pass_pct)
    if ci_low > floor:
        status = "fail"
    elif ci_low > 0.0:
        status = "worse_within_tolerance"
    elif ci_high <= pass_limit:
        status = "pass"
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


def paired_gate(old_values, new_values, higher_is_worse, abs_floor, pct_floor, seed_key,
                pass_pct=0.05):
    """Gate one metric from paired values; positive difference means new is worse."""
    if not old_values and not new_values:
        return {"status": "not_applicable", "reason": "no values in this scenario"}
    if len(old_values) != len(new_values) or not old_values:
        return {"status": "broken", "reason": "paired values missing"}
    diffs = []
    for old_value, new_value in zip(old_values, new_values):
        old_value = float(old_value)
        new_value = float(new_value)
        diffs.append((new_value - old_value) if higher_is_worse else (old_value - new_value))
    old_median = statistics.median(float(v) for v in old_values)
    new_median = statistics.median(float(v) for v in new_values)
    ci_low, ci_high = bootstrap_median_ci(diffs, seed_key)
    floor = max(abs_floor, abs(old_median) * pct_floor)
    result = classify_gate(
        old_median, new_median, statistics.median(diffs), ci_low, ci_high, floor, pass_pct
    )
    result.update({
        "n": len(diffs),
        "old_median": old_median,
        "new_median": new_median,
    })
    return result


def pooled_interval_gate(old_runs, new_runs, key, quantile, seed_key):
    """Paired cluster bootstrap of pooled frame-interval p50/p95 across all rounds."""
    old_by_round = {r["round"]: r for r in old_runs if r.get("ok")}
    new_by_round = {r["round"]: r for r in new_runs if r.get("ok")}
    pairs = []
    for round_number in sorted(set(old_by_round) | set(new_by_round)):
        old_record = old_by_round.get(round_number)
        new_record = new_by_round.get(round_number)
        if not old_record or not new_record:
            return {"status": "broken", "reason": "a paired round failed or missed this metric"}
        old_intervals = old_record.get("frame_intervals_ms")
        new_intervals = new_record.get("frame_intervals_ms")
        if not old_intervals or not new_intervals:
            return {"status": "broken", "reason": "frame intervals missing"}
        pairs.append((old_intervals, new_intervals))
    if not pairs:
        return {"status": "broken", "reason": "no frame intervals"}
    old_all = sorted(float(x) for pair in pairs for x in pair[0])
    new_all = sorted(float(x) for pair in pairs for x in pair[1])
    old_stat = percentile(old_all, quantile)
    new_stat = percentile(new_all, quantile)
    diffs = []
    for old_intervals, new_intervals in pairs:
        diffs.append(
            percentile(sorted(new_intervals), quantile) -
            percentile(sorted(old_intervals), quantile)
        )
    rng = random.Random(zlib.crc32(seed_key.encode("utf-8")))
    n = len(pairs)
    boot = []
    for _ in range(1000):
        picks = [rng.randrange(n) for _ in range(n)]
        old_pool = sorted(float(x) for i in picks for x in pairs[i][0])
        new_pool = sorted(float(x) for i in picks for x in pairs[i][1])
        boot.append(percentile(new_pool, quantile) - percentile(old_pool, quantile))
    boot.sort()
    ci_low = percentile(boot, 0.025)
    ci_high = percentile(boot, 0.975)
    floor = max(0.5, abs(old_stat) * 0.02)
    result = classify_gate(
        old_stat, new_stat, statistics.median(diffs), ci_low, ci_high, floor, 0.05
    )
    result.update({
        "n": len(pairs),
        "old_median": old_stat,
        "new_median": new_stat,
        "pooled": True,
    })
    return result


def evaluate_engine_gate(old_runs, new_runs):
    gate = {}
    old_by_round = {r["round"]: r for r in old_runs}
    new_by_round = {r["round"]: r for r in new_runs}
    for key, label, unit, higher_is_worse, abs_floor in METRICS:
        if key in ("frame_interval_p50_ms", "frame_interval_p95_ms"):
            quantile = 0.5 if key == "frame_interval_p50_ms" else 0.95
            gate[key] = pooled_interval_gate(
                old_runs, new_runs, key, quantile, "engine:pooled:%s:%d" % (key, len(old_runs))
            )
            continue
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
            gate[key] = {"status": "broken", "reason": "a paired round failed or missed this metric"}
            continue
        gate[key] = paired_gate(
            old_values, new_values, higher_is_worse, abs_floor, 0.02,
            "engine:%s:%s" % (key, len(old_values)),
        )
    statuses = [entry["status"] for entry in gate.values() if entry["status"] != "not_applicable"]
    if "broken" in statuses:
        overall = "broken"
    elif "fail" in statuses:
        overall = "fail"
    elif "inconclusive" in statuses:
        overall = "inconclusive"
    else:
        overall = "pass"
    return gate, overall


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


def run_selftest_gate(selftest_path, rounds):
    section = {
        "path": selftest_path,
        "rounds": rounds,
        "rounds_measured": 0,
        "note": SELFTEST_NOTE,
        "metrics": {},
        "status": "broken",
        "error": None,
    }
    per_round = []
    env = os.environ.copy()
    env["SIDETAB_REGIONS_WARP"] = "1"
    env["SIDETAB_CAPTURE_VARIANT"] = "full-cpu,stale-cpu"
    # The round count is fixed before looking at outcomes; extra looks after an
    # inconclusive interval would make the 95% intervals too optimistic.
    for round_number in range(1, rounds + 1):
        try:
            popen_extra = {}
            if os.name == "nt":
                popen_extra["creationflags"] = subprocess.HIGH_PRIORITY_CLASS
            result = subprocess.run(
                [selftest_path], capture_output=True, text=True, timeout=600, env=env,
                **popen_extra
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            section["error"] = "selftest round %d failed to run: %s" % (round_number, error)
            return section
        output = result.stdout + "\n" + result.stderr
        if result.returncode != 0:
            section["error"] = "selftest round %d exited with code %s; tail: %s" % (
                round_number, result.returncode, output[-1500:])
            return section
        old_values, new_values = _parse_selftest_output(output)
        if not old_values or set(old_values) != set(new_values):
            section["error"] = "selftest round %d lacked paired stage values" % round_number
            return section
        per_round.append((old_values, new_values))
        print("selftest round %d: %d paired stage metrics" % (round_number, len(old_values)),
              flush=True)
    keys = sorted(per_round[0][0])
    for key in keys:
        old_values = [item[0][key] for item in per_round]
        new_values = [item[1][key] for item in per_round]
        if "/timer/" in key:
            abs_floor = 0.05 if key.endswith("_p95_ms") else 0.02
        else:
            abs_floor = 0.05
        gate = paired_gate(
            old_values, new_values, True, abs_floor, 0.05,
            "selftest:%s:%d" % (key, len(old_values)), pass_pct=0.0
        )
        gate["old_values"] = old_values
        gate["new_values"] = new_values
        section["metrics"][key] = gate
    statuses = [entry["status"] for entry in section["metrics"].values()]
    if "broken" in statuses:
        section["status"] = "broken"
    elif "fail" in statuses:
        section["status"] = "fail"
    elif "inconclusive" in statuses:
        section["status"] = "inconclusive"
    else:
        section["status"] = "pass"
    section["rounds_measured"] = len(per_round)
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
    elif status == "fail":
        verdict = "fail (new slower)"
    elif status == "inconclusive":
        verdict = "inconclusive"
    elif status == "broken":
        verdict = "broken"
    else:
        verdict = status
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
    lines.append("- Rounds per engine and scenario: %d; stream seconds per run: %s." % (
        results["rounds"], results["seconds"]))
    lines.append("- Old (baseline `%s`): `%s` (%d bytes); New: `%s` (%d bytes)." % (
        results["old"].get("name", os.path.basename(results["old"]["path"])),
        results["old"]["path"], results["old"]["size_bytes"],
        results["new"]["path"], results["new"]["size_bytes"]))
    lines.append("- Host: %s (%s)." % (
        results["host"]["platform"], results["host"]["machine"]))
    lines.append("- Scope: %s" % SCOPE_NOTE)
    lines.append("- Pipeline telemetry: %s" % TELEMETRY_NOTE)
    if results.get("probe_no_cursor"):
        lines.append("- Probe HELLO omits the client-side cursor offer so both engines use the same path.")
    if gate_mode:
        lines.append("- Gate configuration: %s" % GATE_NOTE)
        lines.append("- Gate result: **%s** (exit %s)." % (
            results["gate"]["status"].upper(), results["gate"]["exit_code"]))
    lines.append("")

    regressions = []
    improvements = []
    gate_failures = []
    gate_tolerance = []
    for scenario, data in results["scenarios"].items():
        for key, label, unit, higher_is_worse, _ in METRICS:
            entry = data["summary"][key]
            if gate_mode:
                gate = data.get("gate", {}).get(key, {})
                if gate.get("status") == "fail":
                    gate_failures.append((scenario, key, entry, gate))
                elif gate.get("status") == "worse_within_tolerance":
                    gate_tolerance.append((scenario, key, entry, gate))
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

    baseline_name = results["old"].get("name", os.path.basename(results["old"]["path"]))
    for scenario, data in results["scenarios"].items():
        lines.append("### Scenario `%s` with baseline `%s`" % (scenario, baseline_name))
        lines.append("")
        old_failed = [r for r in data["rounds"] if r["engine"] == "old" and not r["ok"]]
        new_failed = [r for r in data["rounds"] if r["engine"] == "new" and not r["ok"]]
        lines.append("Rounds measured per engine: %d; failed old %d, new %d." % (
            data.get("rounds_measured", results["rounds"]), len(old_failed), len(new_failed)))
        if data.get("status"):
            lines.append("")
            lines.append("Gate scenario status: **%s**." % data["status"].upper())
        if old_failed or new_failed:
            for record in old_failed + new_failed:
                lines.append("- FAILED %s round %s: %s" % (
                    record["engine"], record["round"], record["error"]))
        lines.append("")
        if gate_mode:
            lines.append("| Metric | Old median | Old p95 | Old spread | New median | New p95 | New spread | Paired delta median | 95% CI | Floor | Gate |")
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
        lines.append("Status: **%s**." % selftest.get("status", "broken").upper())
        if selftest.get("error"):
            lines.append("")
            lines.append("Error: %s" % selftest["error"])
        lines.append("")
        lines.append("| Stage metric | Old median | Old spread | New median | New spread | Paired delta | 95% CI | Floor | Gate |")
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


def scenario_run(engine_path, engine_name, scenario, round_number, seconds, port,
                 extra_engine_args=(), keep_intervals=False, probe_no_cursor=False,
                 template_dir=None, probe_template_dir=None):
    return run_one(
        engine_path, engine_name, scenario, round_number, seconds, port,
        extra_engine_args, keep_intervals, probe_no_cursor, template_dir, probe_template_dir)


def main(argv):
    parser = argparse.ArgumentParser(
        description="Interleaved old/new engine comparison with the fake source.")
    parser.add_argument("--old", required=True, help="path to the old engine executable")
    parser.add_argument("--new", required=True, help="path to the new engine executable")
    parser.add_argument("--rounds", type=int, default=10, help="measured rounds per engine")
    parser.add_argument("--out", required=True, help="path to write results JSON")
    parser.add_argument("--seconds", type=float, default=4.0,
                        help="stream seconds per probe run (default 4)")
    parser.add_argument("--port-base", type=int, default=7960,
                        help="first port; ten ports from here are used (default 7960)")
    parser.add_argument("--scenarios", default="classic,hybrid,stills,tiled",
                        help="comma list of: " + ", ".join(SCENARIOS))
    parser.add_argument("--gate", action="store_true",
                        help="gate mode: exit 0 pass, 1 slower, 2 inconclusive or broken")
    parser.add_argument("--baseline-name", default=None,
                        help="name of the old/baseline engine shown in tables")
    parser.add_argument("--no-cursor", action="store_true",
                        help="do not offer the client-side cursor in probe HELLO")
    parser.add_argument("--selftest", default=None,
                        help="Windows native self-test executable for WARP stage gate metrics")
    parser.add_argument("--selftest-rounds", type=int, default=5,
                        help="paired runs of the native self-test stage metrics (default 5)")
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds must be at least 1")
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    if args.selftest_rounds < 1:
        parser.error("--selftest-rounds must be at least 1")
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    for scenario in scenarios:
        if scenario not in SCENARIOS:
            parser.error("unknown scenario %r (choose from %s)" % (scenario, ", ".join(SCENARIOS)))
    for path in (args.old, args.new):
        if not os.path.isfile(path):
            parser.error("engine not found: %s" % path)
    if args.selftest and not os.path.isfile(args.selftest):
        parser.error("selftest not found: %s" % args.selftest)

    started_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = {
        "started_at": started_at,
        "host": {
            "platform": platform.platform(),
            "system": platform.system(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python": platform.python_version(),
        },
        "rounds": args.rounds,
        "seconds": args.seconds,
        "old": {
            "path": args.old,
            "name": args.baseline_name or os.path.basename(args.old),
            "size_bytes": os.path.getsize(args.old),
        },
        "new": {
            "path": args.new,
            "size_bytes": os.path.getsize(args.new),
        },
        "scope": SCOPE_NOTE,
        "pipeline_telemetry": {"included": False, "reason": TELEMETRY_NOTE},
        "scenarios": {},
        "probe_no_cursor": bool(args.no_cursor),
        "gate": {
            "enabled": bool(args.gate),
            "status": "pass",
            "exit_code": 0,
            "engine_args": ["--no-idle-refresh"] if args.gate else [],
        },
    }

    port_counter = 0
    any_failure = False
    overall_gate_statuses = []

    def next_port():
        nonlocal port_counter
        port = args.port_base + (port_counter % 10)
        port_counter += 1
        return port

    def prepare_identity_dir(prefix):
        directory = tempfile.mkdtemp(prefix=prefix)
        order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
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
        return directory

    prepared_engine = prepare_identity_dir("sidetab-engine-prepared-")
    prepared_probe = prepare_identity_dir("sidetab-probe-prepared-")
    try:
        if args.gate:
            # Fixed rounds are chosen before the first result. Stopping only when a
            # row has turned conclusive would bias the confidence intervals.
            for scenario in scenarios:
                records = []
                warmup_records = []
                warmup_extra = ["--no-idle-refresh"]
                for side, engine_path in (("old", args.old), ("new", args.new)):
                    port = next_port()
                    warmup = scenario_run(
                        engine_path, side, scenario, 0, min(1.0, args.seconds), port,
                        warmup_extra, False, args.no_cursor, prepared_engine, prepared_probe)
                    warmup_records.append({
                        "engine": side,
                        "ok": warmup.get("ok"),
                        "error": warmup.get("error"),
                    })
                    print("%s warmup %s: %s" % (
                        scenario, side,
                        "ok" if warmup.get("ok") else "FAILED: %s" % warmup.get("error")),
                        flush=True)
                for next_round in range(1, args.rounds + 1):
                    if next_round % 2 == 1:
                        order = [("old", args.old), ("new", args.new)]
                    else:
                        order = [("new", args.new), ("old", args.old)]
                    run_broken = False
                    for side, engine_path in order:
                        port = next_port()
                        record = scenario_run(
                            engine_path, side, scenario, next_round, args.seconds, port,
                            warmup_extra, True, args.no_cursor, prepared_engine, prepared_probe)
                        record["order"] = "first" if side == order[0][0] else "second"
                        print("%s round %d %-3s: %s" % (
                            scenario, next_round, side,
                            "ok" if record["ok"] else "FAILED: %s" % record["error"]),
                            flush=True)
                        if not record["ok"]:
                            any_failure = True
                            run_broken = True
                        records.append(record)
                        if run_broken:
                            break
                    if run_broken:
                        break
                old_runs = [r for r in records if r["engine"] == "old"]
                new_runs = [r for r in records if r["engine"] == "new"]
                summary = build_scenario_summary(old_runs, new_runs)
                if any_failure or not all(r["ok"] for r in records):
                    gate_entries = {
                        key: {"status": "broken", "reason": "a paired round failed"}
                        for key, _, _, _, _ in METRICS
                    }
                    scenario_status = "broken"
                else:
                    gate_entries, scenario_status = evaluate_engine_gate(old_runs, new_runs)
                results["scenarios"][scenario] = {
                    "rounds": records,
                    "rounds_measured": len([r for r in records if r["engine"] == "new"]),
                    "summary": summary,
                    "gate": gate_entries,
                    "status": scenario_status,
                    "warmup": warmup_records,
                }
                overall_gate_statuses.append(scenario_status)
                if any_failure:
                    break
            if any_failure or "broken" in overall_gate_statuses:
                results["gate"]["status"] = "broken"
                results["gate"]["exit_code"] = 2
            elif "fail" in overall_gate_statuses:
                results["gate"]["status"] = "fail"
                results["gate"]["exit_code"] = 1
            elif "inconclusive" in overall_gate_statuses:
                results["gate"]["status"] = "inconclusive"
                results["gate"]["exit_code"] = 2
            else:
                results["gate"]["status"] = "pass"
                results["gate"]["exit_code"] = 0
            if args.selftest:
                selftest = run_selftest_gate(args.selftest, args.selftest_rounds)
                results["selftest"] = selftest
                if selftest["status"] == "fail" and results["gate"]["exit_code"] == 0:
                    results["gate"]["status"] = "fail"
                    results["gate"]["exit_code"] = 1
                elif selftest["status"] in ("broken", "inconclusive") and results["gate"]["exit_code"] == 0:
                    results["gate"]["status"] = "inconclusive" if selftest["status"] == "inconclusive" else "broken"
                    results["gate"]["exit_code"] = 2
        else:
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
                            (), False, args.no_cursor, prepared_engine, prepared_probe)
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
    finally:
        shutil.rmtree(prepared_engine, ignore_errors=True)
        shutil.rmtree(prepared_probe, ignore_errors=True)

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
    if args.gate:
        return results["gate"]["exit_code"]
    return 1 if any_failure else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
