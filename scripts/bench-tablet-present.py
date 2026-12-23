#!/usr/bin/env python3
"""Tablet present benchmark: before/after and queue/front, interleaved.

Builds (or takes) the before and after APKs and the engine, checks the signing certificate
against the installed app, update-installs only, drives the fake-source scripted scenarios
on USB, and prints latency, fps, frame intervals, refreshes, GPU time, skips and a picture
check. Every changed tablet setting and the originally installed app are restored.
"""
import argparse
import bisect
import fcntl
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADB = shutil.which("adb") or "/opt/homebrew/bin/adb"
PACKAGE = "com.andresmarpz.sidetab"
FLIGHT_TOOL = os.path.join(ROOT, "tools", "flight", "flight.py")
SCENARIOS = {
    "typing": "typing",
    "scroll": "page_scroll",
    "drag": "drag",
    "video": "video",
    "fullvideo": "fullvideo",
    "mix": "mix",
}


class Locks:
    def __init__(self, directory, tablet=True, quiet=True):
        self.tablet = os.path.join(directory, "tablet.lock") if tablet else None
        self.quiet = os.path.join(directory, "quiet.lock") if quiet else None
        self.fds = []

    @staticmethod
    def quiet_only():
        directory = os.path.join(tempfile.gettempdir(), "opencode")
        return Locks(directory, tablet=False, quiet=True)

    def __enter__(self):
        for path in (self.tablet, self.quiet):
            if path is None:
                continue
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            except OSError:
                pass
            fd = open(path, "a+")
            fcntl.lockf(fd, fcntl.LOCK_EX)
            self.fds.append(fd)
        return self

    def __exit__(self, *_):
        for fd in reversed(self.fds):
            try:
                fcntl.lockf(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            fd.close()
        self.fds = []


def run(cmd, cwd=None, env=None, timeout=None):
    return subprocess.run(
        cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=timeout,
    )


def adb(serial, *args, timeout=30):
    cmd = [ADB]
    if serial:
        cmd += ["-s", serial]
    return run(cmd + list(args), timeout=timeout)


def q(v, p):
    if not v:
        return float("nan")
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))]


def env_with_android():
    env = os.environ.copy()
    home = os.path.expanduser("~")
    if not env.get("JAVA_HOME"):
        candidate = "/opt/homebrew/opt/openjdk@17"
        if os.path.isdir(candidate):
            env["JAVA_HOME"] = candidate
    if not env.get("ANDROID_HOME"):
        env["ANDROID_HOME"] = os.path.join(home, "Library/Android/sdk")
    if not env.get("ANDROID_NDK_HOME"):
        ndk = os.path.join(env["ANDROID_HOME"], "ndk", "29.0.14206865")
        if os.path.isdir(ndk):
            env["ANDROID_NDK_HOME"] = ndk
    env["PATH"] = os.pathsep.join([
        os.path.join(env.get("JAVA_HOME", ""), "bin"),
        os.path.join(home, ".blood", "bin"),
        os.path.join(env["ANDROID_HOME"], "platform-tools"),
        env.get("PATH", ""),
    ])
    return env


def signer_digest(apk, env):
    home = os.path.expanduser("~")
    sdk = env.get("ANDROID_HOME", os.path.join(home, "Library/Android/sdk"))
    builds = sorted(glob.glob(os.path.join(sdk, "build-tools", "*")), key=lambda p: os.path.basename(p))
    if not builds:
        raise RuntimeError("apksigner not found in Android build-tools")
    out = run([os.path.join(builds[-1], "apksigner"), "verify", "--print-certs", apk], env=env).stdout
    match = re.search(r"Signer #1 certificate SHA-256 digest: ([0-9a-fA-F]+)", out)
    if not match:
        raise RuntimeError("could not read the signing certificate of %s" % apk)
    return match.group(1).lower()


def extract_ref(ref, dest):
    os.makedirs(dest, exist_ok=True)
    archive = subprocess.Popen(["git", "archive", ref], cwd=ROOT, stdout=subprocess.PIPE)
    untar = subprocess.Popen(["tar", "-x", "-C", dest], stdin=archive.stdout)
    archive.stdout.close()
    if untar.wait() != 0 or archive.wait() != 0:
        raise RuntimeError("could not extract git ref %s" % ref)


def build_apk(ref, workdir, env):
    if ref == "WORKTREE":
        with Locks.quiet_only():
            res = run([os.path.join(ROOT, "scripts", "build-android.sh")], cwd=ROOT, env=env)
            if res.returncode != 0:
                raise RuntimeError("after build failed:\n" + res.stdout[-2000:] + res.stderr[-2000:])
        out = os.path.join(workdir, "after.apk")
        shutil.copy2(os.path.join(ROOT, "dist", "sidetab.apk"), out)
        return out
    src = os.path.join(workdir, "source-" + ref.replace("/", "_"))
    extract_ref(ref, src)
    with Locks.quiet_only():
        res = run([os.path.join(src, "scripts", "build-android.sh")], cwd=src, env=env)
        if res.returncode != 0:
            raise RuntimeError("before build failed:\n" + res.stdout[-2000:] + res.stderr[-2000:])
    out = os.path.join(workdir, "before.apk")
    shutil.copy2(os.path.join(src, "dist", "sidetab.apk"), out)
    return out


def build_engine(ref, workdir, env):
    out = os.path.join(workdir, "sidetab-engine")
    if ref == "WORKTREE":
        src = ROOT
    else:
        src = os.path.join(workdir, "engine-" + ref.replace("/", "_"))
        extract_ref(ref, src)
    blood = shutil.which("blood") or os.path.join(os.path.expanduser("~"), ".blood", "bin", "blood")
    engine_env = {**env, "MACOSX_DEPLOYMENT_TARGET": "14.0"}
    res = run([blood, "build", "engine.main", "--release", "-o", out],
              cwd=os.path.join(src, "engine"), env=engine_env)
    if res.returncode != 0 or not os.path.isfile(out):
        raise RuntimeError("engine build failed:\n" + res.stdout[-2000:] + res.stderr[-2000:])
    return out


def parse_latency(text):
    rows = []
    period = 0
    for block in text.split("@@"):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        try:
            if len(lines[0].split()) == 1:
                period = int(lines[0].split()[0])
                lines = lines[1:]
        except ValueError:
            pass
        for line in lines:
            parts = line.split()
            if len(parts) != 3:
                continue
            try:
                a, b, c = map(int, parts)
            except ValueError:
                continue
            if 0 < a < (1 << 62) and 0 < b < (1 << 62):
                rows.append((a, b, c))
    return period, rows


def sample_sf(serial):
    txt = adb(serial, "shell", "dumpsys SurfaceFlinger --list").stdout
    layers = set()
    for line in txt.splitlines():
        m = re.search(r"([0-9a-f]+ SurfaceView\[" + re.escape(PACKAGE) + r"/[^\]]*\](?:\(BLAST\))?#\d+)", line)
        if m:
            layers.add(m.group(1))
    if not layers:
        for line in txt.splitlines():
            m = re.search(r"(" + re.escape(PACKAGE) + r"/" + re.escape(PACKAGE) + r"\.MainActivity#\d+)", line)
            if m:
                layers.add(m.group(1))
    if not layers:
        return 0, []
    script = "; ".join('dumpsys SurfaceFlinger --latency "%s"; echo @@' % layer for layer in sorted(layers))
    return parse_latency(adb(serial, "shell", script, timeout=20).stdout)


def summarize_flight(paths, warmup_us):
    pres = []
    sents = {}
    syncs = []
    skips = {}
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if '"t":"pres"' not in line and '"t":"sent"' not in line and \
                            '"t":"sync"' not in line and '"t":"skip"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    kind = obj.get("t")
                    if kind == "pres":
                        pres.append(obj)
                    elif kind == "sent":
                        sents[obj.get("pts")] = obj
                    elif kind == "sync":
                        syncs.append(obj)
                    elif kind == "skip":
                        skips[obj.get("tsUs", 0)] = (obj.get("reason", "?"), int(obj.get("count", 1)))
        except OSError:
            pass
    pres = [p for p in pres if not p.get("late") and p.get("tilesPres", 1) > 0]
    seen = set()
    unique = []
    for p in pres:
        if p.get("pts") in seen:
            continue
        seen.add(p.get("pts"))
        unique.append(p)
    unique.sort(key=lambda p: p.get("tabPresentUs", 0))
    if not unique:
        return {"pres": [], "e2e": [], "skip": {}, "warm_host": 0}
    first = unique[0]["tabPresentUs"]
    unique = [p for p in unique if p["tabPresentUs"] >= first + warmup_us]
    offsets = []
    for s in syncs:
        if all(isinstance(s.get(k), (int, float)) for k in ("hostSendUs", "hostRecvUs", "tabletUs")):
            offsets.append(s["tabletUs"] - (s["hostSendUs"] + s["hostRecvUs"]) / 2.0)
    offsets.sort()
    offset = offsets[len(offsets) // 2] if offsets else 0.0
    e2e = []
    for p in unique:
        sent = sents.get(p.get("pts"))
        if sent and sent.get("capUs"):
            e2e.append(((p["tabPresentUs"] - offset) - sent["capUs"]) / 1000.0)
    warm_host = min((s.get("capUs", 0) for s in sents.values()), default=0) + warmup_us
    skip_out = {}
    for ts, (reason, count) in skips.items():
        if ts >= warm_host:
            skip_out[reason] = skip_out.get(reason, 0) + count
    return {"pres": unique, "e2e": e2e, "skip": skip_out, "warm_host": warm_host}


def parse_stages(lines):
    stages = {}
    for line in lines:
        for name, p50, p95, n in re.findall(
            r"(?:^|\s)([a-z][a-z >-]*?)=([\d.]+)/([\d.]+)\(n(\d+)\)", line
        ):
            if name.startswith("stages "):
                name = name[len("stages "):]
            stages.setdefault(name, []).append((float(p50), float(p95), int(n)))
    out = {}
    for name, values in stages.items():
        out[name] = [q([v[0] for v in values], 0.5), max(v[1] for v in values)]
    return out


def run_once(args, serial, engine, apk, app_label, mode, workload, home, data_dir, seconds):
    front = mode == "front"
    scenario = SCENARIOS.get(workload, workload)
    out_path = os.path.join(args.work, app_label + "-" + mode + "-" + workload + ".out")
    err_path = os.path.join(args.work, app_label + "-" + mode + "-" + workload + ".err")
    flight_dir = os.path.join(home, "Library/Logs/Sidetab/flight")
    before_files = set(glob.glob(os.path.join(flight_dir, "flight-*.jsonl")))
    env = os.environ.copy()
    env["HOME"] = home
    if scenario:
        env["SIDETAB_FAKE_SCENARIO"] = scenario
        env["SIDETAB_FAKE_SEED"] = "1"
    cmd = [engine, "--control-stdio", "--no-bonjour", "--fake-source", "--data-dir", data_dir,
           "--port", "7878"]
    if front:
        cmd.append("--front-buffer")
    with open(out_path, "w") as out_f, open(err_path, "w") as err_f:
        started = time.time()
        adb(serial, "reverse", "tcp:7878", "tcp:7878")
        adb(serial, "shell", "settings", "put", "system", "peak_refresh_rate", "120.0")
        eng = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out_f, stderr=err_f, env=env, text=True)
        adb(serial, "logcat", "-c")
        adb(serial, "shell", "am", "force-stop", PACKAGE)
        adb(serial, "shell", "am", "start", "-n", PACKAGE + "/.MainActivity")
        connected = False
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if '"state":"connected"' in open(out_path).read():
                    connected = True
                    break
            except OSError:
                pass
            time.sleep(0.05)
        time.sleep(0.12)
        rows = {}
        end = time.time() + seconds
        while time.time() < end:
            period, current = sample_sf(serial)
            for row in current:
                rows[row] = True
            time.sleep(0.25)
        period, current = sample_sf(serial)
        for row in current:
            rows[row] = True
        data = sorted(rows)
        new_files = [p for p in glob.glob(os.path.join(flight_dir, "flight-*.jsonl")) if p not in before_files]
        if not new_files:
            new_files = sorted(glob.glob(os.path.join(flight_dir, "flight-*.jsonl")), key=os.path.getmtime)[-1:]
        flight = summarize_flight(new_files, int(args.warmup * 1_000_000))
        log_text = adb(serial, "logcat", "-d").stdout
        stage_lines = [l for l in log_text.splitlines() if "SidetabStages:" in l]
        if not stage_lines:
            wait = max(0.0, 5.25 - (time.time() - started))
            time.sleep(wait)
            try:
                eng.stdin.write('{"cmd":"configure","fps":30}\n')
                eng.stdin.flush()
            except (OSError, ValueError):
                pass
            time.sleep(1.2)
            log_text = adb(serial, "logcat", "-d").stdout
            stage_lines = [l for l in log_text.splitlines() if "SidetabStages:" in l]
        try:
            eng.stdin.write('{"cmd":"quit"}\n')
            eng.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            eng.wait(timeout=3)
        except subprocess.TimeoutExpired:
            eng.kill()
        log_text = adb(serial, "logcat", "-d").stdout
        notes = [l for l in log_text.splitlines() if any(
            k in l for k in ("large damage", "front active", "front disabled", "HELLO present")
        )]
    pres = flight["pres"]
    times = [p["tabPresentUs"] for p in pres if p.get("tabPresentUs", 0) > 0]
    intervals = [(times[i] - times[i - 1]) / 1000.0 for i in range(1, len(times))]
    refresh_ms = 1000.0 / 120.0
    multiples = [max(1, round(x / refresh_ms)) for x in intervals]
    repeated = sum(max(0, m - 2) for m in multiples)
    dropped = sum(1 for m in multiples if m <= 1)
    fps = ((len(times) - 1) / ((times[-1] - times[0]) / 1e6)) if len(times) > 1 and times[-1] > times[0] else -1.0
    vis = []
    if not front and data:
        by_desired = {}
        for desired, actual, _ in data:
            by_desired[desired] = max(by_desired.get(desired, 0), actual)
        keys = sorted(by_desired)
        for t in times:
            tn = t * 1000
            i = bisect.bisect_left(keys, tn)
            nearest = None
            for k in (i - 1, i, i + 1):
                if 0 <= k < len(keys) and abs(keys[k] - tn) <= 10_000_000:
                    if nearest is None or abs(keys[k] - tn) < abs(nearest - tn):
                        nearest = keys[k]
            if nearest is not None:
                actual = by_desired[nearest]
                if actual >= tn:
                    vis.append((actual // 1000 - t) / 1000.0)
    stages = parse_stages(stage_lines)
    return {
        "app": app_label, "mode": mode, "workload": workload, "connected": connected,
        "frames": len(times), "fps": round(fps, 1),
        "e2e": [round(q(flight["e2e"], .5), 2), round(q(flight["e2e"], .95), 2),
                round(q(flight["e2e"], .99), 2)] if flight["e2e"] else [],
        "interval": [round(q(intervals, .5), 2), round(q(intervals, .95), 2),
                     round(q(intervals, .99), 2)] if intervals else [],
        "repeated": repeated, "dropped": dropped,
        "swap_visible": [round(q(vis, .5), 2), round(q(vis, .95), 2)] if vis else [],
        "gpu": stages.get("draw"), "front_gpu": stages.get("front gpu"), "stages": stages,
        "skips": ", ".join("%s %d" % (k, v) for k, v in sorted(flight["skip"].items())) or "none",
        "notes": notes,
    }


def decode_png(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not PNG")
    pos = 8
    idat = []
    width = height = depth = color = interlace = 0
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"IDAT":
            idat.append(chunk)
        elif kind == b"IEND":
            break
    channels = 3 if color == 2 else 4
    raw = zlib.decompress(b"".join(idat))
    stride = width * channels
    out = bytearray(width * height * channels)
    prev = bytearray(stride)
    at = 0
    for y in range(height):
        kind = raw[at]
        at += 1
        line = bytearray(raw[at:at + stride])
        at += stride
        if kind == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif kind == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif kind == 3:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif kind == 4:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                up = prev[i]
                up_left = prev[i - channels] if i >= channels else 0
                p = left + up - up_left
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - up_left)
                pr = left if pa <= pb and pa <= pc else (up if pb <= pc else up_left)
                line[i] = (line[i] + pr) & 0xFF
        out[y * stride:(y + 1) * stride] = line
        prev = line
    if channels == 3:
        return bytes(out), width, height
    rgb = bytearray(width * height * 3)
    for c in range(3):
        rgb[c::3] = out[c::channels]
    return bytes(rgb), width, height


def static_pixel_rgb(x, y, width, height):
    if 200 <= x < 264 and 200 <= y < 264:
        return (0x12, 0xAB, 0x56)
    if 600 <= x < 664 and 400 <= y < 464:
        return (0xE4, 0x33, 0x99)
    if x % 64 == 0 or y % 64 == 0:
        return (0x38, 0x38, 0x38)
    half = width // 2
    if x >= half:
        band = min(5, ((x - half) * 6) // max(1, half))
        return [(235, 64, 52), (245, 196, 48), (52, 199, 89),
                (48, 176, 199), (88, 86, 214), (240, 240, 245)][band]
    r = (x * 220) // max(1, width)
    g = (y * 220) // max(1, height)
    return (r, g, 40)


def picture_error(path):
    pixels, width, height = decode_png(open(path, "rb").read())
    stride = width * 3
    bad = 0
    step = 2
    checked = 0
    # The moving box is under 96x96 pixels; the static picture is the true background.
    for y in range(0, height, step):
        for x in range(0, width, step):
            # Skip the small moving box region and the Android edge pill.
            if (16 <= x < 420 and 16 <= y < 260) or x < 16:
                continue
            at = y * stride + x * 3
            expected = static_pixel_rgb(x, y, width, height)
            checked += 1
            if abs(pixels[at] - expected[0]) > 8 or abs(pixels[at + 1] - expected[1]) > 8 or \
                    abs(pixels[at + 2] - expected[2]) > 8:
                bad += 1
    return 100.0 * bad / max(1, checked)


def format_table(rows):
    keys = sorted({(r["mode"], r["workload"]) for r in rows})
    print("\n%-4s %-10s %-9s %-8s %-22s %-16s %-14s %-8s %-11s %-14s %-6s" % (
        "mode", "workload", "build", "fps", "present p50/p95/p99", "interval p50/95/99",
        "rep/drop", "GPU p50/95", "SF swap->vis", "skips", "pic%"))
    for mode, workload in keys:
        for app in ("before", "after"):
            group = [r for r in rows if r["mode"] == mode and r["workload"] == workload and r["app"] == app]
            if not group:
                continue
            def med(key, idx=None):
                vals = []
                for r in group:
                    v = r.get(key)
                    if idx is not None:
                        if isinstance(v, list) and len(v) > idx:
                            vals.append(v[idx])
                    elif isinstance(v, (int, float)):
                        vals.append(v)
                return "%.1f" % q(vals, .5) if vals else "-"
            gpu = group[0].get("gpu")
            fgpu = group[0].get("front_gpu")
            shown = fgpu if mode == "front" and fgpu else gpu or fgpu
            gpu_txt = ("%.2f/%.2f" % (shown[0], shown[1])) if shown else "-"
            pic = group[0].get("picture")
            print("%-4s %-10s %-9s %-8s %-22s %-16s %-14s %-8s %-11s %-14s %-6s" % (
                mode, workload, app, med("fps"),
                "%s/%s/%s" % (med("e2e", 0), med("e2e", 1), med("e2e", 2)),
                "%s/%s/%s" % (med("interval", 0), med("interval", 1), med("interval", 2)),
                "%d/%d" % (sum(r["repeated"] for r in group), sum(r["dropped"] for r in group)),
                gpu_txt,
                "%s/%s" % (med("swap_visible", 0), med("swap_visible", 1)) if mode == "queue" else "-",
                group[0]["skips"], ("%.3f" % pic) if pic is not None else "-"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", default=None)
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--seconds", type=float, default=2.2)
    ap.add_argument("--warmup", type=float, default=0.45)
    ap.add_argument("--workloads", default="typing,scroll,drag,video,fullvideo")
    ap.add_argument("--modes", default="queue,front")
    ap.add_argument("--front-workloads", default=None)
    ap.add_argument("--before-ref", default="313f680",
                    help="base commit before this branch (default: 313f680)")
    ap.add_argument("--before-apk", default=None)
    ap.add_argument("--after-apk", default=None)
    ap.add_argument("--engine", default=None)
    ap.add_argument("--engine-ref", default="origin/port/latency-lab",
                    help="git ref with the scripted fake-source engine (default: origin/port/latency-lab)")
    ap.add_argument("--data-dir", default=os.path.expanduser("~/Library/Application Support/Sidetab"))
    ap.add_argument("--no-picture", action="store_true")
    args = ap.parse_args()
    env = env_with_android()
    locks_dir = os.path.join(tempfile.gettempdir(), "opencode")
    locks = Locks(locks_dir)
    work = tempfile.mkdtemp(prefix="sidetab-present-")
    args.work = work
    serial = args.serial
    if not serial:
        out = adb(None, "get-serialno").stdout.strip()
        serial = out if out and out != "unknown" else None
    app_installed = False
    original_apk = None
    peak_before = min_before = None
    reverse_before = []
    installed_current = None
    touched_device = False
    try:
        before_apk = args.before_apk or build_apk(args.before_ref, work, env)
        after_apk = args.after_apk or build_apk("WORKTREE", work, env)
        engine = args.engine
        if not engine:
            with Locks.quiet_only():
                engine = build_engine(args.engine_ref, work, env)
        before_sig = signer_digest(before_apk, env)
        after_sig = signer_digest(after_apk, env)
        if before_sig != after_sig:
            raise RuntimeError("before and after APKs have different signing certificates")
        with locks:
            reverse_before = adb(serial, "reverse", "--list").stdout
            peak_before = adb(serial, "shell", "settings", "get", "system", "peak_refresh_rate").stdout.strip()
            min_before = adb(serial, "shell", "settings", "get", "system", "min_refresh_rate").stdout.strip()
            touched_device = True
            path = adb(serial, "shell", "pm", "path", PACKAGE).stdout.strip()
            if path.startswith("package:"):
                app_installed = True
                original_apk = os.path.join(work, "installed.apk")
                data = subprocess.run(
                    [ADB] + (["-s", serial] if serial else []) + ["exec-out", "cat", path.split(":", 1)[1]],
                    stdout=subprocess.PIPE,
                ).stdout
                open(original_apk, "wb").write(data)
                installed_sig = signer_digest(original_apk, env)
                if installed_sig != after_sig:
                    raise RuntimeError(
                        "installed app certificate %s differs from the release APK %s; refusing to install"
                        % (installed_sig, after_sig))
        home = os.path.join(work, "home")
        data_dir = os.path.join(home, "Library/Application Support/Sidetab")
        os.makedirs(data_dir, exist_ok=True)
        for name in ("identity.key", "trusted.json", "host.json", "settings.json"):
            src = os.path.join(args.data_dir, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(data_dir, name))
        os.makedirs(os.path.join(home, "Library/Logs/Sidetab/flight"), exist_ok=True)
        open(os.path.join(data_dir, "flight.json"), "w").write('{"recording":true}')
        workloads = [w.strip() for w in args.workloads.split(",") if w.strip()]
        modes = [m.strip() for m in args.modes.split(",") if m.strip()]
        front_workloads = set(workloads if args.front_workloads is None else
                              [w.strip() for w in args.front_workloads.split(",") if w.strip()])
        picture = {}
        if not args.no_picture:
            for app_label, apk in (("before", before_apk), ("after", after_apk)):
                for mode in modes:
                    with locks:
                        r = adb(serial, "install", "-r", apk, timeout=60)
                        if r.returncode != 0 or "Success" not in (r.stdout + r.stderr):
                            raise RuntimeError("install failed: " + r.stdout + r.stderr)
                        adb(serial, "shell", "cmd", "package", "compile", "-m", "speed-profile", "-f", PACKAGE)
                        shot = os.path.join(work, "picture-%s-%s.png" % (app_label, mode))
                        # The default fake pattern is deterministic, so its static pixels are a true reference.
                        run_picture(args, serial, engine, app_label, mode, home, data_dir, shot)
                        picture[(app_label, mode)] = round(picture_error(shot), 4)
        rows = []
        for round_index in range(1, args.rounds + 1):
            order = [("before", before_apk), ("after", after_apk)] if round_index % 2 == 1 else \
                [("after", after_apk), ("before", before_apk)]
            for app_label, apk in order:
                for mode in modes:
                    todo = [w for w in workloads if mode != "front" or w in front_workloads]
                    for workload in todo:
                        with locks:
                            if installed_current != app_label:
                                r = adb(serial, "install", "-r", apk, timeout=60)
                                if r.returncode != 0 or "Success" not in (r.stdout + r.stderr):
                                    raise RuntimeError("install failed: " + r.stdout + r.stderr)
                                adb(serial, "shell", "cmd", "package", "compile", "-m", "speed-profile", "-f", PACKAGE)
                                installed_current = app_label
                            row = run_once(args, serial, engine, apk, app_label, mode, workload,
                                           home, data_dir, args.seconds)
                            row["round"] = round_index
                            row["picture"] = picture.get((app_label, mode))
                            rows.append(row)
                            print(json.dumps(row), flush=True)
        format_table(rows)
        open(os.path.join(work, "results.json"), "w").write(json.dumps(rows, indent=1))
        print("work dir:", work)
    finally:
        if touched_device:
            with locks:
                try:
                    if peak_before is not None:
                        if peak_before == "null":
                            adb(serial, "shell", "settings", "delete", "system", "peak_refresh_rate")
                        else:
                            adb(serial, "shell", "settings", "put", "system", "peak_refresh_rate", peak_before)
                    if min_before is not None:
                        if min_before == "null":
                            adb(serial, "shell", "settings", "delete", "system", "min_refresh_rate")
                        else:
                            adb(serial, "shell", "settings", "put", "system", "min_refresh_rate", min_before)
                    had_reverse = False
                    old_reverse = None
                    for line in reverse_before.splitlines():
                        parts = line.split()
                        if len(parts) >= 3 and parts[-2] == "tcp:7878":
                            had_reverse = True
                            old_reverse = parts[-1]
                    if old_reverse != "tcp:7878":
                        adb(serial, "reverse", "--remove", "tcp:7878")
                        if had_reverse and old_reverse:
                            adb(serial, "reverse", "tcp:7878", old_reverse)
                    if app_installed and original_apk:
                        adb(serial, "install", "-r", original_apk, timeout=60)
                except Exception as exc:
                    print("restore error:", exc, file=sys.stderr)
    return 0


def run_picture(args, serial, engine, app_label, mode, home, data_dir, shot):
    env = os.environ.copy()
    env["HOME"] = home
    env.pop("SIDETAB_FAKE_SCENARIO", None)
    env.pop("SIDETAB_FAKE_SEED", None)
    out_path = os.path.join(args.work, "picture-%s-%s.out" % (app_label, mode))
    cmd = [engine, "--control-stdio", "--no-bonjour", "--fake-source", "--data-dir", data_dir, "--port", "7878"]
    if mode == "front":
        cmd.append("--front-buffer")
    with open(out_path, "w") as out_f, open(os.path.join(args.work, "picture.err"), "w") as err_f:
        adb(serial, "reverse", "tcp:7878", "tcp:7878")
        eng = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out_f, stderr=err_f, env=env, text=True)
        try:
            adb(serial, "logcat", "-c")
            adb(serial, "shell", "am", "force-stop", PACKAGE)
            adb(serial, "shell", "am", "start", "-n", PACKAGE + "/.MainActivity")
            deadline = time.time() + 15
            connected = False
            while time.time() < deadline:
                try:
                    if '"state":"connected"' in open(out_path).read():
                        connected = True
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            if not connected:
                raise RuntimeError("picture run did not connect")
            # Leave time for the host switch card (1 s plus its 280 ms fade) to clear.
            time.sleep(2.5)
            with open(shot, "wb") as handle:
                subprocess.run([ADB] + (["-s", serial] if serial else []) + ["exec-out", "screencap", "-p"],
                               stdout=handle)
        finally:
            try:
                eng.stdin.write('{"cmd":"quit"}\n')
                eng.stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                eng.wait(timeout=3)
            except subprocess.TimeoutExpired:
                eng.kill()


if __name__ == "__main__":
    sys.exit(main())
