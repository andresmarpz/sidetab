#!/usr/bin/env python3
"""Compare two Sidetab engines with the fake source, round by round.

The engines are started one at a time on the same machine (old, new, new, old, ...), always
with --fake-source, and driven by tools/probe.py through tools/stream_check.py. It measures
startup, connect to first frame and first still, CPU, memory, received frame rate, frame
interval spread, quit time and executable size. Per-frame pipeline telemetry is only included
when both engines print the same fields with the same meaning; otherwise it is left out and
named in the output.

Usage:
    python3 tools/engine_compare.py --old PATH --new PATH --rounds 10 --out results.json
"""
import argparse
import ctypes
import datetime
import json
import math
import os
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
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
    "comparable. On macOS the old Swift engine at the old commit has no --fake-source path, "
    "so the old/new macOS stream comparison did not run."
)

METRICS = [
    # (key, label, unit, higher_is_worse)
    ("startup_listen_ms", "Process start to port listening", "ms", True),
    ("connect_first_frame_ms", "TCP connect to first video frame", "ms", True),
    ("connect_first_still_ms", "TCP connect to first still", "ms", True),
    ("cpu_per_stream_s", "Engine CPU per second of stream (user+system)", "s/s", True),
    ("cpu_per_frame_ms", "Engine CPU per frame", "ms", True),
    ("peak_mem_mb", "Peak memory", "MB", True),
    ("steady_mem_mb", "Steady memory", "MB", True),
    ("fps", "Frames per second received", "fps", False),
    ("frame_interval_p50_ms", "Time between frames p50", "ms", True),
    ("frame_interval_p95_ms", "Time between frames p95", "ms", True),
    ("quit_ms", "Quit time", "ms", True),
    ("exe_size_bytes", "Executable size", "bytes", True),
]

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
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(0.05)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return (time.monotonic() - started_mono) * 1000.0
        finally:
            sock.close()
        time.sleep(0.002)
    raise stream_check.CheckFailure("engine did not listen on port %d within %.0fs" % (port, timeout))


def probe_args_for(scenario, seconds, out_dir):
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
    return args + [
        "--out", os.path.join(out_dir, "out.h264"),
        "--timings", os.path.join(out_dir, "timings.json"),
    ]


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, max(0, int(math.ceil(p * len(sorted_values))) - 1))
    return sorted_values[index]


def run_one(engine_path, engine_name, scenario, round_number, seconds, port):
    out_dir = tempfile.mkdtemp(prefix="sidetab-engine-compare-")
    record = {
        "engine": engine_name,
        "round": round_number,
        "scenario": scenario,
        "port": port,
        "ok": False,
        "error": None,
    }
    engine_proc = None
    try:
        argv = [
            os.path.abspath(engine_path),
            "--control-stdio",
            "--fake-source",
            "--no-bonjour",
            "--port", str(port),
            "--data-dir", os.path.join(out_dir, "engine"),
        ]
        started = time.monotonic()
        engine_proc = stream_check.EngineProcess(argv, out_dir)
        record["startup_listen_ms"] = wait_for_listening(port, started)
        engine_proc.wait_ready()
        engine_proc.ensure_running("after ready")
        if scenario == "regions":
            engine_proc.send_command({"cmd": "configure", "regions": True})
            if not engine_proc.wait_log_contains("regions true", 2.0):
                time.sleep(0.2)
            engine_proc.ensure_running("after configure")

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

        probe_args = probe_args_for(scenario, seconds, out_dir)
        probe_carrier = argparse.Namespace(port=port, probe_args=probe_args)
        code, probe_log_path, run_error = stream_check.run_probe(
            probe_carrier, out_dir, sys.executable
        )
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
        record["exe_size_bytes"] = os.path.getsize(engine_path)

        quit_started = time.monotonic()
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


def format_value(value, key):
    if value is None:
        return "n/a"
    if key == "exe_size_bytes":
        return "%d" % round(value)
    if key == "cpu_per_stream_s":
        return "%.3f" % value
    if key == "cpu_per_frame_ms":
        return "%.3f" % value
    if key in ("frame_interval_p50_ms", "frame_interval_p95_ms"):
        return "%.2f" % value
    return "%.2f" % value


def build_scenario_summary(old_runs, new_runs):
    metrics = {}
    for key, label, unit, higher_is_worse in METRICS:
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


def render_markdown(results):
    lines = ["# Engine comparison", ""]
    lines.append("- Mode: `--fake-source` only in CPU memory.")
    lines.append("- Rounds per engine and scenario: %d; stream seconds per run: %s." % (
        results["rounds"], results["seconds"]))
    lines.append("- Old: `%s` (%d bytes); New: `%s` (%d bytes)." % (
        results["old"]["path"], results["old"]["size_bytes"],
        results["new"]["path"], results["new"]["size_bytes"]))
    lines.append("- Host: %s (%s)." % (
        results["host"]["platform"], results["host"]["machine"]))
    lines.append("- Scope: %s" % SCOPE_NOTE)
    lines.append("- Pipeline telemetry: %s" % TELEMETRY_NOTE)
    lines.append("")
    regressions = []
    improvements = []
    for scenario, data in results["scenarios"].items():
        for key, entry in data["summary"].items():
            if entry.get("real") and entry.get("direction") == "new_slower":
                regressions.append((scenario, key, entry))
            elif entry.get("real") and entry.get("direction") == "new_faster":
                improvements.append((scenario, key, entry))
    fmt = lambda value, key: format_value(value, key)
    lines.append("## Real differences where the new engine is slower")
    if regressions:
        for scenario, key, entry in regressions:
            lines.append("- `%s` / %s: old median %s %s (spread %s) vs new median %s %s (spread %s)." % (
                scenario, entry["label"],
                fmt(entry["old"]["median"], key), entry["unit"],
                fmt(entry["old"]["spread"], key),
                fmt(entry["new"]["median"], key), entry["unit"],
                fmt(entry["new"]["spread"], key)))
    else:
        lines.append("- None.")
    lines.append("")
    lines.append("## Real differences where the new engine is faster")
    if improvements:
        for scenario, key, entry in improvements:
            lines.append("- `%s` / %s: old median %s %s (spread %s) vs new median %s %s (spread %s)." % (
                scenario, entry["label"],
                fmt(entry["old"]["median"], key), entry["unit"],
                fmt(entry["old"]["spread"], key),
                fmt(entry["new"]["median"], key), entry["unit"],
                fmt(entry["new"]["spread"], key)))
    else:
        lines.append("- None.")
    lines.append("")
    for scenario, data in results["scenarios"].items():
        lines.append("### %s" % scenario)
        lines.append("")
        old_failed = [r for r in data["rounds"] if r["engine"] == "old" and not r["ok"]]
        new_failed = [r for r in data["rounds"] if r["engine"] == "new" and not r["ok"]]
        lines.append("Rounds measured per engine: %d; failed old %d, new %d." % (
            results["rounds"], len(old_failed), len(new_failed)))
        if old_failed or new_failed:
            for record in old_failed + new_failed:
                lines.append("- FAILED %s round %s: %s" % (
                    record["engine"], record["round"], record["error"]))
        lines.append("")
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
        for key, label, unit, _ in order:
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
                fmt(old_stats["median"], key) if old_stats else "n/a",
                fmt(old_stats["p95"], key) if old_stats else "n/a",
                fmt(old_stats["spread"], key) if old_stats else "n/a",
                fmt(new_stats["median"], key) if new_stats else "n/a",
                fmt(new_stats["p95"], key) if new_stats else "n/a",
                fmt(new_stats["spread"], key) if new_stats else "n/a",
                fmt(entry["diff_median"], key) if entry.get("diff_median") is not None else "n/a",
                verdict))
        lines.append("")
    return "\n".join(lines)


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
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds must be at least 1")
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    scenarios = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    for scenario in scenarios:
        if scenario not in SCENARIOS:
            parser.error("unknown scenario %r (choose from %s)" % (scenario, ", ".join(SCENARIOS)))
    for path in (args.old, args.new):
        if not os.path.isfile(path):
            parser.error("engine not found: %s" % path)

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
            "size_bytes": os.path.getsize(args.old),
        },
        "new": {
            "path": args.new,
            "size_bytes": os.path.getsize(args.new),
        },
        "scope": SCOPE_NOTE,
        "pipeline_telemetry": {"included": False, "reason": TELEMETRY_NOTE},
        "scenarios": {},
    }

    port_counter = 0
    any_failure = False
    for scenario in scenarios:
        rounds = []
        for round_index in range(args.rounds):
            if round_index % 2 == 0:
                order = [("old", args.old), ("new", args.new)]
            else:
                order = [("new", args.new), ("old", args.old)]
            for side, engine_path in order:
                port = args.port_base + (port_counter % 10)
                port_counter += 1
                record = run_one(
                    engine_path, side, scenario, round_index + 1, args.seconds, port)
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
            "summary": build_scenario_summary(old_runs, new_runs),
        }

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
    return 1 if any_failure else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
