#!/usr/bin/env python3
"""Measure the tablet control path on a real tablet with a fake-source engine.

Run with both locks held, for example:
  lockf -k $TMPDIR/opencode/tablet.lock lockf -k $TMPDIR/opencode/quiet.lock \
    .venv/bin/python tools/device_control_bench.py --engine build/sidetab-engine \
    --action pointer --rate 120 --load idle --label layer-idle

Use the bench APK: release code plus the test hooks that enable the tablet traces.

Pointer mode starts the engine with SIDETAB_FAKE_CURSOR_HZ so the cursor worker sends
scripted CURSOR_POS messages, gathers the tablet's cursor-draw reports (telemetry curp) and
reports sample -> apply. For the View pointer it also reads SurfaceFlinger latency rows of the
activity window and reports sample -> visible (scan-out). The layer has no scan-out time:
SurfaceFlinger gives no valid present fence for a position-only transaction.

Touch mode starts the engine with SIDETAB_INPUT_TRACE=1, pushes scripted swipes over adb,
and joins the tablet's touch sample event time (log.tag.SidetabTouch DEBUG) with the engine
trace (rx = bytes read from the socket, ap = recorder/OS call).
"""
import argparse
import json
import os
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

ADB = "/opt/homebrew/bin/adb"
CLOCK_UPTIME_RAW = getattr(time, "CLOCK_UPTIME_RAW", 16)


def host_uptime_us():
    return time.clock_gettime_ns(CLOCK_UPTIME_RAW) // 1000


TAB_HOME = "/tmp/st-tab"
DATA_DIR = "/tmp/st-tab/Library/Application Support/Sidetab"
TAB_DIR = os.path.join(os.environ.get("TMPDIR", "/tmp"), "opencode", "tab")


def adb(*args, check=False):
    r = subprocess.run([ADB] + list(args), capture_output=True, text=True, errors="replace")
    if check and r.returncode != 0:
        raise RuntimeError("adb %s failed: %s" % (" ".join(args), r.stderr))
    return r.stdout


def host_cpu_seconds(pid):
    out = subprocess.run(["ps", "-p", str(pid), "-o", "cputime="], capture_output=True, text=True).stdout.strip()
    if not out:
        return 0.0
    try:
        parts = [float(x) for x in out.split(":")]
    except ValueError:
        return 0.0
    total = 0.0
    for value in parts:
        total = total * 60.0 + value
    return total


def app_cpu_ticks():
    pid = adb("shell", "pidof", "com.andresmarpz.sidetab").strip().split()
    if not pid:
        return None, 0
    text = adb("shell", "cat", "/proc/%s/stat" % pid[0]).strip()
    close = text.rfind(")")
    if close < 0:
        return pid[0], 0
    fields = text[close + 2:].split()
    try:
        return pid[0], int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return pid[0], 0


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * p
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def dist_line(name, values_ms):
    if not values_ms:
        return "%-24s n=0" % name
    return "%-24s n=%d p50=%.3f p95=%.3f p99=%.3f max=%.3f ms" % (
        name, len(values_ms), percentile(values_ms, 0.5), percentile(values_ms, 0.95),
        percentile(values_ms, 0.99), max(values_ms))


class EngineProc:
    def __init__(self, engine, label, env_extra, args, auto_pair=False):
        os.makedirs(TAB_DIR, exist_ok=True)
        self.stdout_path = os.path.join(TAB_DIR, label + ".out")
        self.stderr_path = os.path.join(TAB_DIR, label + ".err")
        self.stdout_file = open(self.stdout_path, "w", encoding="utf-8")
        self.stderr_file = open(self.stderr_path, "w", encoding="utf-8")
        env = os.environ.copy()
        env["HOME"] = TAB_HOME
        env["CFFIXED_USER_HOME"] = TAB_HOME
        env.update(env_extra)
        argv = [
            os.path.abspath(engine),
            "--control-stdio", "--no-bonjour", "--fake-source",
            "--data-dir", DATA_DIR, "--port", "7878",
        ] + args
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=self.stdout_file, stderr=self.stderr_file,
            env=env, text=True, bufsize=1,
        )
        self.pair_stop = False
        self.pair_thread = None
        if auto_pair:
            self.pair_thread = threading.Thread(target=self._auto_pair_loop, daemon=True)
            self.pair_thread.start()

    def _auto_pair_loop(self):
        seen = set()
        while not self.pair_stop and self.proc.poll() is None:
            for line in self.text().splitlines():
                if '"pairRequest"' not in line and '"usbPairRequest"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                key = (event.get("event"), event.get("id"), event.get("token"))
                if key in seen:
                    continue
                seen.add(key)
                try:
                    if self.proc.stdin is None:
                        return
                    self.proc.stdin.write(json.dumps({
                        "cmd": "pair", "id": event.get("id"), "accept": True,
                    }) + "\n")
                    self.proc.stdin.flush()
                except OSError:
                    return
            time.sleep(0.05)

    def wait_ready(self, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with open(self.stdout_path, "r", encoding="utf-8") as f:
                    if '"event":"ready"' in f.read():
                        return
            except OSError:
                pass
            if self.proc.poll() is not None:
                raise RuntimeError("engine exited early: %s" % self.proc.returncode)
            time.sleep(0.05)
        raise RuntimeError("engine not ready")

    def text(self):
        try:
            with open(self.stdout_path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def wait_connected(self, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if '"state":"connected"' in self.text():
                return True
            if self.proc.poll() is not None:
                raise RuntimeError("engine exited before client connected")
            time.sleep(0.1)
        return False

    def stop(self):
        self.pair_stop = True
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5.0)
        self.stdout_file.close()
        self.stderr_file.close()


class Telemetry(threading.Thread):
    def __init__(self, path):
        super().__init__(daemon=True)
        self.stop_flag = False
        self.lines = []
        self.lock = threading.Lock()
        self.sock = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(path)
                s.settimeout(0.1)
                self.sock = s
                break
            except OSError:
                time.sleep(0.05)
        if self.sock is None:
            raise RuntimeError("cannot connect telemetry socket %s" % path)

    def run(self):
        buf = b""
        while not self.stop_flag:
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            buf += data
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                with self.lock:
                    self.lines.append(obj)

    def take(self):
        with self.lock:
            out = self.lines
            self.lines = []
        return out

    def close(self):
        self.stop_flag = True
        try:
            self.sock.close()
        except OSError:
            pass
        self.join(timeout=2.0)


def clock_offset_us(syncs):
    valid = [s for s in syncs if 0 < s.get("rttUs", 0) < 500_000]
    if not valid:
        return None
    valid.sort(key=lambda s: s["rttUs"])
    offsets = []
    for s in valid[:min(6, len(valid))]:
        host_mid = 0.5 * (s["hostSendUs"] + s["hostRecvUs"])
        offsets.append(s["tabletUs"] - host_mid)
    offsets.sort()
    return offsets[len(offsets) // 2]


def layer_names():
    text = adb("shell", "dumpsys", "SurfaceFlinger", "--list")
    cursor = []
    window = []
    for line in text.splitlines():
        m = re.search(r"RequestedLayerState\{([^}]*)\}", line)
        if not m:
            continue
        name = m.group(1).split(" parentId=")[0]
        if "SidetabCursor" in name:
            cursor.append(name)
        if "com.andresmarpz.sidetab/com.andresmarpz.sidetab.MainActivity#" in name:
            idx = name.find("com.andresmarpz.sidetab/")
            tail = name[idx:]
            if "#" in tail:
                window.append(tail)
    return cursor, window


def sample_latency(layer):
    text = adb("shell", "dumpsys SurfaceFlinger --latency " + shlex.quote(layer))
    rows = []
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return rows
    # First line is the refresh period; rows have three integers.
    for line in lines[1:]:
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            desired, actual = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if 0 < desired < (1 << 62) and 0 < actual < (1 << 62):
            rows.append((desired, actual))
    return rows


def video_layers():
    names = adb("shell", "dumpsys", "SurfaceFlinger", "--list").splitlines()
    out = []
    for line in names:
        m = re.search(r"RequestedLayerState\{(.*?) parentId=", line)
        name = m.group(1) if m else line.strip()
        if "SurfaceView[com.andresmarpz.sidetab" in name and "(BLAST)" in name:
            out.append(name)
    return out


def pacing(presents_ns, start_ns, end_ns):
    """Intervals between the video pictures put on screen inside the window, in ms."""
    times = sorted(t for t in presents_ns if start_ns <= t <= end_ns)
    return [(b - a) / 1e6 for a, b in zip(times, times[1:])]


PERFETTO_CONFIG = """
buffers { size_kb: 98304 fill_policy: RING_BUFFER }
data_sources { config { name: "linux.ftrace" ftrace_config {
  ftrace_events: "sched/sched_switch"
  ftrace_events: "sched/sched_waking"
  ftrace_events: "power/cpu_frequency"
  ftrace_events: "power/gpu_frequency"
  ftrace_events: "kgsl/kgsl_pwrlevel"
  ftrace_events: "kgsl/kgsl_gpu_frequency"
  atrace_categories: "gfx"
  atrace_categories: "view"
  atrace_apps: "com.andresmarpz.sidetab"
} } }
data_sources { config { name: "linux.process_stats" } }
data_sources { config { name: "android.surfaceflinger.frametimeline" } }
duration_ms: %d
"""

TRACE_ON_TABLET = "/data/misc/perfetto-traces/sidetab.pftrace"


def start_trace(seconds):
    proc = subprocess.Popen(
        [ADB, "shell", "perfetto", "--txt", "-c", "-", "-o", TRACE_ON_TABLET],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True)
    proc.stdin.write(PERFETTO_CONFIG % int(seconds * 1000))
    proc.stdin.close()
    return proc


def require_unlocked():
    win = adb("shell", "dumpsys", "window")
    if "isKeyguardShowing=true" in win:
        raise RuntimeError("device is locked")


def launch_app(flags, clear_logcat=True):
    if clear_logcat:
        adb("logcat", "-c")
    adb("shell", "am", "force-stop", "com.andresmarpz.sidetab")
    argv = ["shell", "am", "start", "-n", "com.andresmarpz.sidetab/.MainActivity"]
    if flags:
        argv += ["--es", "trace", flags]
    adb(*argv)


def pointer_run(args, rate, load, label, force_kind="auto"):
    env = {"SIDETAB_FAKE_CURSOR_HZ": str(rate)}
    engine_args = args.engine_arg + ["--no-regions", "--no-dynamic-resolution"]
    if load == "idle":
        env["SIDETAB_FAKE_STATIC"] = "1"
    elif load == "motion":
        env["SIDETAB_FAKE_FULL_MOTION"] = "1"
    else:
        # A 60 fps video through the default path; full_motion only reaches about 23 fps.
        env["SIDETAB_FAKE_SCENARIO"] = "endlessvideo"
        engine_args = args.engine_arg
    engine = EngineProc(args.engine, label, env, engine_args, auto_pair=True)
    tele = None
    try:
        engine.wait_ready()
        tele = Telemetry(os.path.join(DATA_DIR, "telemetry.sock"))
        tele.start()
        adb("reverse", "tcp:7878", "tcp:7878")
        adb("shell", "settings", "put", "system", "peak_refresh_rate", "120.0")
        launch_app("view" if force_kind == "view" else "")
        if not engine.wait_connected():
            raise RuntimeError("tablet did not connect")
        time.sleep(1.2)
        # Pick the cursor layer if present, else the activity window layer.
        cursor_layers, window_layers = layer_names()
        layer = None
        kind = "view"
        rows = {}
        if force_kind == "view" and cursor_layers:
            raise RuntimeError("cursor layer present but view fallback was requested")
        if force_kind == "layer" and not cursor_layers:
            raise RuntimeError("cursor layer missing")
        if cursor_layers:
            kind = "layer"
            ordered = sorted(cursor_layers, key=lambda n: (0 if "[BBQ]" in n else 1, n))
            for candidate in ordered:
                probe_rows = sample_latency(candidate)
                if probe_rows:
                    layer = candidate
                    for d, a in probe_rows:
                        rows[d] = a
                    break
            if layer is None:
                layer = ordered[0]
        elif window_layers:
            for candidate in window_layers:
                probe_rows = sample_latency(candidate)
                if probe_rows:
                    layer = candidate
                    for d, a in probe_rows:
                        rows[d] = a
                    break
            if layer is None:
                layer = window_layers[0]
        videos = video_layers()
        presents = set()

        def poll_video():
            for name in videos:
                presents.update(a for _, a in sample_latency(name))

        next_video = 0.0
        trace = None
        dumped = False
        if args.diag:
            os.makedirs(args.diag, exist_ok=True)
            adb("shell", "dumpsys", "SurfaceFlinger", "--timestats", "-clear", "-enable")
        if args.perfetto:
            os.makedirs(args.perfetto, exist_ok=True)
            trace = start_trace(args.seconds)
        start_us = host_uptime_us()
        wall0 = time.monotonic()
        app_pid, app_ticks0 = app_cpu_ticks()
        host_cpu0 = host_cpu_seconds(engine.proc.pid)
        deadline = time.monotonic() + args.seconds
        while time.monotonic() < deadline:
            if layer and kind == "view" and not args.pacing_only:
                for d, a in sample_latency(layer):
                    rows[d] = a
            if args.diag and not dumped and time.monotonic() - wall0 > args.seconds / 2:
                with open(os.path.join(args.diag, label + ".sf"), "w") as f:
                    f.write(adb("shell", "dumpsys", "SurfaceFlinger"))
                dumped = True
            if time.monotonic() >= next_video:
                poll_video()
                next_video = time.monotonic() + 1.0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
        if layer and kind == "view" and not args.pacing_only:
            for d, a in sample_latency(layer):
                rows[d] = a
        end_us = host_uptime_us()
        poll_video()
        wall = time.monotonic() - wall0
        _, app_ticks1 = app_cpu_ticks()
        app_cpu = (app_ticks1 - app_ticks0) / 100.0 / wall * 100.0 if wall > 0 else 0.0
        engine_cpu = (host_cpu_seconds(engine.proc.pid) - host_cpu0) / wall * 100.0 if wall > 0 else 0.0
        if args.diag:
            with open(os.path.join(args.diag, label + ".timestats"), "w") as f:
                f.write(adb("shell", "dumpsys", "SurfaceFlinger", "--timestats", "-dump"))
            adb("shell", "dumpsys", "SurfaceFlinger", "--timestats", "-disable")
        if trace is not None:
            trace.wait(timeout=30)
            adb("pull", TRACE_ON_TABLET, os.path.join(args.perfetto, label + ".pftrace"), check=True)
        time.sleep(0.25)
        lines = tele.take()
        curps = [l for l in lines if l.get("t") == "curp" and start_us <= int(l.get("sampleUs", 0)) <= end_us]
        syncs = [l for l in lines if l.get("t") == "sync"]
        offset = clock_offset_us(syncs)
        sf = sorted(rows.items())
        apply_ms = []
        sample_us = []
        visible_ms = []
        sf_apply_ms = []
        if offset is not None:
            for c in curps:
                sample = int(c.get("sampleUs"))
                draw = int(c["tabDrawUs"])
                apply_ms.append((draw - offset - sample) / 1000.0)
                sample_us.append(sample)
                if kind == "layer":
                    continue
                start = draw * 1000
                chosen = None
                for desired_ns, actual_ns in sf:
                    if desired_ns >= start:
                        if desired_ns - start <= 60_000_000:
                            chosen = actual_ns
                        break
                if chosen is not None:
                    visible_ms.append((chosen / 1000.0 - offset - sample) / 1000.0)
                    sf_apply_ms.append((chosen / 1000.0 - draw) / 1000.0)
        intervals = []
        if offset is not None:
            intervals = pacing(presents, (start_us + offset) * 1000, (end_us + offset) * 1000)
        late = sum(1 for v in intervals if v > 25.0)
        if getattr(args, "records", None) is not None:
            args.records.append({
                "frame_ms": intervals,
                "action": "pointer", "label": label, "kind": kind, "rate": rate, "load": load,
                "n": len(curps), "expected": int(rate * args.seconds),
                "apply_ms": apply_ms, "sample_us": sample_us, "visible_ms": visible_ms, "sf_apply_ms": sf_apply_ms,
                "app_cpu": app_cpu, "engine_cpu": engine_cpu,
            })
        expected = int(rate * args.seconds)
        print("pointer label=%s kind=%s layer=%s rate=%d load=%s curp=%d/%d sync=%d offset=%s app_cpu=%.1f%% engine_cpu=%.1f%%" % (
            label, kind, layer, rate, load, len(curps), expected, len(syncs),
            ("%.1f" % offset) if offset is not None else "none", app_cpu, engine_cpu))
        print("  " + dist_line("video frame interval", intervals))
        print("  video frames=%d over 25 ms=%d" % (len(intervals), late))
        print("  " + dist_line("sample->apply", apply_ms))
        print("  " + dist_line("sample->SF present", visible_ms))
        print("  " + dist_line("apply->SF present", sf_apply_ms))
        if args.verbose:
            print("  layers cursor=%s window=%s" % (cursor_layers[:3], window_layers[:3]))
            log = adb("logcat", "-d", "-s", "Sidetab:I", "Sidetab:W")
            relevant = [l for l in log.splitlines() if "cursor layer" in l]
            if relevant:
                print("  cursor logs: %s" % (" | ".join(relevant[-8:])))
            if curps and sf:
                first = curps[0]
                print("  debug curp0 draw=%s sample=%s sf_n=%d sf_first=%s sf_last=%s" % (
                    first.get("tabDrawUs"), first.get("sampleUs"), len(sf), sf[0], sf[-1]))
            print("  debug sf=%s" % (sf[:3],))
    finally:
        if tele is not None:
            tele.close()
        engine.stop()


def touch_run(args, load, label):
    env = {"SIDETAB_INPUT_TRACE": "1"}
    if load == "idle":
        env["SIDETAB_FAKE_STATIC"] = "1"
    else:
        env["SIDETAB_FAKE_FULL_MOTION"] = "1"
    engine_args = args.engine_arg + ["--no-regions", "--no-dynamic-resolution"]
    engine = EngineProc(args.engine, label, env, engine_args, auto_pair=True)
    tele = None
    try:
        engine.wait_ready()
        tele = Telemetry(os.path.join(DATA_DIR, "telemetry.sock"))
        tele.start()
        adb("reverse", "tcp:7878", "tcp:7878")
        adb("shell", "settings", "put", "system", "peak_refresh_rate", "120.0")
        launch_app("touch")
        if not engine.wait_connected():
            raise RuntimeError("tablet did not connect")
        time.sleep(1.5)
        pre_lines = tele.take()
        adb("logcat", "-c")
        wall0 = time.monotonic()
        _, app_ticks0 = app_cpu_ticks()
        host_cpu0 = host_cpu_seconds(engine.proc.pid)
        swipes = 6
        for i in range(swipes):
            if '"state":"connected"' not in engine.text():
                raise RuntimeError("session is no longer the active connected computer")
            y = 400 + (i % 4) * 250
            adb("shell", "input", "touchscreen", "swipe", "500", str(y), "1900", str(y), "700")
            time.sleep(0.15)
        time.sleep(0.4)
        wall = time.monotonic() - wall0
        _, app_ticks1 = app_cpu_ticks()
        app_cpu = (app_ticks1 - app_ticks0) / 100.0 / wall * 100.0 if wall > 0 else 0.0
        engine_cpu = (host_cpu_seconds(engine.proc.pid) - host_cpu0) / wall * 100.0 if wall > 0 else 0.0
        host_lines = tele.take()
        log = "\n".join(l for l in adb("logcat", "-d").splitlines() if "SidetabTouch" in l)
        all_lines = pre_lines + host_lines
        syncs = [l for l in all_lines if l.get("t") == "sync"]
        traces = [l for l in all_lines if l.get("t") == "in"]
        offset = clock_offset_us(syncs)
        writes = []
        for line in log.splitlines():
            m = re.search(r"w t=(-?\d+) w0=(-?\d+) w1=(-?\d+) ph=(\d+) x=([0-9.eE+-]+) y=([0-9.eE+-]+)", line)
            if m:
                writes.append({
                    "t": int(m.group(1)), "w0": int(m.group(2)), "w1": int(m.group(3)),
                    "ph": int(m.group(4)), "x": float(m.group(5)), "y": float(m.group(6)),
                })
        writes.sort(key=lambda e: e["w0"])
        pointer_actions = []
        for t in traces:
            if t.get("a") == "mouse":
                pointer_actions.append((t, int(t.get("m", 0)), float(t.get("x", 0)), float(t.get("y", 0))))
        event_to_write = []
        event_to_write_start = []
        write_call = []
        write_to_rx = []
        rx_to_ap = []
        event_to_ap = []
        matched = 0
        used = set()
        down = False
        if offset is not None:
            for w in writes:
                ph = w["ph"]
                if ph == 0:
                    want_m = 2
                    down = True
                elif ph == 2:
                    want_m = 3
                    down = False
                else:
                    want_m = 1 if down else 0
                gx = 1920.0 + w["x"] * 1200.0
                gy = w["y"] * 800.0
                event_host = w["t"] / 1000.0 - offset
                best = None
                for index, (t, mcode, ax, ay) in enumerate(pointer_actions):
                    if index in used or mcode != want_m:
                        continue
                    if abs(ax - gx) + abs(ay - gy) >= 0.5:
                        continue
                    rx = int(t.get("rx", 0))
                    if rx < event_host - 20_000.0:
                        continue
                    score = rx - event_host
                    if best is None or score < best[0]:
                        best = (score, index, t)
                if best is None:
                    continue
                used.add(best[1])
                matched += 1
                t = best[2]
                rx = int(t.get("rx", 0))
                ap = int(t.get("ap", 0))
                w1_host = w["w1"] / 1000.0 - offset
                event_to_write_start.append((w["w0"] - w["t"]) / 1_000_000.0)
                event_to_write.append((w["w1"] - w["t"]) / 1_000_000.0)
                write_call.append((w["w1"] - w["w0"]) / 1_000_000.0)
                write_to_rx.append((rx - w1_host) / 1000.0)
                rx_to_ap.append((ap - rx) / 1000.0)
                event_to_ap.append((ap - event_host) / 1000.0)
        if getattr(args, "records", None) is not None:
            args.records.append({
                "action": "touch", "label": label, "load": load, "matched": matched,
                "tablet_writes": len(writes), "host_pointer": len(pointer_actions),
                "event_write_ms": event_to_write, "event_apply_ms": event_to_ap,
                "write_rx_ms": write_to_rx, "rx_ap_ms": rx_to_ap,
                "app_cpu": app_cpu, "engine_cpu": engine_cpu,
            })
        print("touch label=%s load=%s tablet_writes=%d host_pointer=%d matched=%d sync=%d offset=%s app_cpu=%.1f%% engine_cpu=%.1f%%" % (
            label, load, len(writes), len(pointer_actions), matched, len(syncs),
            ("%.1f" % offset) if offset is not None else "none", app_cpu, engine_cpu))
        print("  " + dist_line("event->write start", event_to_write_start))
        print("  " + dist_line("event->socket write", event_to_write))
        print("  " + dist_line("  write call", write_call))
        print("  " + dist_line("write->engine rx", write_to_rx))
        print("  " + dist_line("rx->recorder", rx_to_ap))
        print("  " + dist_line("event->recorder", event_to_ap))
        if args.verbose:
            print("  first writes=%s" % (writes[:2],))
            print("  first traces=%s" % (traces[:2],))
    finally:
        if tele is not None:
            tele.close()
        engine.stop()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--action", choices=["pointer", "touch"], required=True)
    ap.add_argument("--rate", type=int, default=120)
    ap.add_argument("--rates", default=None)
    ap.add_argument("--kind", choices=["auto", "layer", "view", "both"], default="auto")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument("--load", choices=["idle", "motion", "video"], default="idle")
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--label", default="ctl")
    ap.add_argument("--engine-arg", action="append", default=[])
    ap.add_argument("--pacing-only", action="store_true",
                    help="do not poll the View window, so View and layer cost the tablet alike")
    ap.add_argument("--diag", default=None,
                    help="directory for SurfaceFlinger timestats and a mid-run dump (perturbs the run)")
    ap.add_argument("--perfetto", default=None, help="directory for one Perfetto trace per run")
    ap.add_argument("--install-apk", default=None)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--raw", default=None, help="write raw latency samples as JSON")
    args = ap.parse_args()
    args.records = []
    if args.install_apk:
        out = adb("install", "-r", args.install_apk)
        print(out.strip().splitlines()[-1])
        adb("shell", "cmd", "package", "compile", "-m", "speed-profile", "-f",
            "com.andresmarpz.sidetab")
    require_unlocked()
    try:
        if args.action == "pointer":
            rates = [int(x) for x in args.rates.split(",")] if args.rates else [args.rate]
            for rate in rates:
                if args.kind == "both":
                    for round_index in range(args.rounds):
                        order = ["layer", "view"] if round_index % 2 == 0 else ["view", "layer"]
                        for kind in order:
                            pointer_run(args, rate, args.load, "%s-r%d-%s-%d" % (
                                args.label, round_index + 1, kind, rate), force_kind=kind)
                else:
                    pointer_run(args, rate, args.load, "%s-%d" % (args.label, rate), force_kind=args.kind)
        else:
            touch_run(args, args.load, args.label)
    finally:
        if args.raw:
            with open(args.raw, "w", encoding="utf-8") as f:
                json.dump(args.records, f)
        adb("reverse", "--remove", "tcp:7878")
        adb("shell", "am", "force-stop", "com.andresmarpz.sidetab")


if __name__ == "__main__":
    sys.exit(main())
