"""The feedback loop: `./dev check` tests the engine, `./dev bench` compares it with a baseline."""
import argparse
import concurrent.futures as futures
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(REPO, "build")
BASELINE_FILE = os.path.join(REPO, "tools", "baseline.txt")
ENGINE = os.path.join(BUILD, "sidetab-engine")

MODE_2400 = '[{"widthPx":2400,"heightPx":1600,"maxFps":60}]'
MODE_1920 = '[{"widthPx":1920,"heightPx":1280,"maxFps":60}]'
TILES_2400 = '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]'
TILES_1920 = '[{"widthPx":1920,"heightPx":1280,"maxFps":60,"tilesX":2,"tilesY":2}]'


def fake(size, then=None):
    env = {"SIDETAB_FAKE_FRAME_SIZE": size}
    if then:
        env.update(SIDETAB_FAKE_CHANGE_AFTER_MS="1200", SIDETAB_FAKE_CHANGE_SIZE=then)
    return env


STREAMS = [
    ("classic", {}, []),
    ("classic-diff", {}, ["--size", "1920x1200", "--modes", MODE_2400]),
    ("hybrid", {}, ["--hybrid"]),
    ("hybrid-diff", {}, ["--hybrid", "--size", "1920x1280"]),
    ("hybrid-other", fake("1920x1280"), ["--hybrid"]),
    ("hybrid-resize", fake("1920x1280", "1600x1000"), ["--hybrid"]),
    ("stills", {}, ["--stills"]),
    ("stills-diff", {}, ["--stills", "--size", "2400x1600", "--modes", MODE_1920]),
    ("stills-other", fake("2400x1600"), ["--stills"]),
    ("stills-resize", fake("2400x1600", "1600x1000"), ["--stills"]),
    ("tiled", {}, ["--modes", TILES_2400, "--size", "1920x1200"]),
    ("tiled-match", {}, ["--modes", TILES_2400, "--size", "2400x1600"]),
    ("tiled-large", {}, ["--modes", TILES_1920, "--size", "2400x1600"]),
    ("tiles-other", fake("1600x1000"), ["--size", "1920x1200", "--modes", TILES_2400]),
    ("tiles-resize", fake("1600x1000", "2000x1400"), ["--size", "1920x1200", "--modes", TILES_2400]),
    ("keyframe", {}, ["--keyframe-request-at", "2"]),
    ("regions", {}, ["--hybrid", "--regions"]),
    ("regions-diff", {}, ["--hybrid", "--regions", "--size", "1920x1280", "--modes", MODE_2400]),
    ("regions-copy", {"SIDETAB_REGION_COPY": "1"}, ["--regions", "--copy"]),
    ("regions-other", fake("1920x1280"), ["--hybrid", "--regions"]),
    ("regions-resize", fake("1920x1280", "1600x1000"), ["--hybrid", "--regions"]),
]


def shell(command, source=REPO, folder=""):
    """Runs in `source` with the Blood version that source asks for."""
    version = open(os.path.join(source, "core", ".blood-version")).read().strip()
    blood = os.path.expanduser("~/.blood/toolchains/v" + version)
    result = subprocess.run(["bash", "-c", command], cwd=os.path.join(source, folder),
                            env={**os.environ, "PATH": blood + os.pathsep + os.environ["PATH"]},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return result.returncode, result.stdout


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def build_engine(source, out):
    os.makedirs(os.path.dirname(out), exist_ok=True)
    code, text = shell("blood build engine.main --release --opt s --lto full -o '%s'" % out,
                       source, "engine")
    if code:
        sys.exit("engine build failed:\n" + text[-3000:])


def report(name, started, code, text):
    print("%-4s %-16s %5.1fs" % ("ok" if code == 0 else "FAIL", name, time.time() - started), flush=True)
    if code:
        lines = text.splitlines()
        print("\n".join([l for l in lines if "FAIL" in l or "rror" in l or "trap" in l][:12] or lines[-20:]))
    return code == 0


def step(name, command):
    started = time.time()
    return report(name, started, *shell(command))


def stream(name, env, args, engine, pictures):
    started = time.time()
    command = [sys.executable, os.path.join(REPO, "tools", "stream_check.py"), "--engine", engine,
               "--port", str(free_port()), "--label", name]
    if os.name == "nt" and "--regions" in args:
        command.append("--enable-regions")
    command += ["--", "--seconds", "3", "--out", os.path.join(pictures, name + ".h264")] + args
    result = subprocess.run(command, env={**os.environ, **env}, text=True, errors="replace",
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return report(name, started, result.returncode, result.stdout)


def streams(engine, parallel):
    with tempfile.TemporaryDirectory(prefix="sidetab-check-") as pictures, \
            futures.ThreadPoolExecutor(parallel) as pool:
        return all(list(pool.map(lambda s: stream(*s, engine, pictures), STREAMS)))


def check(everything):
    started = time.time()
    packages = "" if everything else "core engine"
    build_engine(REPO, ENGINE)  # first and alone: Blood refuses two builds of one program at a time
    with futures.ThreadPoolExecutor(2) as pool:
        # A cross build, because `blood check` does not read the Windows C++.
        windows = pool.submit(step, "windows build",
                              "source scripts/windows-sdk.sh && mkdir -p build && cd engine && blood build engine.main"
                              " --release --target x86_64-pc-windows-msvc -o ../build/sidetab-engine.exe")
        tests = pool.submit(step, "tests", "blood check && blood test %s --release" % packages)
        good = streams(ENGINE, 4)
        good &= windows.result() & tests.result()
    print("\n%s in %.0f s" % ("all good" if good else "FAILED", time.time() - started))
    return not good


def baseline_engine():
    commit = open(BASELINE_FILE).read().split()[0]
    engine = os.path.join(BUILD, "baseline", commit, "sidetab-engine")
    if not os.path.exists(engine):
        print("building baseline %s ..." % commit, flush=True)
        source = tempfile.mkdtemp(prefix="sidetab-baseline-")
        subprocess.run("git archive %s | tar -x -C '%s'" % (commit, source), shell=True, cwd=REPO, check=True)
        code, text = shell("scripts/install-blood.sh && blood pkg fetch", source)
        if code:
            sys.exit(text)
        build_engine(source, engine)
        shutil.rmtree(source)
    return commit, engine


def simulate(job):
    import latency_lab
    engine, scenario, link, seed = job
    run = latency_lab.SimTablet(engine, scenario, link, seed).run()
    shutil.rmtree(run["out_dir"], ignore_errors=True)
    return run


def score(run):
    import latency_lab
    result = latency_lab.score_run(run)
    latency = result["latency_ms"] or {}
    return {"p50": latency.get("p50"), "p95": latency.get("p95"), "fps": result["fps"],
            "cpu": result["engine_cpu_ms_per_frame"], "errors": result["errors"]["pixel_mismatch"]}


# A difference counts when it is above this floor (absolute and relative) and most runs agree on it.
FLOORS = {"p50": (1.0, 0.03), "p95": (3.0, 0.08), "fps": (1.0, 0.03), "cpu": (0.2, 0.10)}
WIFI_TAIL = (15.0, 0.25)


def verdict(metric, link, old, new):
    pairs = [(a, b) for a, b in zip(old, new) if a is not None and b is not None]
    if not pairs:
        return None, None, 0
    before = statistics.median(a for a, _ in pairs)
    after = statistics.median(b for _, b in pairs)
    change = statistics.median(b - a for a, b in pairs)
    absolute, relative = WIFI_TAIL if metric == "p95" and link != "usb" else FLOORS[metric]
    agree = sum((b - a) * change > 0 for a, b in pairs)
    if abs(change) < max(absolute, relative * before) or agree * 4 < len(pairs) * 3:
        return before, after, 0
    return before, after, 1 if (change < 0) != (metric == "fps") else -1


def bench(args):
    commit, old = baseline_engine()
    new = args.engine or ENGINE
    if not args.engine:
        build_engine(REPO, new)
    started = time.time()
    rows = [tuple(row.split(":")) for row in args.rows.split(",")]
    jobs = []
    for seed in range(1, args.runs + 1):
        for scenario, link in rows:
            pair = [(old, scenario, link, seed), (new, scenario, link, seed)]
            jobs += pair if seed % 2 else pair[::-1]
    # Old and new run side by side, so both see the same machine. More at once blurs the result.
    with futures.ProcessPoolExecutor(2) as pool:
        runs = list(pool.map(simulate, jobs))
    with futures.ProcessPoolExecutor() as pool:
        scores = dict(zip(jobs, pool.map(score, runs)))

    marks = {1: " better", -1: " WORSE", 0: ""}
    total = {1: 0, -1: 0, 0: 0}
    report = []
    print("baseline %s -> now, median of %d runs; ms from content change to light, simulated tablet\n"
          % (commit, args.runs))
    print("%-22s" % "" + "".join("%-26s" % h for h in ("typical", "slowest 5%", "frames per second", "cpu ms per frame")))
    for scenario, link in rows:
        side = [[scores[(e, scenario, link, s)] for s in range(1, args.runs + 1)] for e in (old, new)]
        line = "%-22s" % (scenario + " " + link)
        for metric in ("p50", "p95", "fps", "cpu"):
            before, after, mark = verdict(metric, link, [r[metric] for r in side[0]], [r[metric] for r in side[1]])
            total[mark] += 1
            report.append([scenario, link, metric, before, after, mark])
            line += "%-26s" % ("-" if before is None else "%.1f -> %.1f%s" % (before, after, marks[mark]))
        errors = sum(r["errors"] for r in side[1])
        if errors:
            total[-1] += 1
            line += "WRONG PICTURES: %d" % errors
        print(line)
    print("\n%d better, %d worse, %d same (%.0f s)" % (total[1], total[-1], total[0], time.time() - started))
    if args.json:
        json.dump(report, open(args.json, "w"))
    return total[-1] > 0


def main():
    parser = argparse.ArgumentParser(prog="./dev")
    commands = parser.add_subparsers(dest="command", required=True)
    c = commands.add_parser("check", help="does it still work?")
    c.add_argument("--all", action="store_true", help="also the tests of the panel and the tools")
    st = commands.add_parser("streams", help="every stream mode against one engine build")
    st.add_argument("--engine", default=ENGINE)
    st.add_argument("--parallel", type=int, default=4)
    b = commands.add_parser("bench", help="is it better or worse than the baseline?")
    b.add_argument("--accept", action="store_true", help="make the current commit the baseline")
    b.add_argument("--engine", help="compare this build instead of the current source")
    b.add_argument("--rows", default="typing:usb,page_scroll:usb,window_drag:usb,fullvideo:usb,page_scroll:wifi,fullvideo:wifi",
                   help="workload:link, from docs/latency-lab.md")
    b.add_argument("--runs", type=int, default=4)
    b.add_argument("--json")
    args = parser.parse_args()
    if args.command == "check":
        return check(args.all)
    if args.command == "streams":
        return not streams(os.path.abspath(args.engine), args.parallel)
    if args.accept:
        commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, text=True)
        open(BASELINE_FILE, "w").write(commit)
        print("baseline is now " + commit.strip())
        return 0
    return bench(args)


if __name__ == "__main__":
    sys.exit(main())
