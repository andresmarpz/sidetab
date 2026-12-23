#!/usr/bin/env python3
"""Read sidetab-benchmark-result.json or .zip and print the readable summary and recommendations."""
import argparse
import json
import math
import statistics
import sys
import zipfile


def load_result(path):
    if str(path).lower().endswith(".zip"):
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            target = "result.json" if "result.json" in names else next(
                (n for n in names if n.endswith("result.json")), None)
            if target is None:
                raise ValueError("zip contains no result.json")
            return json.loads(archive.read(target).decode("utf-8"))
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def pct(values, q):
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return None
    idx = min(len(vals) - 1, max(0, int(math.ceil(q * len(vals))) - 1))
    return vals[idx]


def summarize(values):
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return None
    return {
        "n": len(vals),
        "median": statistics.median(vals),
        "p50": statistics.median(vals),
        "p95": pct(vals, 0.95),
        "min": min(vals),
        "max": max(vals),
    }


def fmt(value, digits=2):
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    try:
        return ("%." + str(digits) + "f") % float(value)
    except (TypeError, ValueError):
        return str(value)


def bootstrap_median_ci(diffs, iterations=2000, seed=12345):
    clean = [float(v) for v in diffs if v is not None]
    if not clean:
        return None, None
    import random
    rng = random.Random(seed)
    n = len(clean)
    medians = []
    for _ in range(iterations):
        sample = [clean[rng.randrange(n)] for _ in range(n)]
        medians.append(statistics.median(sample))
    medians.sort()
    return pct(medians, 0.025), pct(medians, 0.975)


def bootstrap_diff_ci(a, b, iterations=1500, seed=4242):
    """95% CI of median(a) - median(b) by independent resampling."""
    a = [float(v) for v in a if v is not None]
    b = [float(v) for v in b if v is not None]
    if not a or not b:
        return None, None
    import random
    rng = random.Random(seed)
    diffs = []
    na, nb = len(a), len(b)
    for _ in range(iterations):
        sa = [a[rng.randrange(na)] for _ in range(na)]
        sb = [b[rng.randrange(nb)] for _ in range(nb)]
        diffs.append(statistics.median(sa) - statistics.median(sb))
    diffs.sort()
    return pct(diffs, 0.025), pct(diffs, 0.975)


def engine_runs(part):
    data = (part or {}).get("data") or {}
    return data.get("runs") or []


def run_metric(run, key):
    if key == "protocol_reply_ms":
        return run.get("protocol_reply_ms")
    if key == "connect_first_frame_ms":
        return run.get("connect_first_frame_ms")
    if key == "connect_first_still_ms":
        return run.get("connect_first_still_ms")
    if key == "encode_ms":
        perf = run.get("perf") or {}
        entry = perf.get("set.encode") or perf.get("t100.mft") or perf.get("t0.mft")
        return entry.get("p50") if isinstance(entry, dict) else None
    if key == "cpu_per_frame_ms":
        return run.get("cpu_per_frame_ms")
    if key == "fps":
        return run.get("fps")
    if key in ("frame_interval_p50_ms", "frame_interval_p95_ms", "frame_interval_p99_ms"):
        intervals = run.get("frame_intervals_ms") or []
        if not intervals:
            return None
        q = {"frame_interval_p50_ms": 0.50, "frame_interval_p95_ms": 0.95,
             "frame_interval_p99_ms": 0.99}[key]
        return pct(intervals, q)
    if key == "peak_mem_mb":
        return run.get("peak_mem_mb")
    return run.get(key)


ENGINE_METRICS = [
    ("protocol_reply_ms", "start to first protocol reply", "ms", True, 0.25),
    ("connect_first_frame_ms", "connect to first frame", "ms", True, 0.25),
    ("connect_first_still_ms", "connect to first still", "ms", True, 0.25),
    ("encode_ms", "encode p50 (perf)", "ms", True, 0.05),
    ("cpu_per_frame_ms", "CPU per frame", "ms", True, 0.05),
    ("fps", "frames per second", "fps", False, 0.5),
    ("frame_interval_p50_ms", "pacing p50", "ms", True, 0.2),
    ("frame_interval_p95_ms", "pacing p95", "ms", True, 0.5),
    ("frame_interval_p99_ms", "pacing p99", "ms", True, 0.5),
    ("peak_mem_mb", "peak memory", "MB", True, 0.5),
    ("steady_mem_mb", "steady memory", "MB", True, 0.5),
]


def engine_table(result):
    engines = (result.get("parts") or {}).get("engines") or {}
    data = engines.get("data") or {}
    runs = data.get("runs") or []
    if not runs:
        return ["## Old vs new engine", "", "Engine comparison did not produce results.", ""]
    modes_present = []
    for mode in ("classic", "tiled", "hybrid", "stills"):
        if any(r.get("scenario") == mode for r in runs):
            modes_present.append(mode)
    rows = []
    for mode in modes_present:
        old = [r for r in runs if r.get("scenario") == mode and r.get("engine") == "old" and r.get("ok")]
        new = [r for r in runs if r.get("scenario") == mode and r.get("engine") == "new" and r.get("ok")]
        old_by_round = {r.get("round"): r for r in old}
        new_by_round = {r.get("round"): r for r in new}
        for key, label, unit, higher_worse, floor in ENGINE_METRICS:
            pairs = []
            for rnd in sorted(set(old_by_round) & set(new_by_round)):
                ov = run_metric(old_by_round[rnd], key)
                nv = run_metric(new_by_round[rnd], key)
                if ov is None or nv is None:
                    continue
                pairs.append((float(ov), float(nv)))
            if not pairs:
                continue
            diffs = []
            for ov, nv in pairs:
                # positive means new is worse
                diffs.append((nv - ov) if higher_worse else (ov - nv))
            med_diff = statistics.median(diffs)
            ci_low, ci_high = bootstrap_median_ci(diffs)
            old_med = statistics.median(ov for ov, _ in pairs)
            new_med = statistics.median(nv for _, nv in pairs)
            limit = max(floor, abs(old_med) * 0.03)
            if ci_low is not None and ci_low > limit:
                verdict = "LOSS"
                rank = 0
            elif ci_low is not None and ci_low > 0:
                verdict = "loss (small)"
                rank = 1
            elif ci_high is not None and ci_high < -limit:
                verdict = "win"
                rank = 3
            elif ci_high is not None and ci_high < 0:
                verdict = "win (small)"
                rank = 2
            else:
                verdict = "noise"
                rank = 2
            rows.append({
                "mode": mode, "metric": label, "unit": unit,
                "old": old_med, "new": new_med, "diff": med_diff,
                "verdict": verdict, "rank": rank,
                "relative": (med_diff / abs(old_med) * 100.0) if old_med else 0.0,
            })
    rows.sort(key=lambda r: (r["rank"], -abs(r["relative"]) if r["rank"] <= 1 else r["rank"], r["mode"], r["metric"]))
    lines = ["## Old Rust engine vs new Blood engine (losses first)", "",
             "Negative delta means the new engine is faster; positive means it loses. "
             "Noise rule: paired bootstrap 95% interval of the median difference against a small floor.", "",
             "| Mode | Metric | Old | New | Delta | Verdict |",
             "|---|---|---:|---:|---:|---|"]
    for r in rows:
        lines.append("| %s | %s (%s) | %s | %s | %+.2f | %s |" % (
            r["mode"], r["metric"], r["unit"], fmt(r["old"]), fmt(r["new"]), r["diff"], r["verdict"]))
    lines.append("")
    # GPU load summary if the Windows GPU Engine performance counters were readable.
    # Process and whole-machine values are separate measurements and never substituted for each other.
    gpu_rows = []
    for mode in modes_present:
        row = {"mode": mode}
        any_data = False
        for side in ("old", "new"):
            entries = [r.get("gpu") for r in runs
                       if r.get("scenario") == mode and r.get("engine") == side
                       and r.get("ok") and isinstance(r.get("gpu"), dict)]
            process_avgs, process_maxes = [], []
            total_avgs, total_maxes = [], []
            process_missing = False
            for gpu in entries:
                proc_avg = gpu.get("process_util_avg_pct")
                if proc_avg is not None:
                    process_avgs.append(float(proc_avg))
                    process_maxes.append(float(gpu.get("process_util_max_pct") or 0.0))
                elif gpu.get("process_visible") is False:
                    process_missing = True
                total_avg = gpu.get("total_util_avg_pct")
                if total_avg is not None:
                    total_avgs.append(float(total_avg))
                    total_maxes.append(float(gpu.get("total_util_max_pct") or 0.0))
            if process_avgs:
                row[side + "_process"] = "%.1f / %.1f" % (
                    statistics.median(process_avgs), max(process_maxes))
                any_data = True
            elif process_missing:
                row[side + "_process"] = "n/a (process not visible to the counter)"
                any_data = True
            else:
                row[side + "_process"] = "n/a"
            if total_avgs:
                row[side + "_total"] = "%.1f / %.1f" % (
                    statistics.median(total_avgs), max(total_maxes))
                any_data = True
            else:
                row[side + "_total"] = "n/a"
        if any_data:
            gpu_rows.append(row)
    if gpu_rows:
        lines.append("GPU load during engine runs (avg / max percent, GPU Engine counters, no admin):")
        lines.append("Process = engine PID plus its children. Whole machine = sum of all GPU Engine instances. They are different measurements.")
        lines.append("")
        lines.append("| Mode | Old process | New process | Old whole machine | New whole machine |")
        lines.append("|---|---|---:|---:|---:|")
        for row in gpu_rows:
            lines.append("| %s | %s | %s | %s | %s |" % (
                row["mode"], row["old_process"], row["new_process"],
                row["old_total"], row["new_total"]))
        lines.append("")
    errs = data.get("errors") or []
    if errs:
        lines.append("Engine run errors: %d (see result.json)." % len(errs))
        lines.append("")
    return lines


ROLE_METRICS = (
    # label, perf stage or run field, statistic, decides under load
    ("capture to send p50", "cap.sent", "p50", True),
    ("capture to send p95", "cap.sent", "p95", True),
    ("encode p50", "set.encode", "p50", False),
    ("encode p95", "set.encode", "p95", True),
    ("frame interval p95", "frame_interval", "p95", False),
    ("frame interval p99", "frame_interval", "p99", False),
    ("pacing timer late p95", "pace.late", "p95", False),
)


def role_value(run, key, stat):
    if key == "frame_interval":
        return run.get("frame_interval_%s_ms" % stat)
    return ((run.get("perf") or {}).get(key) or {}).get(stat)


def role_compare(pairs):
    """pairs of (priority, mmcss) per round. Clear: 5% and 0.2 ms, in 80% of at least four rounds."""
    priority = statistics.median(a for a, _ in pairs)
    mmcss = statistics.median(b for _, b in pairs)
    delta = statistics.median(b - a for a, b in pairs)
    limit = max(0.2, abs(priority) * 0.05)
    better = sum(1 for a, b in pairs if b < a)
    worse = sum(1 for a, b in pairs if b > a)
    verdict = "no clear difference"
    if len(pairs) >= 4 and delta < -limit and better >= 0.8 * len(pairs):
        verdict = "MMCSS better"
    elif len(pairs) >= 4 and delta > limit and worse >= 0.8 * len(pairs):
        verdict = "MMCSS worse"
    return priority, mmcss, delta, better, verdict


def role_engine_rows(runs):
    rows = []
    for load in ("idle", "loaded"):
        for scenario in ("classic", "tiled", "hybrid", "stills"):
            good = {}
            for run in runs:
                if (run.get("load") == load and run.get("scenario") == scenario and run.get("ok")
                        and run.get("thread_role_seen") == run.get("engine")):
                    good[(run["engine"], run.get("round"))] = run
            rounds = sorted({r for _, r in good})
            for label, key, stat, decides in ROLE_METRICS:
                pairs = []
                for r in rounds:
                    if ("priority", r) in good and ("mmcss", r) in good:
                        a = role_value(good[("priority", r)], key, stat)
                        b = role_value(good[("mmcss", r)], key, stat)
                        if a is not None and b is not None:
                            pairs.append((float(a), float(b)))
                if pairs:
                    rows.append((load, scenario, label, decides, len(pairs), role_compare(pairs)))
    return rows


def role_capture_rows(roles):
    rows = []
    for load in ("idle", "loaded"):
        variants = roles.get(load) or {}
        for scenario in ("small", "full"):
            priority = (variants.get("priority") or {}).get(scenario) or []
            mmcss = (variants.get("mmcss") or {}).get(scenario) or []
            for stat in ("p50", "p95", "p99"):
                pairs = []
                for a, b in zip(priority, mmcss):
                    av = (a.get("capture_ms") or {}).get(stat) if a.get("ok") else None
                    bv = (b.get("capture_ms") or {}).get(stat) if b.get("ok") else None
                    if av is not None and bv is not None and a.get("frames") and b.get("frames"):
                        pairs.append((float(av), float(bv)))
                if pairs:
                    rows.append((load, scenario, "capture " + stat, stat == "p95", len(pairs), role_compare(pairs)))
    return rows


def roles_section(result):
    parts = result.get("parts") or {}
    engine = (parts.get("roles") or {}).get("data") or {}
    capture = ((parts.get("capture") or {}).get("data") or {}).get("roles") or {}
    lines = ["## Thread priorities vs MMCSS", ""]
    rows = []
    engine_rows = role_engine_rows(engine.get("runs") or [])
    capture_rows = role_capture_rows(capture)
    if capture and not capture.get("mmcss_joined"):
        lines.append("The capture test could not join MMCSS, so its rows are left out.")
        capture_rows = []
    for title, group in (("New engine on the fake source", engine_rows),
                         ("Real desktop capture thread", capture_rows)):
        if not group:
            lines.extend(["%s: no results." % title, ""])
            continue
        rows.extend(group)
        lines.extend(["%s (ms, median of interleaved rounds; lower is better):" % title, "",
                      "| CPU | Test | Metric | Priorities | MMCSS | Delta | MMCSS lower in | Verdict |",
                      "|---|---|---|---:|---:|---:|---:|---|"])
        for load, scenario, label, _, count, (priority, mmcss, delta, better, verdict) in group:
            lines.append("| %s | %s | %s | %.2f | %.2f | %+.2f | %d/%d | %s |" % (
                load, scenario, label, priority, mmcss, delta, better, count, verdict))
        lines.append("")
    better = [r for r in rows if r[3] and r[0] == "loaded" and r[5][4] == "MMCSS better"]
    worse = [r for r in rows if r[3] and r[5][4] == "MMCSS worse"]
    if not engine_rows or not capture_rows:
        choice, reason = "Undecided", "one of the two tests has no results"
    elif better and not worse:
        choice, reason = "Use MMCSS", "%d deciding rows are better with a busy CPU and none is worse" % len(better)
    elif better:
        choice, reason = "Mixed", "%d deciding rows are better and %d are worse" % (len(better), len(worse))
    else:
        choice, reason = "Keep thread priorities", "no deciding row is better with a busy CPU (%d worse)" % len(worse)
    lines.append("**Thread role recommendation: %s** (%s)" % (choice, reason))
    lines.append("- Rule: capture to send, encode p95 and capture p95 decide. A row is clear when the median "
                 "difference is over 5% and 0.2 ms and the same side wins 80% of the rounds. Not measured: "
                 "other programs' network speed, which Windows may limit while a program uses MMCSS.")
    lines.append("")
    return lines, {"recommendation": choice, "reason": reason}


def collect_capture_samples(capture_data, scenarios=None):
    """Returns variant -> scenario -> list of samples and pass summaries."""
    out = {}
    if not capture_data or not capture_data.get("scenarios"):
        return out
    for scenario, variants in capture_data["scenarios"].items():
        if scenarios is not None and scenario not in scenarios:
            continue
        for variant, passes in (variants or {}).items():
            entry = out.setdefault(variant, {}).setdefault(scenario, {"samples": [], "passes": []})
            for p in passes or []:
                entry["passes"].append(p)
                samples = ((p.get("capture_ms") or {}).get("samples") or [])
                if samples:
                    entry["samples"].extend(float(x) for x in samples)
    return out


def capture_section(result):
    part = (result.get("parts") or {}).get("capture") or {}
    data = part.get("data") or {}
    lines = ["## Capture variants on the real GPU", ""]
    if not data or not data.get("scenarios"):
        lines.append("Capture benchmark did not run: %s" % (part.get("error") or (data.get("error") if isinstance(data, dict) else "") or "no data"))
        rec = {"recommendation": "Unavailable", "reason": "capture data missing"}
        lines.append("")
        lines.append("**Capture variant recommendation: Unavailable**")
        lines.append("- Rule: compare moving-scenario capture samples with a bootstrap 95% CI; "
                     "when data is missing no variant can be chosen and the default stale-gpu stays.")
        lines.append("")
        return lines, rec
    variants = ["stale-gpu", "stale-cpu", "full-gpu", "full-cpu"]
    lines.append("Default on a hardware adapter: stale-gpu. Capture time is the composer work after a frame is "
                 "acquired (p50/p95 ms); CPU is the capture thread per frame. Cursor move uses a synthetic cursor "
                 "in the capture composer; the real pointer is never moved.")
    lines.append("")
    lines.append("| Scenario | Variant | Frames | Capture p50/p95 ms | Acquire/timeout p50 ms | Thread CPU ms/frame | Process CPU ms/s | Timeouts | Present to acquire p50/p95 ms | Present interval p50/p95 ms | Missed presents |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    agg = collect_capture_samples(data, scenarios=["small", "full", "cursor"])
    all_variant_samples = {}
    for scenario in ("static", "small", "full", "cursor"):
        for variant in variants:
            passes = ((data.get("scenarios") or {}).get(scenario) or {}).get(variant) or []
            if not passes:
                continue
            samples = []
            frames = 0
            cpu_frame = []
            cpu_sec = []
            acquire = []
            timeouts = 0
            for p in passes:
                if not isinstance(p, dict):
                    continue
                samples.extend(float(x) for x in ((p.get("capture_ms") or {}).get("samples") or []))
                frames += int(p.get("frames") or 0)
                timeouts += int(p.get("timeouts") or 0)
                acq50 = (p.get("acquire_ms") or {}).get("p50")
                if acq50 is None:
                    acq50 = (p.get("timeout_ms") or {}).get("p50")
                if acq50 is not None:
                    acquire.append(float(acq50))
                if p.get("frames"):
                    cpu_frame.append(float(p.get("thread_cpu_ms_per_frame") or 0.0))
                cpu_sec.append(float(p.get("thread_cpu_ms_per_second") or 0.0))
            median = statistics.median(samples) if samples else None
            p95 = pct(samples, 0.95) if samples else None
            presents = []
            for key in ("present_delay_ms", "present_interval_ms"):
                for stat in ("p50", "p95"):
                    values = [float(p[key][stat]) for p in passes
                              if isinstance(p, dict) and (p.get(key) or {}).get("n")]
                    presents.append(fmt(statistics.median(values) if values else None, 2))
            missed = sum(int(p.get("missed_presents") or 0) for p in passes if isinstance(p, dict))
            lines.append("| %s | %s | %d | %s / %s | %s | %s | %s | %d | %s / %s | %s / %s | %d |" % (
                scenario, variant, frames, fmt(median, 3), fmt(p95, 3),
                fmt(statistics.median(acquire) if acquire else None, 2),
                fmt(statistics.median(cpu_frame) if cpu_frame else None, 4),
                fmt(statistics.median(cpu_sec) if cpu_sec else None, 3), timeouts,
                presents[0], presents[1], presents[2], presents[3], missed))
            if scenario in ("small", "full", "cursor") and samples:
                all_variant_samples.setdefault(variant, []).extend(samples)
    lines.append("")
    if data.get("warning"):
        lines.append("Warning: %s" % data.get("warning"))
    # recommendation rule
    default_variant = "stale-gpu"
    available = {k: v for k, v in all_variant_samples.items() if v}
    if len(available) < 2 or default_variant not in available:
        rec = {"recommendation": "Noise too high", "keep": default_variant,
               "reason": "not enough capture samples to compare variants"}
    else:
        medians = {k: statistics.median(v) for k, v in available.items()}
        best = min(medians, key=medians.get)
        default_median = medians[default_variant]
        floor = max(0.01, 0.02 * abs(default_median))
        if best == default_variant:
            rec = {"recommendation": "Keep default stale-gpu", "keep": default_variant,
                   "reason": "stale-gpu has the lowest median capture time (%.3f ms)." % default_median}
        else:
            ci_low, ci_high = bootstrap_diff_ci(available[best], available[default_variant])
            delta = medians[best] - default_median
            if ci_high is not None and ci_high < -floor:
                rec = {"recommendation": "Use %s" % best, "keep": best,
                       "reason": "%s is %.3f ms faster than stale-gpu (95%% CI %.3f..%.3f ms, floor %.3f ms)." % (
                           best, -delta, ci_low, ci_high, floor)}
            elif ci_low is not None and ci_low > floor:
                rec = {"recommendation": "Keep default stale-gpu", "keep": default_variant,
                       "reason": "stale-gpu is faster than %s (95%% CI %.3f..%.3f ms)." % (best, ci_low, ci_high)}
            else:
                rec = {"recommendation": "Noise too high", "keep": default_variant,
                       "reason": "best (%s, %.3f ms) and default stale-gpu (%.3f ms) differ by %.3f ms; "
                                 "95%% CI of the median difference %.3f..%.3f ms does not clear the %.3f ms floor." % (
                                     best, medians[best], default_median, delta, ci_low, ci_high, floor)}
        rec["medians_ms"] = medians
    if data.get("hardware") is False:
        rec = dict(rec)
        rec["reason"] = "software renderer (WARP): the path was exercised, but the timings differ from a real GPU and cannot decide the hardware default. " + rec.get("reason", "")
        rec["recommendation"] = "Noise too high"
    lines.append("**Capture variant recommendation: %s**" % rec["recommendation"])
    lines.append("- Rule: compare all moving scenarios' capture samples with a bootstrap 95% CI of the median "
                 "difference against the current hardware default stale-gpu, with floor max(0.01 ms, 2% of default). "
                 "If the best variant is not clearly faster the answer is Noise too high and stale-gpu stays.")
    lines.append("- %s" % rec["reason"])
    lines.append("")
    return lines, rec


def regions_section(result):
    part = (result.get("parts") or {}).get("regions") or {}
    data = part.get("data") or {}
    lines = ["## Lossless regions on the GPU", ""]
    rec = {"recommendation": "Noise too high", "reason": "regions data missing"}
    if not data or data.get("ok") is False:
        lines.append("Regions benchmark did not run: %s" % (
            part.get("error") or (data.get("error") if isinstance(data, dict) else "")))
        lines.append("")
        lines.append("**Regions default recommendation: Unavailable (keep OFF)**")
        lines.append("- Rule: regions default is decided by the full-canvas GPU total against the old Rust path; "
                     "without measurements REGIONS_DEFAULT stays false.")
        lines.append("")
        return lines, rec
    ops = data.get("ops") or {}
    small = data.get("small") or {}
    full = data.get("full_canvas") or {}
    split = data.get("pack_split") or {}

    def summary(node, key=None):
        if key is not None:
            node = (node or {}).get(key) if isinstance(node, dict) else None
        return node if isinstance(node, dict) else {}

    def show(label, summary_dict):
        if summary_dict.get("p50") is not None:
            lines.append("| %s | %s | %s |" % (
                label, fmt(summary_dict.get("p50"), 3), fmt(summary_dict.get("p95"), 3)))

    lines.append("| Stage | p50 ms | p95 ms |")
    lines.append("|---|---:|---:|")
    show("diff compute (changed)", summary(ops.get("changed"), "ms"))
    show("diff + pack small", summary(small, "total_ms"))
    show("pack compute only (full canvas)", summary(split, "compute_ms"))
    show("pack copy-back overhead (full)", summary(split, "copyback_ms"))
    show("pack full canvas with copy-back", summary(split, "with_copy_ms"))
    show("diff + pack full canvas (full frame total)", summary(full, "total_ms"))
    show("commit full canvas", summary(ops.get("commit"), "ms"))
    show("copy detection shift", summary(ops.get("shift_mismatch"), "ms"))
    show("probe hashes (512 points)", summary(ops.get("probe_hashes"), "ms"))
    show("reference matches", summary(ops.get("reference_matches"), "ms"))
    show("apply copies (8 blocks)", summary(ops.get("apply_copies"), "ms"))
    lines.append("")
    runs = engine_runs((result.get("parts") or {}).get("engines") or {})
    old_runs = [r for r in runs if r.get("engine") == "old" and r.get("ok")]
    still_values = []
    encode_values = []
    for r in old_runs:
        perf = r.get("perf") or {}
        sr = perf.get("still.read")
        sp = perf.get("still.png")
        if isinstance(sr, dict) and isinstance(sp, dict):
            still_values.append(float(sr.get("p50", 0.0)) + float(sp.get("p50", 0.0)))
        se = perf.get("set.encode")
        if isinstance(se, dict):
            encode_values.append(float(se.get("p50", 0.0)))
    old_lossless = statistics.median(still_values) if still_values else None
    old_video = statistics.median(encode_values) if encode_values else None
    old_cap_still = []
    for r in old_runs:
        perf = r.get("perf") or {}
        entry = perf.get("cap.still")
        if isinstance(entry, dict):
            old_cap_still.append(float(entry.get("p50", 0.0)))
    old_cap = statistics.median(old_cap_still) if old_cap_still else None
    lines.append("Old Rust path baselines: lossless stills (still.read + still.png p50) = %s ms; "
                 "still capture (cap.still p50) = %s ms; video set.encode p50 = %s ms. "
                 "The old engine does not record a separate still PNG time on the fake source, so the rule "
                 "uses still.read+still.png when present and otherwise set.encode." % (
                     fmt(old_lossless, 3), fmt(old_cap, 3), fmt(old_video, 3)))
    full_summary = summary(full, "total_ms")
    full_samples = [float(x) for x in (full_summary.get("samples") or [])]
    full_p50 = full_summary.get("p50")
    if full_samples and old_lossless is not None:
        baseline = old_lossless
        baseline_label = "old Rust stills path"
        old_samples = still_values
    elif full_samples and old_video is not None:
        baseline = old_video
        baseline_label = "old Rust video encode path"
        old_samples = encode_values
    else:
        baseline = None
        baseline_label = "none"
        old_samples = []
    if baseline is None or not full_samples:
        rec = {"recommendation": "Noise too high", "keep_off": True,
               "reason": "missing regions full-frame samples or old Rust baseline"}
    else:
        ci_new_minus_old_low, ci_new_minus_old_high = bootstrap_diff_ci(full_samples, old_samples)
        floor = max(0.05, abs(baseline) * 0.03)
        if ci_new_minus_old_low is not None and ci_new_minus_old_high < -floor:
            rec = {"recommendation": "REGIONS_DEFAULT = true (recommended ON)", "keep_off": False,
                   "reason": "new full-frame total %.3f ms vs %s %.3f ms; 95%% CI of new-old %.3f..%.3f ms "
                             "(below -%.3f ms)." % (full_p50, baseline_label, baseline,
                                                    ci_new_minus_old_low, ci_new_minus_old_high, floor)}
        elif ci_new_minus_old_low is not None and ci_new_minus_old_low > floor:
            rec = {"recommendation": "REGIONS_DEFAULT = false (keep OFF)", "keep_off": True,
                   "reason": "new full-frame total %.3f ms is slower than %s %.3f ms; 95%% CI new-old %.3f..%.3f ms." % (
                       full_p50, baseline_label, baseline,
                       ci_new_minus_old_low, ci_new_minus_old_high)}
        else:
            rec = {"recommendation": "Noise too high (keep OFF for now)", "keep_off": True,
                   "reason": "new %.3f ms vs %s %.3f ms; 95%% CI of new-old %.3f..%.3f ms does not clear "
                             "the %.3f ms floor." % (full_p50, baseline_label, baseline,
                                                     ci_new_minus_old_low, ci_new_minus_old_high, floor)}
    if data.get("hardware") is False:
        rec = dict(rec)
        rec["recommendation"] = "Noise too high (software WARP; keep OFF)"
        rec["reason"] = "software renderer (WARP) only exercised the path; it cannot decide the real-GPU default. " + rec.get("reason", "")
    lines.append("")
    lines.append("**Regions default recommendation: %s**" % rec["recommendation"])
    lines.append("- Rule: regions are recommended ON only when the full-canvas GPU total (diff + pack + copy back) "
                 "is clearly below the old Rust path (still.read+still.png when recorded, otherwise old Rust "
                 "set.encode; bootstrap 95% CI of the median difference below -max(0.05 ms, 3%)); overlapping "
                 "intervals give Noise too high.")
    lines.append("- %s" % rec["reason"])
    lines.append("- Current setting in core/settings.blood is REGIONS_DEFAULT=false on Windows; record the result "
                 "before changing it.")
    lines.append("")
    return lines, rec


def encoders_section(result):
    part = (result.get("parts") or {}).get("encoders") or {}
    data = part.get("data") or {}
    lines = ["## Hardware encoders", ""]
    if not data or not data.get("backends"):
        lines.append("Encoder benchmark did not run: %s" % (part.get("error") or ""))
        lines.append("")
        return lines
    for backend in data.get("backends", []):
        lines.append("### %s" % backend.get("label", backend.get("key")))
        if backend.get("error"):
            lines.append("- Backend error: %s" % backend.get("error"))
        tests = backend.get("tests") or {}
        if not tests:
            lines.append("- No tests ran.")
            lines.append("")
            continue
        lines.append("| Test | OK | Create ms | Encode p50/p95 ms | Key ms | Avg bytes | Decode frames / luma MAE (64px) | Error |")
        lines.append("|---|---|---:|---:|---:|---:|---|---|")
        for name, t in tests.items():
            if not isinstance(t, dict):
                continue
            enc = t.get("encode_ms") or {}
            dec = t.get("decode") or {}
            err = t.get("error") or dec.get("error") or ""
            lines.append("| %s | %s | %s | %s / %s | %s | %s | %s / %s | %s |" % (
                name, "yes" if t.get("ok") and (not dec or dec.get("ok")) else "no",
                fmt(t.get("create_ms"), 2), fmt(enc.get("p50") if isinstance(enc, dict) else None, 2),
                fmt(enc.get("p95") if isinstance(enc, dict) else None, 2),
                fmt((t.get("keyframe_ms") or {}).get("p50") if isinstance(t.get("keyframe_ms"), dict) else None, 2),
                fmt(t.get("bytes_avg"), 0),
                fmt(dec.get("frames"), 0), fmt(dec.get("mae_box_luma", dec.get("mae_luma", dec.get("mae"))), 3),
                err.replace("|", "/")[:80]))
        lines.append("")
    return lines


def timers_section(result):
    part = (result.get("parts") or {}).get("timers") or {}
    data = part.get("data") or {}
    lines = ["## Timers and queue wake-ups", ""]
    if not data:
        lines.append("Timer benchmark did not run: %s" % (part.get("error") or ""))
        lines.append("")
        return lines
    if not data.get("ok", True):
        lines.append("Timer benchmark reported an error: %s" % data.get("error", ""))
    tr = data.get("timer_resolution") or {}
    lines.append("Timer resolution: min %s ms, max %s ms, current %s ms." % (
        fmt(tr.get("minimum_ms"), 3), fmt(tr.get("maximum_ms"), 3), fmt(tr.get("current_ms"), 3)))
    lines.append("st_now_us nonzero delta p50/p95: %s / %s us." % (
        fmt((data.get("now_us_deltas") or {}).get("p50"), 2),
        fmt((data.get("now_us_deltas") or {}).get("p95"), 2)))
    lines.append("")
    lines.append("| Timeout | Old default p50/p95 us | Old +1ms p50/p95 us | Queue default p50/p95 us | Queue +1ms p50/p95 us |")
    lines.append("|---|---:|---:|---:|---:|")
    for name, entry in (data.get("waits") or {}).items():
        def pp(key):
            v = (entry or {}).get(key) or {}
            return "%s / %s" % (fmt(v.get("p50"), 1), fmt(v.get("p95"), 1))
        lines.append("| %s | %s | %s | %s | %s |" % (
            name, pp("old_default"), pp("old_1ms"), pp("queue_default"), pp("queue_1ms")))
    lines.append("")
    wake = data.get("wake") or {}
    lines.append("Wake latency p50/p95/p99 (us): old condvar %s / %s / %s; queue post %s / %s / %s; listeners wake %s / %s / %s." % (
        fmt((wake.get("old_condvar") or {}).get("p50"), 1),
        fmt((wake.get("old_condvar") or {}).get("p95"), 1),
        fmt((wake.get("old_condvar") or {}).get("p99"), 1),
        fmt((wake.get("queue_post") or {}).get("p50"), 1),
        fmt((wake.get("queue_post") or {}).get("p95"), 1),
        fmt((wake.get("queue_post") or {}).get("p99"), 1),
        fmt((wake.get("listeners_wake") or {}).get("p50"), 1),
        fmt((wake.get("listeners_wake") or {}).get("p95"), 1),
        fmt((wake.get("listeners_wake") or {}).get("p99"), 1)))
    lines.append("")
    return lines


def machine_section(result):
    sys_part = (result.get("parts") or {}).get("system") or {}
    data = sys_part.get("data") or {}
    machine = data.get("machine") or {}
    lines = ["## Machine", ""]
    if not machine:
        lines.append("Machine info unavailable: %s" % (sys_part.get("error") or "missing"))
        lines.append("")
        return lines
    win = machine.get("windows") or {}
    cpu = machine.get("cpu") or {}
    power = machine.get("power") or {}
    lines.append("- OS: %s, %s" % (win.get("version"), win.get("architecture")))
    lines.append("- CPU: %s (%s cores / %s logical, %s MB RAM)" % (
        cpu.get("name"), cpu.get("physical_cores"), cpu.get("logical_cores"), cpu.get("total_memory_mb")))
    for gpu in machine.get("gpus") or []:
        lines.append("- GPU: %s, %s MB VRAM, driver %s, software=%s, outputs=%s" % (
            gpu.get("name"), gpu.get("dedicated_vram_mb"), gpu.get("driver_version") or "unknown",
            gpu.get("software"), gpu.get("outputs")))
    for disp in machine.get("displays") or []:
        lines.append("- Display %s%s: %sx%s px, %s Hz, scale %s" % (
            disp.get("device"), " primary" if disp.get("primary") else "",
            disp.get("pixel_width"), disp.get("pixel_height"), disp.get("refresh_hz"), disp.get("scale")))
    lines.append("- Power: AC=%s battery=%s scheme=%s" % (
        power.get("ac_online"), power.get("battery_percent"), power.get("scheme_name") or power.get("scheme_guid")))
    lines.append("- Python: %s; new engine sha256 %s; old engine sha256 %s" % (
        data.get("python_version"),
        ((data.get("package_engines") or {}).get("new") or {}).get("sha256"),
        ((data.get("package_engines") or {}).get("old") or {}).get("sha256")))
    engine_part = (result.get("parts") or {}).get("engines") or {}
    guard = (engine_part.get("data") or {}).get("nvapi_guard_observed")
    lines.append("- GPU profile guard: SIDETAB_NO_GPU_PROFILE=1, new engine skip log observed=%s; old engine NVAPI code present=%s." % (
        guard, "no" if guard is not None else "unknown"))
    lines.append("")
    return lines


def cleanliness_section(result):
    part = (result.get("parts") or {}).get("cleanliness") or {}
    data = part.get("data") or {}
    lines = ["## Before/after check", ""]
    if not data:
        lines.append("Cleanliness check did not run: %s" % (part.get("error") or "missing"))
        lines.append("")
        return lines
    guard = data.get("nvapi_guard") or {}
    lines.append("- Outside-folder changes: %s" % (", ".join(data.get("outside_differences") or []) or "none"))
    other_run = int(data.get("other_hkcu_run_changes") or 0)
    if other_run:
        lines.append("- HKCU Run values changed by another program during the run: %d (not Sidetab; values not stored)" % other_run)
    lines.append("- Leftover package processes: %s" % (
        ", ".join(p.get("name", "") for p in (data.get("leftover_processes") or [])) or "none"))
    lines.append("- Display modes unchanged: %s" % data.get("displays_unchanged"))
    lines.append("- NVIDIA DRS files unchanged: %s; new engine NVAPI skip observed: %s; old engine NVAPI code present: %s" % (
        guard.get("drs_files_unchanged"), guard.get("new_engine_skipped_log"),
        "yes" if guard.get("old_engine_has_nvapi") else "no"))
    lines.append("")
    return lines


def render_report(result):
    lines = []
    status = result.get("status", "running")
    lines.append("Sidetab PC benchmark summary (%s, %.0fs)" % (
        status, float(result.get("elapsed_seconds") or 0.0)))
    lines.append("")
    lines.extend(machine_section(result))
    lines.extend(engine_table(result))
    role_lines, _ = roles_section(result)
    lines.extend(role_lines)
    cap_lines, _ = capture_section(result)
    lines.extend(cap_lines)
    reg_lines, _ = regions_section(result)
    lines.extend(reg_lines)
    lines.extend(encoders_section(result))
    lines.extend(timers_section(result))
    lines.extend(cleanliness_section(result))
    errors = []
    for name, part in (result.get("parts") or {}).items():
        if part.get("error"):
            errors.append("%s: %s" % (name, part.get("error")))
    if errors:
        lines.append("## Part errors")
        for err in errors:
            lines.append("- %s" % err)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read a Sidetab PC benchmark result file or zip.")
    parser.add_argument("result", help="path to sidetab-benchmark-result.zip or result.json")
    parser.add_argument("--json", action="store_true", help="print JSON summary instead of text")
    args = parser.parse_args(argv)
    result = load_result(args.result)
    if args.json:
        _, capture_rec = capture_section(result)
        _, regions_rec = regions_section(result)
        _, roles_rec = roles_section(result)
        print(json.dumps({"capture": capture_rec, "regions": regions_rec, "thread_role": roles_rec}, indent=2))
    else:
        sys.stdout.write(render_report(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
