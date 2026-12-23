#!/usr/bin/env python3
"""Summarize pointer pacing runs of tools/device_control_bench.py --perfetto --raw.

    .venv/bin/python tools/pointer_trace.py DIR

DIR holds CONDITION-ROUND.json raw files and the Perfetto trace of each run. Rounds of one
condition are pooled. Needs Perfetto's trace_processor_shell (TRACE_PROCESSOR, or the copy that
https://get.perfetto.dev/trace_processor downloads).

late      video frames more than 25 ms after the previous one (SurfaceFlinger present times)
deferred  refreshes in which SurfaceFlinger left an unfinished video buffer for the next one
apply     pointer sample on the host -> transaction applied on the tablet
age       at each SurfaceFlinger commit, how old the host sample of the newest applied pointer
          position is: what the screen is about to show, counting positions that never made it
"""
import bisect
import glob
import json
import os
import subprocess
import sys
import tempfile

SQL = """
select 'deferred', 0, count(*) from slice where name = 'fence unsignaled';
select 'gpu_ms', 0, avg(s.dur) / 1e6 from slice s join thread_track tt on s.track_id = tt.id
  join thread t using(utid) join process p using(upid)
  where p.name like '%sidetab%' and s.name like 'waiting for GPU completion%';
select 'commit', ts, 0 from slice where name like 'commit %';
select 'pointer', ts, cast(substr(name, 9) as int) from slice where name like 'pointer %'
  and name != 'pointer-held';
"""


def trace_processor():
    path = os.environ.get("TRACE_PROCESSOR")
    if path:
        return path
    found = sorted(glob.glob(os.path.expanduser("~/.local/share/perfetto/prebuilts/trace_processor_shell*")))
    if not found:
        sys.exit("trace_processor_shell not found; set TRACE_PROCESSOR")
    return found[-1]


def query(trace):
    with tempfile.NamedTemporaryFile("w", suffix=".sql") as f:
        f.write(SQL)
        f.flush()
        out = subprocess.run([trace_processor(), "-q", f.name, trace],
                             capture_output=True, text=True, check=True).stdout
    values, commits, pointers = {}, [], []
    for line in out.splitlines():
        parts = line.split(",")
        if len(parts) != 3 or not parts[0].startswith('"'):
            continue
        kind = parts[0].strip('"')
        try:
            ts, value = float(parts[1]), float(parts[2])
        except ValueError:
            continue
        if kind == "commit":
            commits.append(ts)
        elif kind == "pointer":
            pointers.append((ts, int(value)))
        else:
            values[kind] = value
    commits.sort()
    return values, commits, pointers


def pct(values, p):
    ordered = sorted(values)
    pos = (len(ordered) - 1) * p
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def both(values):
    return "%.1f/%.1f" % (pct(values, 0.5), pct(values, 0.95)) if values else "-"


def main():
    directory = sys.argv[1]
    rows = {}
    for raw in sorted(glob.glob(os.path.join(directory, "*.json"))):
        condition = os.path.basename(raw)[:-5].rsplit("-", 1)[0]
        with open(raw, encoding="utf-8") as f:
            records = json.load(f)
        for record in records:
            row = {"frames": record["frame_ms"], "apply": record["apply_ms"], "age": [],
                   "cpu": record["app_cpu"], "values": {}, "applies": 0}
            trace = os.path.join(directory, record["label"] + ".pftrace")
            if os.path.exists(trace):
                values, commits, pointers = query(trace)
                row["values"] = values
                row["applies"] = len(pointers)
                applied = dict(zip(record.get("sample_us", []), record["apply_ms"]))
                moves = sorted((ts, applied[sample]) for ts, sample in pointers if sample in applied)
                times = [ts for ts, _ in moves]
                for commit in commits:
                    # A transaction needs about 0.1 ms to reach SurfaceFlinger.
                    index = bisect.bisect_right(times, commit - 100_000) - 1
                    if index >= 0 and commit <= times[-1]:
                        ts, apply_ms = moves[index]
                        row["age"].append(apply_ms + (commit - ts) / 1e6)
            rows.setdefault(condition, []).append(row)
    for condition, runs in rows.items():
        late = [sum(v > 25 for v in r["frames"]) for r in runs]
        frames = sum(len(r["frames"]) for r in runs)
        apply_ms = [v for r in runs for v in r["apply"]]
        age_ms = [v for r in runs for v in r["age"]]
        print("%-12s rounds=%d late=%d/%d (%.2f%%) per-round=%s deferred=%s gpu_ms=%s app_cpu=%.0f%% "
              "applies=%d apply p50/p95=%s age p50/p95=%s" % (
                  condition, len(runs), sum(late), frames, 100.0 * sum(late) / max(1, frames),
                  "/".join(str(v) for v in late),
                  "/".join("%d" % r["values"].get("deferred", -1) for r in runs),
                  "/".join("%.1f" % r["values"].get("gpu_ms", 0) for r in runs),
                  sum(r["cpu"] for r in runs) / len(runs), sum(r["applies"] for r in runs),
                  both(apply_ms), both(age_ms)))


if __name__ == "__main__":
    main()
