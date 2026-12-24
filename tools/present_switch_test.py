#!/usr/bin/env python3
"""Debug-only present-mode switch, flip, lifecycle, rotation and overlay measurements.

Auto mode switches by the app's own rule; the other modes force each switch.
Runs PresentTestActivity without a host engine. Every ready phase is screenshotted and checked
against FrontDupFrames via frontdup_test.compare. Switch mode also collects front switch
request->done times and teardown reset logs; overlay mode collects show/hide transaction commit
and front draw times.
"""

import argparse
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import frontdup_test as dup

PACKAGE = "com.andresmarpz.sidetab"
ACTIVITY = PACKAGE + "/.PresentTestActivity"
REMOTE_VIDEO = "/sdcard/Download/sidetab-present.mp4"
READY_RE = re.compile(r"PT ready step=(\d+) phase=([\w-]+) mode=([^\n]+)")
SWITCH_DONE_RE = re.compile(
    r"front switch done on=(\w+) mode=(\w+) renderBuffer=0x([0-9a-fA-F]+) dtUs=(\d+)")
OVERLAY_RE = re.compile(r"PT overlay (first-show|show|hide|move) commitUs=(\d+)")
DRAW_RE = re.compile(r"PT overlay drawUs=(\d+)")
TEARDOWN_RE = re.compile(r"front (teardown|setup) reset applied=(\w+) renderBuffer=0x([0-9a-fA-F]+) autoRefresh=([^\s]+)")


def adb(serial, *args, capture=False):
    cmd = ["adb"] + (["-s", serial] if serial else []) + list(args)
    if capture:
        return subprocess.run(cmd, check=True, stdout=subprocess.PIPE).stdout
    return subprocess.run(cmd, check=True)


def screencap(serial, path):
    """Screenshot plus the system windows drawn above the app at that moment."""
    with open(path, "wb") as handle:
        subprocess.run(["adb"] + (["-s", serial] if serial else []) + ["exec-out", "screencap", "-p"],
                       check=True, stdout=handle)
    return system_overlay_rects(serial)


def wake(serial):
    try:
        adb(serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
        adb(serial, "shell", "wm", "dismiss-keyguard")
    except Exception:
        pass


LAYER_RE = re.compile(r"layer: \d+ name: (.*?)\s+z: \S+\s+composition: (\S+)")


def composition(serial, path):
    """HWC composition type of every visible layer."""
    out = adb(serial, "shell", "dumpsys", "SurfaceFlinger", capture=True).decode(errors="replace")
    with open(path, "w") as handle:
        handle.write(out)
    return [(name[-60:], kind) for name, kind in LAYER_RE.findall(out)]


def start_recording(serial):
    cmd = ["adb"] + (["-s", serial] if serial else []) + [
        "shell", "screenrecord", "--bit-rate", "20000000", "--time-limit", "120", REMOTE_VIDEO]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_recording(serial, proc, path):
    adb(serial, "shell", "pkill", "-INT", "screenrecord")
    proc.wait(timeout=20)
    adb(serial, "pull", REMOTE_VIDEO, path, capture=True)
    adb(serial, "shell", "rm", "-f", REMOTE_VIDEO)


def frame_states(path, screen_w=2400, screen_h=1600):
    """One state per recorded frame: the number of written blocks, "torn" or "other"."""
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=width,height",
         "-of", "csv=p=0", path], check=True, stdout=subprocess.PIPE, text=True).stdout.split(",")
    width, height = int(probe[0]), int(probe[1])
    # screenrecord scales the screen into its frame and letterboxes it.
    scale = min(width / screen_w, height / screen_h)
    left, top = (width - screen_w * scale) / 2, (height - screen_h * scale) / 2
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "fatal", "-i", path, "-fps_mode", "passthrough", "-f", "rawvideo",
         "-pix_fmt", "gray", "-"], stdout=subprocess.PIPE)
    states = []
    background = None
    while True:
        frame = proc.stdout.read(width * height)
        if len(frame) < width * height:
            break

        def at(x, y):
            return frame[int(top + y * scale) * width + int(left + x * scale)]

        probes = [at(screen_w // 4, screen_h // 4), at(screen_w // 2, screen_h // 2),
                  at(3 * screen_w // 4, 3 * screen_h // 4)]
        written = []
        for step in range(1, 13):
            bx, by, _, _ = dup.block_rect(step, screen_w, screen_h)
            bright = [at(bx + x + w / 2, by + y + h / 2) > 110 for x, y, w, h in dup.bars(step)]
            written.append(all(bright) if all(bright) or not any(bright) else "torn")
        if background is None and all(25 <= p <= 50 for p in probes) and not any(written):
            background = probes[0]
        if background is None or not all(abs(p - background) <= 6 for p in probes):
            states.append("other")
        elif "torn" in written or written != sorted(written, reverse=True):
            states.append("torn")
        else:
            states.append(sum(written))
    proc.wait()
    return states


def old_pictures(states, times):
    """Short drops to an older picture: (time, picture before, older picture shown, seconds)."""
    drops = []
    latest = None
    i = 0
    while i < len(states):
        state = states[i]
        if not isinstance(state, int):
            i += 1
            continue
        j = i
        while j < len(states) and states[j] == state:
            j += 1
        held = (times[j] if j < len(times) else times[-1]) - times[i]
        if latest is not None and state < latest and held < 0.1:
            drops.append((round(times[i], 3), latest, state, round(held, 3)))
        else:
            latest = state
        i = j
    return drops


def frame_times(path):
    out = subprocess.run(
        ["ffprobe", "-v", "fatal", "-select_streams", "v", "-show_entries", "frame=pts_time", "-of",
         "csv=p=0", path], check=True, stdout=subprocess.PIPE, text=True).stdout.split()
    return [float(value.strip(",")) for value in out]


def run_flip(serial, out_dir, idle_ms=0):
    mode_dir = os.path.join(out_dir, "flip")
    os.makedirs(mode_dir, exist_ok=True)
    p, q = log_lines(serial, os.path.join(mode_dir, "logcat.txt"))
    wake(serial)
    recording = start_recording(serial)
    time.sleep(1.0)
    adb(serial, "shell", "am", "start", "-S", "-n", ACTIVITY, "--es", "mode", "flip",
        "--ei", "idleMs", str(idle_ms))
    deadline = time.time() + 120.0
    switches = []
    shots = []
    timeouts = 0
    done = False
    while time.time() < deadline:
        try:
            line = q.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            break
        m = SWITCH_DONE_RE.search(line)
        if m:
            switches.append((m.group(1), int(m.group(4))))
        m = READY_RE.search(line)
        if m:
            path = os.path.join(mode_dir, m.group(2) + ".png")
            rects = screencap(serial, path)
            shots.append((int(m.group(1)), m.group(2), m.group(3), path, rects))
        if "PT timeout" in line:
            timeouts += 1
        if "PT done" in line:
            done = True
            break
    stop_logcat(p)
    video = os.path.join(mode_dir, "flip.mp4")
    stop_recording(serial, recording, video)
    states = frame_states(video)
    drops = old_pictures(states, frame_times(video))
    # Odd pictures are drawn in queue mode and then switched to front, even ones the reverse.
    to_front = [d for d in drops if d[1] % 2 == 1]
    to_queue = [d for d in drops if d[1] % 2 == 0]
    on = sorted(dt for target, dt in switches if target == "true")
    off = sorted(dt for target, dt in switches if target == "false")
    _, results = check_images(shots) if shots else (None, [])
    final_ok = bool(results) and not any(r[3] for r in results)
    print(judge_recording(states))
    print("flip done=%s final_picture_ok=%s timeouts=%d switches_on=%d switches_off=%d" % (
        done, final_ok, timeouts, len(on), len(off)))
    print("  old picture on queue->front: %d of %d %s" % (len(to_front), len(on), to_front))
    print("  old picture on front->queue: %d of %d %s" % (len(to_queue), len(off), to_queue))
    for label, values in (("on", on), ("off", off)):
        if values:
            print("  switch %s dt_us median=%d max=%d" % (label, values[len(values) // 2], values[-1]))
    return 0 if done and final_ok and not drops else 1


def judge_recording(states):
    """Old, missing and blank pictures between the first and the last picture of the test."""
    good = [i for i, s in enumerate(states) if s != "other"]
    if not good:
        return "recording frames=%d no test picture" % len(states)
    inside = states[good[0]:good[-1] + 1]
    runs = []
    for state in inside:
        if runs and runs[-1][0] == state:
            runs[-1][1] += 1
        else:
            runs.append([state, 1])
    return "recording frames=%d in_test=%d runs=%s" % (
        len(states), len(inside), " ".join("%s*%d" % (s, n) for s, n in runs))


def log_lines(serial, path=None):
    try:
        adb(serial, "logcat", "-c")
    except Exception:
        pass
    p = subprocess.Popen(
        ["adb"] + (["-s", serial] if serial else []) +
        ["logcat", "-v", "brief", "-s", "SidetabPresentTest:I", "Sidetab:I", "AndroidRuntime:E"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    q = queue.Queue()
    out = open(path, "w") if path else None

    def reader():
        for line in p.stdout:
            if out:
                out.write(line)
                out.flush()
            q.put(line)
        if out:
            out.close()
        q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    return p, q


def stop_logcat(p):
    try:
        p.terminate()
        p.wait(timeout=2)
    except Exception:
        pass


def system_overlay_rects(serial):
    """Frames of system windows drawn above the app that are not part of the picture."""
    try:
        out = adb(serial, "shell", "dumpsys", "window", "windows", capture=True).decode(errors="replace")
    except Exception:
        return []
    rects = []
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if "TctStylusWindow}:" not in line:
            continue
        x = y = w = h = None
        for row in lines[i:i + 16]:
            m = re.search(r"mAttrs=\{\((-?\d+),(-?\d+)\)", row)
            if m:
                x, y = int(m.group(1)), int(m.group(2))
            m = re.search(r"Requested w=(\d+) h=(\d+)", row)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
        if None not in (x, y, w, h):
            rects.append((x - 2, y - 2, x + w + 2, y + h + 2))
    return rects


def mask_overlays(pixels, width, height, rects):
    out = bytearray(pixels)
    fill = bytes(dup.BACKGROUND)
    for x0, y0, x1, y1 in rects:
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(width, x1), min(height, y1)
        if x1 <= x0 or y1 <= y0:
            continue
        row = fill * (x1 - x0)
        for y in range(y0, y1):
            out[(y * width + x0) * 3:(y * width + x1) * 3] = row
    return bytes(out)


def check_images(shots, allow_180=False):
    images = {}
    for step, phase, mode_name, path, mask_rects in shots:
        with open(path, "rb") as handle:
            pixels, width, height = dup.decode_png(handle.read())
            if mask_rects:
                pixels = mask_overlays(pixels, width, height, mask_rects)
            images[(step, phase)] = (pixels, width, height, mode_name)
    # Rotation: the screenshot may be quarter-turned or, for a 180 flip, half-turned.
    sample = next(iter(images.values()))
    rotations = [None]
    if sample[1] < sample[2]:
        rotations = [None, dup.rotate_cw, dup.rotate_ccw]
    if allow_180:
        rotations += ["180"]
    chosen = None
    for rot in rotations:
        failures = 0
        for (step, phase), (pixels, width, height, mode_name) in images.items():
            if rot == "180":
                r1 = dup.rotate_cw(dup.rotate_cw(pixels, width, height)[0], height, width)
                p2, w2, h2 = r1[0], r1[1], r1[2]
            elif rot is not None:
                p2, w2, h2 = rot(pixels, width, height)
            else:
                p2, w2, h2 = pixels, width, height
            if dup.compare(p2, w2, h2, step):
                failures += 1
        if failures == 0:
            chosen = rot
            break
    label = "none" if chosen is None else (chosen if isinstance(chosen, str) else chosen.__name__)
    out = []
    for (step, phase), (pixels, width, height, mode_name) in sorted(images.items()):
        if chosen == "180":
            p2, w2, h2 = dup.rotate_cw(dup.rotate_cw(pixels, width, height)[0], height, width)
            problems = dup.compare(p2[0] if isinstance(p2, tuple) else p2, w2, h2, step)
        elif chosen is not None:
            p2, w2, h2 = chosen(pixels, width, height)
            problems = dup.compare(p2, w2, h2, step)
        else:
            problems = dup.compare(pixels, width, height, step)
        out.append((phase, step, mode_name, problems[:4]))
    return label, out


def run_switch(serial, out_dir, mode="switch"):
    mode_dir = os.path.join(out_dir, mode)
    os.makedirs(mode_dir, exist_ok=True)
    p, q = log_lines(serial, os.path.join(mode_dir, "logcat.txt"))
    wake(serial)
    recording = start_recording(serial)
    time.sleep(1.0)
    adb(serial, "shell", "am", "start", "-S", "-n", ACTIVITY, "--es", "mode", mode)
    deadline = time.time() + 60.0
    shots = []
    switches = []
    resets = []
    done = False
    while time.time() < deadline:
        try:
            line = q.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            break
        m = READY_RE.search(line)
        if m:
            step, phase, mode_name = int(m.group(1)), m.group(2), m.group(3)
            path = os.path.join(mode_dir, phase + ".png")
            rects = screencap(serial, path)
            shots.append((step, phase, mode_name, path, rects))
        m = SWITCH_DONE_RE.search(line)
        if m:
            switches.append((m.group(1), int(m.group(4))))
        m = TEARDOWN_RE.search(line)
        if m:
            resets.append(m.group(1, 2, 3, 4))
        if "PT done" in line:
            done = True
            break
    stop_logcat(p)
    video = os.path.join(mode_dir, mode + ".mp4")
    stop_recording(serial, recording, video)
    states = frame_states(video)
    print(judge_recording(states))
    drops = old_pictures(states, frame_times(video))
    print("old pictures (time, before, shown, seconds): %s" % drops)
    if not shots:
        print("switch done=%s shots=0 (no ready lines)" % done)
        return 1
    label, results = check_images(shots)
    failures = [r for r in results if r[3]]
    print("switch done=%s rotation=%s shots=%d failures=%d masked=%s" % (done, label, len(shots), len(failures), shots[0][4]))
    for phase, step, mode_name, problems in results:
        print("  %s step=%d mode=%s %s" % (phase, step, mode_name, "FAIL %r" % (problems,) if problems else "PASS"))
    for target in ("true", "false"):
        times = [dt for on, dt in switches if on == target]
        print("  switch on=%s n=%d dt_us=%s" % (target, len(times), times))
    for kind, applied, buf, auto in resets:
        print("  reset %s applied=%s buffer=0x%s autoRefresh=%s" % (kind, applied, buf, auto))
    # The switching rule itself: small updates end in front, a full-canvas one ends in queue.
    wrong = [phase for phase, _, mode_name, _ in results
             if mode == "auto" and not mode_name.startswith("front" if "front" in phase else "queue")]
    if wrong:
        print("  wrong present mode: %s" % wrong)
    return 0 if done and not failures and not wrong and not drops else 1


def run_lifecycle(serial, out_dir):
    mode_dir = os.path.join(out_dir, "lifecycle")
    os.makedirs(mode_dir, exist_ok=True)
    p, q = log_lines(serial, os.path.join(mode_dir, "logcat.txt"))
    wake(serial)
    adb(serial, "shell", "am", "start", "-S", "-n", ACTIVITY, "--es", "mode", "lifecycle")
    deadline = time.time() + 30.0
    shots = []
    resets = []
    layers = []
    phase_started = False
    done = False
    while time.time() < deadline:
        try:
            line = q.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            break
        m = READY_RE.search(line)
        if m:
            step, phase, mode_name = int(m.group(1)), m.group(2), m.group(3)
            path = os.path.join(mode_dir, phase + ".png")
            rects = screencap(serial, path)
            shots.append((step, phase, mode_name, path, rects))
            if phase == "lifecycle-start" and not phase_started:
                phase_started = True
                layers = composition(serial, os.path.join(mode_dir, "surfaceflinger.txt"))
                time.sleep(0.2)
                adb(serial, "shell", "input", "keyevent", "KEYCODE_HOME")
                time.sleep(1.0)
                wake(serial)
                adb(serial, "shell", "am", "start", "-n", ACTIVITY)
        m = TEARDOWN_RE.search(line)
        if m:
            resets.append(m.group(1, 2, 3, 4))
        if "PT done" in line:
            done = True
            break
    stop_logcat(p)
    if not shots:
        print("lifecycle done=%s shots=0 (no ready lines)" % done)
        return 1
    label, results = check_images(shots)
    failures = [r for r in results if r[3]]
    print("lifecycle done=%s rotation=%s shots=%d failures=%d masked=%s" % (done, label, len(shots), len(failures), shots[0][4]))
    for phase, step, mode_name, problems in results:
        print("  %s step=%d mode=%s %s" % (phase, step, mode_name, "FAIL %r" % (problems,) if problems else "PASS"))
    for kind, applied, buf, auto in resets:
        print("  reset %s applied=%s buffer=0x%s autoRefresh=%s" % (kind, applied, buf, auto))
    print("  composition with front active: %s" % layers)
    return 0 if done and not failures else 1


def run_rotation(serial, out_dir):
    mode_dir = os.path.join(out_dir, "rotation")
    os.makedirs(mode_dir, exist_ok=True)
    acc_before = adb(serial, "shell", "settings", "get", "system", "accelerometer_rotation", capture=True).decode().strip()
    rot_before = adb(serial, "shell", "settings", "get", "system", "user_rotation", capture=True).decode().strip()
    p, q = log_lines(serial, os.path.join(mode_dir, "logcat.txt"))
    wake(serial)
    adb(serial, "shell", "am", "start", "-S", "-n", ACTIVITY, "--es", "mode", "rotation")
    deadline = time.time() + 35.0
    shots = []
    rotated = False
    while time.time() < deadline:
        try:
            line = q.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            break
        m = READY_RE.search(line)
        if m:
            step, phase, mode_name = int(m.group(1)), m.group(2), m.group(3)
            path = os.path.join(mode_dir, phase + ".png")
            rects = screencap(serial, path)
            shots.append((step, phase, mode_name, path, rects))
            if phase == "rotation-start" and not rotated:
                rotated = True
                target = "3" if rot_before != "3" else "1"
                adb(serial, "shell", "settings", "put", "system", "accelerometer_rotation", "0")
                adb(serial, "shell", "settings", "put", "system", "user_rotation", target)
            elif phase == "rotation-changed":
                break
    stop_logcat(p)
    try:
        adb(serial, "shell", "settings", "put", "system", "accelerometer_rotation", acc_before or "1")
        adb(serial, "shell", "settings", "put", "system", "user_rotation", rot_before or "0")
        adb(serial, "shell", "am", "force-stop", PACKAGE)
    except Exception:
        pass
    if not shots:
        print("rotation shots=0 (no ready lines)")
        return 1
    label, results = check_images(shots, allow_180=True)
    failures = [r for r in results if r[3]]
    print("rotation done=%s rotation=%s shots=%d failures=%d masked=%s" % (
        len(shots) >= 2, label, len(shots), len(failures), sorted({tuple(s[4]) for s in shots})))
    for phase, step, mode_name, problems in results:
        print("  %s step=%d mode=%s %s" % (phase, step, mode_name, "FAIL %r" % (problems,) if problems else "PASS"))
    return 0 if len(shots) >= 2 and not failures else 1


def run_overlay(serial, out_dir):
    mode_dir = os.path.join(out_dir, "overlay")
    os.makedirs(mode_dir, exist_ok=True)
    p, q = log_lines(serial, os.path.join(mode_dir, "logcat.txt"))
    wake(serial)
    adb(serial, "shell", "am", "start", "-S", "-n", ACTIVITY, "--es", "mode", "overlay")
    deadline = time.time() + 40.0
    times = {}
    setup = []
    layers = []
    shot = None
    done = False
    while time.time() < deadline:
        try:
            line = q.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            break
        m = OVERLAY_RE.search(line)
        if m:
            times.setdefault(m.group(1), []).append(int(m.group(2)))
        m = DRAW_RE.search(line)
        if m:
            times.setdefault("draw", []).append(int(m.group(1)))
        if "PT overlay front applied" in line or "PT overlay unavailable" in line:
            setup.append(line.split("): ", 1)[-1].strip())
        if "PT ready overlay-shown" in line and shot is None:
            shot = os.path.join(mode_dir, "overlay.png")
            screencap(serial, shot)
            layers = composition(serial, os.path.join(mode_dir, "surfaceflinger.txt"))
        if "PT done" in line:
            done = True
            break
    stop_logcat(p)
    center = None
    if shot and os.path.exists(shot):
        pixels, width, height = dup.decode_png(open(shot, "rb").read())
        at = (height // 2 * width + width // 2) * 3
        center = tuple(pixels[at:at + 3])
    # The overlay is a red square at screen center while the first screenshot is taken.
    ok = done and center is not None and center[0] > 150 and center[1] < 120
    print("overlay done=%s center=%s setup=%s" % (done, center, setup))
    for label, values in times.items():
        ordered = sorted(values)
        print("  overlay %s n=%d median_us=%d max_us=%d" % (label, len(ordered), ordered[len(ordered) // 2], ordered[-1]))
    print("  composition with overlay shown: %s" % layers)
    return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial", default=None)
    parser.add_argument("--mode", default="switch",
                        help="switch, auto, flip, lifecycle, rotation, overlay or all")
    parser.add_argument("--out", default=None)
    parser.add_argument("--idle-ms", type=int, default=0,
                        help="flip mode: idle time before each switch")
    args = parser.parse_args()
    out = args.out or tempfile.mkdtemp(prefix="sidetab-present-test-")
    os.makedirs(out, exist_ok=True)
    modes = ["switch", "lifecycle", "rotation", "overlay"] if args.mode == "all" else [args.mode]
    funcs = {
        "switch": run_switch,
        "auto": lambda serial, out_dir: run_switch(serial, out_dir, "auto"),
        "flip": lambda serial, out_dir: run_flip(serial, out_dir, args.idle_ms),
        "lifecycle": run_lifecycle,
        "rotation": run_rotation,
        "overlay": run_overlay,
    }
    rc = 0
    for mode in modes:
        rc |= funcs[mode](args.serial, out)
    print("out:", out)
    return rc


if __name__ == "__main__":
    sys.exit(main())
