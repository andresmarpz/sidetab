#!/usr/bin/env python3
"""Performance comparison: Blood panel against the old Rust/Rune panel (commit dbfbb50).

Both binaries do the same headless work from the repository root (so bundled fonts resolve):

  startup_ms   process launch -> first frame's pixels read back (GPU included, no PNG write)
  redraw_ms    CPU frame time for one state change: tap the Settings gear (GPU wait excluded)
  idle_cpu_s   process CPU time (user+system) for 30 s of real-time idle at 60 Hz, first frame included
  memory_kb    RSS after the first frame, median of three samples (same idle run)
  size_bytes   executable size

The old binary renders with Rune's headless tooling (`--first-pixels`, `--script`, `--realtime`);
the Blood binary uses its `--bench first|redraw|idle` modes in app/bench.blood. Runs are interleaved
in paired rounds and compared on per-round paired differences with a bootstrap confidence interval.

With `--gate`: exit 0 only when every metric passes, 1 when a metric is slower or inconclusive,
2 when measurement could not finish. `--self-test` checks an old/old control and a slowed build.
"""
import argparse
import hashlib
import json
import os
import random
import re
import select
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_REFERENCE = "dbfbb50"
DEFAULT_SCENE = "connected-usb"
DEFAULT_THEME = "dark"
BLOOD = os.environ.get("BLOOD") or shutil.which("blood") or os.path.expanduser("~/.blood/bin/blood")


def log(message):
    print(message, flush=True)


def err(message):
    print(message, file=sys.stderr, flush=True)


class LineReader:
    """Timestamped newline reader over a child's stdout pipe."""

    def __init__(self, fd):
        self.fd = fd
        self.buf = b""

    def readline(self, timeout):
        deadline = time.perf_counter() + timeout
        while b"\n" not in self.buf:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for child output")
            ready, _, _ = select.select([self.fd], [], [], remaining)
            if not ready:
                raise TimeoutError("timed out waiting for child output")
            chunk = os.read(self.fd, 4096)
            if not chunk:
                break
            self.buf += chunk
        if b"\n" not in self.buf:
            line, self.buf = self.buf, b""
            return line.decode("utf-8", "replace")
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode("utf-8", "replace")


def parse_first_marker(line, old):
    if old:
        prefix = "rune-first-pixels "
        if not line.startswith(prefix):
            return None
        return json.loads(line[len(prefix):])
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    if value.get("mode") == "first":
        return value
    return None


def parse_idle_marker(line, old):
    if old:
        return line.startswith("rune-first-pixels ")
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return False
    return value.get("mode") == "idle-ready"


def startup_args(binary, old, args):
    if old:
        return [binary, "--scene", args.scene, "--theme", args.theme, "--first-pixels"]
    return [binary, "--bench", "first", "--scene", args.scene, "--theme", args.theme]


def redraw_script(args, workdir):
    path = os.path.join(workdir, "tap-open-settings.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump([{"t": 0.1, "type": "tap", "key": "open-settings", "hold": 0}], handle)
    return path


def measure_startup(binary, old, args):
    command = startup_args(binary, old, args)
    t0 = time.perf_counter_ns()
    proc = subprocess.Popen(
        command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
    )
    reader = LineReader(proc.stdout.fileno())
    marker = None
    try:
        deadline = time.perf_counter() + 20.0
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise TimeoutError("startup marker timed out")
            line = reader.readline(remaining)
            if not line:
                break
            marker = parse_first_marker(line, old)
            if marker is not None:
                break
        t1 = time.perf_counter_ns()
        proc.wait(timeout=10.0)
    except Exception:
        proc.kill()
        proc.wait()
        raise
    finally:
        proc.stdout.close()
    if marker is None:
        raise RuntimeError("no first-frame marker from %s (exit %s)" % (binary, proc.returncode))
    if proc.returncode != 0:
        raise RuntimeError("%s failed with exit %s" % (binary, proc.returncode))
    return (t1 - t0) / 1e6, marker


def measure_redraw(binary, old, args, workdir):
    if old:
        snap = os.path.join(workdir, "old-redraw.png")
        command = [
            binary, "--snap", snap, "--scene", args.scene, "--theme", args.theme,
            "--frames", "2", "--fps", "10", "--script", redraw_script(args, workdir),
        ]
        result = subprocess.run(
            command, cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, timeout=30.0,
        )
        match = re.search(r"frame cpu mean ([0-9.]+) ms", result.stderr)
        if result.returncode != 0 or not match:
            raise RuntimeError("old redraw failed (exit %s): %s" % (result.returncode, result.stderr[-300:]))
        return float(match.group(1))
    command = [binary, "--bench", "redraw", "--scene", args.scene, "--theme", args.theme]
    result = subprocess.run(
        command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, timeout=30.0,
    )
    if result.returncode != 0:
        raise RuntimeError("blood redraw failed (exit %s): %s" % (result.returncode, result.stdout[-300:]))
    for line in result.stdout.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if value.get("mode") == "redraw":
            if value.get("changed") != 1:
                raise RuntimeError("blood redraw did not reach Settings: %s" % line)
            return float(value["frame_cpu_ms"])
    raise RuntimeError("no redraw result from %s: %s" % (binary, result.stdout[-300:]))


def rss_kb(pid):
    output = subprocess.check_output(
        ["ps", "-o", "rss=", "-p", str(pid)], text=True, timeout=5.0
    ).strip()
    if not output:
        raise RuntimeError("process %s exited while sampling RSS" % pid)
    value = int(output.splitlines()[0].strip())
    if value <= 0:
        raise RuntimeError("process %s is already a zombie while sampling RSS" % pid)
    return value


def measure_idle(binary, old, args):
    if old:
        command = [
            binary, "--scene", args.scene, "--theme", args.theme,
            "--realtime", "--duration", str(args.idle_seconds), "--fps", "60", "--first-pixels",
        ]
    else:
        command = [
            binary, "--bench", "idle", "--scene", args.scene, "--theme", args.theme,
            "--duration", str(args.idle_seconds),
        ]
    started = time.perf_counter()
    proc = subprocess.Popen(
        command, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
    )
    reader = LineReader(proc.stdout.fileno())
    ready = False
    try:
        deadline = time.perf_counter() + 30.0
        while time.perf_counter() < deadline:
            line = reader.readline(max(0.1, deadline - time.perf_counter()))
            if parse_idle_marker(line, old):
                ready = True
                break
        if not ready:
            raise RuntimeError("no idle-ready marker from %s" % binary)
        ready_at = time.perf_counter()
        samples = []
        for offset in (0.5, 1.0, 1.5):
            wait = ready_at + offset - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
            samples.append(rss_kb(proc.pid))
        pid, status, usage = os.wait4(proc.pid, 0)
        if pid != proc.pid:
            raise RuntimeError("wait4 returned unexpected pid")
        if os.WIFEXITED(status):
            code = os.WEXITSTATUS(status)
        else:
            code = -os.WTERMSIG(status)
        proc.returncode = code
        if code != 0:
            raise RuntimeError("%s idle run failed with exit %s" % (binary, code))
        wall = time.perf_counter() - started
        if wall < max(0.5, args.idle_seconds * 0.8):
            raise RuntimeError("%s idle run ended too early (%.2fs)" % (binary, wall))
    except Exception:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        proc.wait()
        raise
    finally:
        proc.stdout.close()
    cpu_s = usage.ru_utime + usage.ru_stime
    return cpu_s, statistics.median(samples)


def ensure_program(path, what):
    path = os.path.expanduser(path)
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise RuntimeError("%s binary is not executable: %s" % (what, path))
    return path


def work_directory(args):
    directory = (
        args.work_dir
        or os.environ.get("SIDETAB_PANEL_COMPARE_DIR")
        or os.path.join(tempfile.gettempdir(), "opencode", "panel_compare")
    )
    directory = os.path.expanduser(directory)
    os.makedirs(directory, exist_ok=True)
    return directory


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_blood(args, workdir):
    if args.blood:
        return ensure_program(args.blood, "Blood")
    binary = os.path.join(workdir, "panel-blood")
    stamp = binary + ".stamp"
    # Rebuild when panel sources or the ui patch/build inputs are newer than the cached binary.
    newest = 0.0
    for root in (os.path.join(REPO, "app"), os.path.join(REPO, "core")):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in (".blood", "target")]
            for name in filenames:
                try:
                    newest = max(newest, os.path.getmtime(os.path.join(dirpath, name)))
                except OSError:
                    pass
    for extra in ("scripts/build-panel-patched.sh", "tools/patches/ui_mac_fast.patch",
                  "tools/gen_ui_glyphs.c", "package.lock", "workspace.blood"):
        try:
            newest = max(newest, os.path.getmtime(os.path.join(REPO, extra)))
        except OSError:
            pass
    if not os.path.isfile(binary) or not os.path.isfile(stamp) or os.path.getmtime(stamp) < newest:
        log("building Blood panel with the ui patch ...")
        blood = BLOOD if os.path.exists(BLOOD) else shutil.which("blood")
        if not blood:
            raise RuntimeError("blood compiler not found (set BLOOD)")
        wrapper = os.path.join(REPO, "scripts", "build-panel-patched.sh")
        env = os.environ.copy()
        env["BLOOD"] = blood
        subprocess.run([wrapper, "-o", binary], cwd=REPO, env=env, check=True)
        with open(stamp, "w", encoding="utf-8") as handle:
            handle.write("ok\n")
    return ensure_program(binary, "Blood")


def ensure_old(args, workdir):
    if args.old:
        return ensure_program(args.old, "old panel")
    commit = subprocess.check_output(
        ["git", "-C", REPO, "rev-parse", args.reference + "^{commit}"],
        text=True, timeout=10.0,
    ).strip()
    cache = os.path.join(workdir, "old-sidetab-" + args.reference)
    stamp = cache + ".json"
    if os.path.isfile(cache) and os.access(cache, os.X_OK) and not args.rebuild_old:
        try:
            with open(stamp, encoding="utf-8") as handle:
                saved = json.load(handle)
            if saved.get("commit") == commit and saved.get("sha256") == file_sha256(cache):
                return cache
        except (OSError, ValueError):
            pass
    source = os.path.join(workdir, "old-source-" + args.reference)
    if os.path.isdir(source):
        shutil.rmtree(source)
    os.makedirs(source)
    log("extracting old panel at %s (%s) ..." % (args.reference, commit[:12]))
    archive = subprocess.run(
        ["git", "-C", REPO, "archive", commit, "app"],
        stdout=subprocess.PIPE, check=True,
    )
    subprocess.run(["tar", "-x", "-C", source], input=archive.stdout, check=True)
    target = os.path.join(workdir, "old-cargo-target")
    log("building old panel (%s) ..." % args.reference)
    subprocess.run(
        [
            "cargo", "build", "--release",
            "--manifest-path", os.path.join(source, "app", "Cargo.toml"),
            "--target-dir", target,
        ],
        cwd=REPO, check=True,
    )
    built = os.path.join(target, "release", "sidetab")
    if not os.path.isfile(built):
        raise RuntimeError("cargo did not produce %s" % built)
    shutil.copy2(built, cache)
    os.chmod(cache, 0o755)
    with open(stamp, "w", encoding="utf-8") as handle:
        json.dump({"reference": args.reference, "commit": commit, "sha256": file_sha256(cache)}, handle)
    return cache


def paired_order(round_index, old_first):
    if round_index % 2 == 0:
        return [("old", True), ("blood", False)]
    return [("blood", False), ("old", True)]


def bootstrap_ci(diffs, seed=0xB100D, iterations=2000):
    if not diffs:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n = len(diffs)
    medians = []
    for _ in range(iterations):
        sample = [diffs[rng.randrange(n)] for _ in range(n)]
        medians.append(statistics.median(sample))
    medians.sort()
    lo = medians[int(0.025 * (iterations - 1))]
    hi = medians[int(0.975 * (iterations - 1))]
    return lo, hi


def summarize(name, old_values, blood_values, unit, abs_floor, rel_floor, old_text, blood_text):
    old_median = statistics.median(old_values)
    blood_median = statistics.median(blood_values)
    diffs = [b - o for o, b in zip(old_values, blood_values)]
    diff_median = statistics.median(diffs)
    ci_lo, ci_hi = bootstrap_ci(diffs, seed=0xB100D + sum(ord(c) for c in name))
    floor = max(abs_floor, rel_floor * abs(old_median))
    if ci_lo > floor:
        verdict = "SLOWER"
    elif ci_hi <= floor:
        verdict = "pass"
    else:
        verdict = "inconclusive"
    return {
        "name": name,
        "unit": unit,
        "old": old_median,
        "blood": blood_median,
        "diff": diff_median,
        "ci_lo": ci_lo,
        "ci_hi": ci_hi,
        "floor": floor,
        "verdict": verdict,
        "old_text": old_text,
        "blood_text": blood_text,
    }


def format_row(row):
    return "%-13s old %10s  blood %10s  diff %+9.3f %-3s  ci95 [%+9.3f, %+9.3f]  floor %.3f %-3s  %s" % (
        row["name"],
        row["old_text"],
        row["blood_text"],
        row["diff"],
        row["unit"],
        row["ci_lo"],
        row["ci_hi"],
        row["floor"],
        row["unit"],
        row["verdict"],
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--old", help="old panel binary (built from --reference when omitted)")
    parser.add_argument("--blood", help="Blood panel binary (built from this tree when omitted)")
    parser.add_argument("--reference", default=DEFAULT_REFERENCE, help="old panel git commit (default dbfbb50)")
    parser.add_argument("--work-dir", help="cache/work directory (default $TMPDIR/opencode/panel_compare)")
    parser.add_argument("--scene", default=DEFAULT_SCENE)
    parser.add_argument("--theme", default=DEFAULT_THEME, choices=["dark", "light"])
    parser.add_argument("--rounds", type=int, default=11, help="interleaved paired rounds for startup/redraw")
    parser.add_argument("--idle-rounds", type=int, default=2, help="interleaved paired rounds for idle/memory")
    parser.add_argument("--idle-seconds", type=int, default=30, help="real-time idle duration (default 30 s)")
    parser.add_argument("--rebuild-old", action="store_true", help="rebuild the cached old reference binary")
    parser.add_argument("--gate", action="store_true", help="exit 0 only when every metric passes; 1 if slower or inconclusive")
    parser.add_argument("--self-test", action="store_true", help="check old/old control and a deliberately slowed build")
    args = parser.parse_args(argv)
    if args.rounds < 1 or args.idle_rounds < 1 or args.idle_seconds < 1:
        parser.error("rounds, idle-rounds and idle-seconds must be positive")

    try:
        workdir = work_directory(args)
        if args.self_test:
            return self_test(args, workdir)
        old_bin = ensure_old(args, workdir)
        blood_bin = ensure_blood(args, workdir)
        return compare(args, workdir, old_bin, blood_bin)
    except Exception as exc:
        err("panel_compare: %s" % exc)
        return 2


def same_old_binary(old_bin, blood_bin):
    try:
        return os.path.samefile(old_bin, blood_bin)
    except OSError:
        return os.path.realpath(old_bin) == os.path.realpath(blood_bin)


def compare(args, workdir, old_bin, blood_bin):
    blood_is_old = same_old_binary(old_bin, blood_bin)
    redraw_script(args, workdir)

    # Warm both binaries once so the paired rounds measure warmed caches/shaders.
    measure_startup(old_bin, True, args)
    measure_startup(blood_bin, blood_is_old, args)
    measure_redraw(old_bin, True, args, workdir)
    measure_redraw(blood_bin, blood_is_old, args, workdir)

    startup_old, startup_blood = [], []
    redraw_old, redraw_blood = [], []
    for round_index in range(args.rounds):
        for side, _ in paired_order(round_index, True):
            if side == "old":
                value, _ = measure_startup(old_bin, True, args)
                startup_old.append(value)
                value = measure_redraw(old_bin, True, args, workdir)
                redraw_old.append(value)
            else:
                value, _ = measure_startup(blood_bin, blood_is_old, args)
                startup_blood.append(value)
                value = measure_redraw(blood_bin, blood_is_old, args, workdir)
                redraw_blood.append(value)

    idle_old, idle_blood = [], []
    mem_old, mem_blood = [], []
    for round_index in range(args.idle_rounds):
        for side, _ in paired_order(round_index, True):
            if side == "old":
                cpu, memory = measure_idle(old_bin, True, args)
                idle_old.append(cpu)
                mem_old.append(memory)
            else:
                cpu, memory = measure_idle(blood_bin, blood_is_old, args)
                idle_blood.append(cpu)
                mem_blood.append(memory)

    size_old = os.path.getsize(old_bin)
    size_blood = os.path.getsize(blood_bin)

    rows = []
    rows.append(summarize("startup", startup_old, startup_blood, "ms", 1.0, 0.04,
                          "%.2f" % statistics.median(startup_old), "%.2f" % statistics.median(startup_blood)))
    rows.append(summarize("redraw", redraw_old, redraw_blood, "ms", 0.10, 0.05,
                          "%.2f" % statistics.median(redraw_old), "%.2f" % statistics.median(redraw_blood)))
    rows.append(summarize("idle_cpu", idle_old, idle_blood, "s", 0.02, 0.05,
                          "%.2f" % statistics.median(idle_old), "%.2f" % statistics.median(idle_blood)))
    rows.append(summarize("memory", mem_old, mem_blood, "kb", 1024.0, 0.03,
                          "%.0f" % statistics.median(mem_old), "%.0f" % statistics.median(mem_blood)))
    size_row = {
        "name": "size", "unit": "MB", "old": size_old, "blood": size_blood,
        "diff": (size_blood - size_old) / (1024.0 * 1024.0),
        "ci_lo": (size_blood - size_old) / (1024.0 * 1024.0),
        "ci_hi": (size_blood - size_old) / (1024.0 * 1024.0),
        "floor": 0.0,
        "verdict": "SLOWER" if size_blood > size_old else "pass",
        "old_text": "%.2f" % (size_old / (1024.0 * 1024.0)),
        "blood_text": "%.2f" % (size_blood / (1024.0 * 1024.0)),
    }
    rows.append(size_row)

    log("panel comparison: %s vs old %s" % (os.path.basename(blood_bin), args.reference))
    for row in rows:
        log(format_row(row))
    slower = [row["name"] for row in rows if row["verdict"] == "SLOWER"]
    inconclusive = [row["name"] for row in rows if row["verdict"] == "inconclusive"]
    log("verdict: %s" % ("SLOWER: " + ", ".join(slower) if slower else
                         ("INCONCLUSIVE: " + ", ".join(inconclusive) if inconclusive else "pass")))
    if not args.gate:
        return 0
    if slower or inconclusive:
        return 1
    return 0


def self_test(args, workdir):
    old_bin = ensure_old(args, workdir)
    script = os.path.abspath(__file__)
    base = [sys.executable, script, "--old", old_bin, "--rounds", str(max(args.rounds, 31)),
            "--idle-rounds", "1", "--idle-seconds", "2", "--work-dir", workdir, "--gate"]
    log("self-test: old/old control ...")
    control = subprocess.run(base + ["--blood", old_bin], cwd=REPO,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if control.returncode != 0:
        err("self-test FAILED: old/old control exited %d:\n%s" % (control.returncode, control.stdout[-1200:]))
        return 1
    blood_bin = ensure_blood(args, workdir)
    slowed = os.path.join(workdir, "slowed-panel.sh")
    with open(slowed, "w", encoding="utf-8") as handle:
        handle.write("#!/bin/sh\ncase \" $* \" in\n  *\" first \"*) sleep 0.02 ;;\nesac\nexec %s \"$@\"\n" % shlex.quote(blood_bin))
    os.chmod(slowed, 0o755)
    log("self-test: deliberately slowed build ...")
    slow = subprocess.run(base + ["--blood", slowed], cwd=REPO,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if slow.returncode != 1 or "SLOWER" not in slow.stdout:
        err("self-test FAILED: slowed build exited %d (expected 1 SLOWER):\n%s" %
            (slow.returncode, slow.stdout[-1200:]))
        return 1
    log("self-test: PASS (old/old pass, slowed build caught)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
