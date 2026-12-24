#!/usr/bin/env python3
"""Every tablet check for front present in one run: switching, touch, then front against queue.

    .venv/bin/python tools/front_tablet.py --serial SERIAL [--out DIR] [--only checks|compare]
    .venv/bin/python tools/front_tablet.py --list

Build first: ./dev check, then in android/: ./gradlew assembleDebug assembleBench assembleRelease.
The script takes the tablet and quiet locks itself, once per run, so do not wrap it in lockf.
It stops when the tablet is locked, puts the settings back and leaves the release app installed.
Front against queue reports when the tablet says a picture was done, not when the glass lit.
"""
import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(REPO, "tools")
PYTHON = os.path.join(REPO, ".venv", "bin", "python")
ENGINE = os.path.join(REPO, "build", "sidetab-engine")
APKS = {name: os.path.join(REPO, "android/app/build/outputs/apk", name, "app-%s.apk" % name)
        for name in ("debug", "bench", "release")}
LOCKS = os.path.join(os.environ.get("TMPDIR", "/tmp"), "opencode")
# One adb binary for every tool: a second version restarts the server and drops the port forward.
ADB = "/opt/homebrew/bin/adb"
if not os.path.exists(ADB):
    ADB = shutil.which("adb") or "adb"
PACKAGE = "com.andresmarpz.sidetab"
WORKLOADS = ("typing", "mix", "pointer")
ROUNDS = 3
LOCKED = 3


def adb(*args):
    return subprocess.run([ADB, *args], capture_output=True, text=True, errors="replace").stdout


def check_jobs(out):
    """(name, apk, command) for the switching tests and the touch test."""
    jobs = []
    for mode in ("auto", "switch", "flip", "lifecycle", "rotation"):
        for run in (1, 2):
            name = "%s-%d" % (mode, run)
            command = [PYTHON, os.path.join(TOOLS, "present_switch_test.py"), "--mode", mode,
                       "--out", os.path.join(out, name)]
            if mode == "flip":
                command += ["--idle-ms", "1500"]
            jobs.append((name, "debug", command))
    jobs.append(("touch", "bench", [
        PYTHON, os.path.join(TOOLS, "device_touch_test.py"), "--engine", ENGINE,
        "--apk", APKS["bench"], "--release-apk", APKS["release"], "--rounds", "3"]))
    return jobs


def compare_jobs(out):
    """Queue and front on the bench build, the order swapped every other round."""
    jobs = []
    for run in range(1, ROUNDS + 1):
        modes = ("queue", "front") if run % 2 else ("front", "queue")
        for workload in WORKLOADS:
            for mode in modes:
                jobs.append(("%s-%s-%d" % (workload, mode, run), "bench", [
                    PYTHON, os.path.abspath(__file__), "--sample", workload, mode, str(run),
                    "--out", out]))
    return jobs


def inside(apk, command):
    """Runs with both locks held: installs [apk], runs at 120 Hz and restores the refresh rate."""
    if "deviceLocked=1" in adb("shell", "dumpsys", "trust"):
        print("TABLET LOCKED")
        return LOCKED
    saved = {key: adb("shell", "settings", "get", "system", key).strip()
             for key in ("peak_refresh_rate", "min_refresh_rate")}
    installed = adb("install", "-r", APKS[apk])
    if "Success" not in installed:
        print("install failed: %s" % installed.strip())
        return 1
    try:
        for key in saved:
            adb("shell", "settings", "put", "system", key, "120.0")
        adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        return subprocess.run(command, cwd=REPO).returncode
    finally:
        adb("shell", "am", "force-stop", PACKAGE)
        for key, value in saved.items():
            if value and value != "null":
                adb("shell", "settings", "put", "system", key, value)


def locked_run(apk, command, log):
    # The latency-lab worker has priority on the tablet.
    while any(line.startswith("lockf ") and "latency-lab" in line for line in
              subprocess.run(["ps", "-eo", "command"], capture_output=True, text=True).stdout.splitlines()):
        time.sleep(20)
    full = ["lockf", "-k", os.path.join(LOCKS, "tablet.lock"),
            "lockf", "-k", os.path.join(LOCKS, "quiet.lock"),
            PYTHON, os.path.abspath(__file__), "--inside", apk, "--", *command]
    with open(log, "w") as handle:
        code = subprocess.run(full, cwd=REPO, stdout=handle, stderr=subprocess.STDOUT).returncode
    if code == LOCKED:
        raise SystemExit("TABLET LOCKED: stopped, results after this point do not exist")
    return code


def percentile(values, q):
    values = sorted(values)
    return values[int(round((len(values) - 1) * q))] if values else None


def switch_counts():
    log = adb("logcat", "-d", "-s", "Sidetab:I", "Sidetab:W")
    return {"to_front": log.count("front switch done on=true"),
            "to_queue": log.count("front switch done on=false")}


def sample(workload, mode, run, out):
    """One workload in one present mode. Writes WORKLOAD-MODE-RUN.result into [out]."""
    sys.path.insert(0, TOOLS)
    extra = ["--front-buffer"] if mode == "front" else []
    adb("logcat", "-G", "8M")
    adb("logcat", "-c")
    if workload == "pointer":
        result = sample_pointer(mode, run, extra, out)
    else:
        result = sample_content(workload, mode, run, extra, out)
    result.update(switch_counts(), workload=workload, mode=mode, round=run)
    with open(os.path.join(out, "%s-%s-%d.result" % (workload, mode, run)), "w") as handle:
        json.dump(result, handle)
    print(json.dumps({k: v for k, v in result.items() if k not in ("present", "ack", "apply")}))


def sample_content(workload, mode, run, extra, out):
    import latency_lab

    keep = tempfile.mkdtemp(prefix="%s-%s-%d-" % (workload, mode, run), dir=out)
    latency_lab.device_run(ENGINE, workload, 1, 3.4, 60, extra, out_root=keep, adb_path=ADB)
    with open(glob.glob(os.path.join(keep, "*", "telemetry.jsonl"))[0]) as handle:
        records = [json.loads(line) for line in handle]
    return content_times(records)


def content_times(records):
    """Content to tablet-done and to host-ack, in ms, for every content picture but the first."""
    syncs = [r for r in records if r.get("t") == "sync"]
    cut = sorted(r["rttUs"] for r in syncs)[len(syncs) // 4]
    offsets = sorted(r["tabletUs"] - (r["hostSendUs"] + r["hostRecvUs"]) / 2.0
                     for r in syncs if r["rttUs"] <= cut)
    offset = offsets[len(offsets) // 2]
    why = {r["pts"]: r.get("why") for r in records if r.get("t") == "region"}
    pres = {}
    for r in records:
        if r.get("t") == "pres" and not int(r.get("flags", 0)) & 4:
            pres.setdefault(r["pts"], r)
    content = sorted({r["pts"] for r in records
                      if r.get("t") == "sent" and r.get("pts") in pres
                      and not (r.get("rep") == "r" and why.get(r["pts"]) == "settle")})[1:]
    return {
        "n": len(content),
        "shown_front": sum(1 for p in content if int(pres[p].get("flags", 0)) & 0x80),
        "present": [(pres[p]["tabPresentUs"] - offset - p) / 1000.0 for p in content],
        "ack": [(pres[p]["ackRecvUs"] - p) / 1000.0 for p in content],
    }


def sample_pointer(mode, run, extra, out):
    """120 Hz pointer moves while typing puts the tablet in front and then the screen stays still."""
    import device_control_bench as bench

    class TypingEngine(bench.EngineProc):
        def __init__(self, engine, label, env_extra, args, **kwargs):
            super().__init__(engine, label, dict(env_extra, SIDETAB_FAKE_SCENARIO="typing"), args, **kwargs)

    bench.EngineProc = TypingEngine
    traces = os.path.join(out, "pointer")
    os.makedirs(traces, exist_ok=True)
    args = argparse.Namespace(engine=ENGINE, engine_arg=extra, seconds=8.0, diag=None, perfetto=traces,
                              pacing_only=True, verbose=False, records=[])
    try:
        bench.pointer_run(args, 120, "video", "%s-r%d" % (mode, run), force_kind="layer")
    finally:
        adb("reverse", "--remove", "tcp:7878")
    with open(os.path.join(traces, "%s-%d.json" % (mode, run)), "w") as handle:
        json.dump(args.records, handle)
    apply_ms = args.records[0]["apply_ms"]
    return {"n": len(apply_ms), "apply": apply_ms}


def compare_table(out):
    results = []
    for path in glob.glob(os.path.join(out, "*.result")):
        with open(path) as handle:
            results.append(json.load(handle))
    lines = ["front against queue, ms p50/p95 pooled over rounds (switches to front/to queue per round)"]
    for workload in WORKLOADS:
        for mode in ("queue", "front"):
            runs = sorted((r for r in results if r["workload"] == workload and r["mode"] == mode),
                          key=lambda r: r["round"])
            if not runs:
                continue
            columns = ["apply"] if workload == "pointer" else ["present", "ack"]
            text = []
            for column in columns:
                pooled = [v for r in runs for v in r[column]]
                if pooled:
                    per_round = "/".join("%.1f" % percentile(r[column], 0.5) for r in runs if r[column])
                    text.append("%s %.1f/%.1f (p50 by round %s)" % (
                        column, percentile(pooled, 0.5), percentile(pooled, 0.95), per_round))
            if workload != "pointer":
                text.append("pictures shown in front %d" % sum(r["shown_front"] for r in runs))
            switches = " ".join("%d/%d" % (r["to_front"], r["to_queue"]) for r in runs)
            lines.append("  %-8s %-5s rounds=%d n=%d %s switches %s" % (
                workload, mode, len(runs), sum(r["n"] for r in runs), "  ".join(text), switches))
    return "\n".join(lines)


def run_all(args):
    out = args.out or tempfile.mkdtemp(prefix="sidetab-front-")
    os.makedirs(out, exist_ok=True)
    missing = [p for p in [PYTHON, ENGINE, *APKS.values()] if not os.path.exists(p)]
    if missing:
        raise SystemExit("build first, missing: %s" % ", ".join(missing))
    summary = []

    def note(text):
        print(text, flush=True)
        summary.append(text)
        with open(os.path.join(out, "summary.txt"), "w") as handle:
            handle.write("\n".join(summary) + "\n")

    stay_on = os.path.join(out, "stay-on.log")
    if locked_run("release", [ADB, "shell", "settings", "get", "global", "stay_on_while_plugged_in"], stay_on):
        raise SystemExit("cannot start, see %s" % stay_on)
    with open(stay_on) as handle:
        before = handle.read().strip()
    try:
        locked_run("release", [ADB, "shell", "settings", "put", "global", "stay_on_while_plugged_in", "15"],
                   stay_on)
        jobs = []
        if args.only != "compare":
            jobs += check_jobs(out)
        if args.only != "checks":
            jobs += compare_jobs(out)
        for name, apk, command in jobs:
            log = os.path.join(out, name + ".log")
            code = locked_run(apk, command, log)
            note("%s %s (%s)" % ("ok  " if code == 0 else "FAIL", name, log))
        if args.only != "checks":
            note(compare_table(out))
            trace = subprocess.run([PYTHON, os.path.join(TOOLS, "pointer_trace.py"),
                                    os.path.join(out, "pointer")], capture_output=True, text=True)
            note((trace.stdout or trace.stderr).strip())
    finally:
        value = before if before.isdigit() else "0"
        locked_run("release", [ADB, "shell", "settings", "put", "global", "stay_on_while_plugged_in", value],
                   stay_on)
    print("out:", out)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL"))
    parser.add_argument("--out")
    parser.add_argument("--only", choices=["checks", "compare"])
    parser.add_argument("--list", action="store_true", help="print the runs without touching the tablet")
    parser.add_argument("--inside", help=argparse.SUPPRESS)
    parser.add_argument("--sample", nargs=3, help=argparse.SUPPRESS)
    parser.add_argument("command", nargs="*", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.list:
        out = args.out or "OUT"
        for name, apk, command in check_jobs(out) + compare_jobs(out):
            print(name, apk, " ".join(os.path.relpath(c, REPO) if c.startswith(REPO) else c for c in command))
        return 0
    if args.serial:
        os.environ["ANDROID_SERIAL"] = args.serial
    os.environ["PATH"] = os.path.dirname(ADB) + os.pathsep + os.environ["PATH"]
    if args.inside:
        return inside(args.inside, args.command)
    if args.sample:
        workload, mode, run = args.sample
        sample(workload, mode, int(run), args.out)
        return 0
    if not args.serial:
        parser.error("give --serial or set ANDROID_SERIAL")
    run_all(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
