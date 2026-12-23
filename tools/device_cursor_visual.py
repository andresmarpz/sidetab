#!/usr/bin/env python3
"""Check the tablet-drawn pointer from screenshots, with a fake-source engine.

Needs the bench APK (test hooks). Hold both locks:
  lockf -k $TMPDIR/opencode/tablet.lock lockf -k $TMPDIR/opencode/quiet.lock \
    .venv/bin/python tools/device_cursor_visual.py --engine build/sidetab-engine \
    --apk android/app/build/outputs/apk/bench/app-bench.apk --out /tmp/cursor-visual

The test hook swaps in a red and then a blue square pointer, so each screenshot can be
checked for where the pointer is drawn, its size, and that it is drawn once.
"""
import argparse
import os
import sys
import time

from PIL import Image, ImageChops

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import device_control_bench as dcb  # noqa: E402

RED = ((255, 32, 32), 24, 2)    # color, shape size in stream px, hotspot
BLUE = ((32, 160, 255), 48, 6)
ACTIVITY = "com.andresmarpz.sidetab/.MainActivity"


def adb(*args):
    return dcb.adb(*args)


def screenshot(out_dir, name):
    path = os.path.join(out_dir, name + ".png")
    r = dcb.subprocess.run([dcb.ADB, "exec-out", "screencap", "-p"], capture_output=True)
    if r.returncode != 0 or not r.stdout.startswith(b"\x89PNG"):
        raise RuntimeError("screencap failed for " + name)
    with open(path, "wb") as f:
        f.write(r.stdout)
    return path


def color_box(path, color, tolerance=30, area=None):
    """Bounding box and pixel count of the pixels near `color`."""
    mask = None
    image = Image.open(path).convert("RGB")
    if area is not None:
        image = image.crop(tuple(int(v) for v in area))
    for band, want in zip(image.split(), color):
        near = band.point(lambda v, w=want: 255 if abs(v - w) <= tolerance else 0)
        mask = near if mask is None else ImageChops.multiply(mask, near)
    return mask.getbbox(), mask.histogram()[255]


class Screen:
    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.failures = []

    def check(self, name, shape, at, visible=True, scale=1.0):
        """`at` is the touched point. With visible=False the pointer must not be drawn there;
        only that spot is searched, so other screens may use the same color elsewhere."""
        color, size, hot = shape
        side = size * scale
        area = None
        if not visible:
            area = (at[0] - side, at[1] - side, at[0] + side, at[1] + side)
        box, count = color_box(screenshot(self.out_dir, name), color, area=area)
        if not visible:
            ok = count < 16
            want = "no pointer"
        else:
            left, top = at[0] - hot * scale, at[1] - hot * scale
            want = (round(left), round(top), round(left + side), round(top + side))
            ok = (box is not None
                  and all(abs(a - b) <= 3 for a, b in zip(box, want))
                  and abs(count - side * side) <= side * side * 0.1)
        print("%-18s %s box=%s pixels=%d want=%s" % (name, "PASS" if ok else "FAIL", box, count, want))
        if not ok:
            self.failures.append(name)


def require_connected(engine):
    if '"state":"connected"' not in engine.text():
        raise RuntimeError("not connected before injection")


def move_cursor(engine, point):
    require_connected(engine)
    x, y = (str(v) for v in point)
    adb("shell", "input", "touchscreen", "swipe", x, y, x, y, "25")
    time.sleep(0.3)


def extra(engine, *args):
    require_connected(engine)
    adb("shell", "am", "start", "-n", ACTIVITY, *args)
    time.sleep(0.5)


def blue_pointer(engine, point):
    move_cursor(engine, point)
    extra(engine, "--es", "testGesture", "shapes")
    time.sleep(2.0)


def start_engine(args):
    engine = dcb.EngineProc(
        args.engine, "visual", {"SIDETAB_FAKE_STATIC": "1"},
        ["--no-regions", "--no-dynamic-resolution"], auto_pair=True)
    engine.wait_ready()
    dcb.launch_app("")
    if not engine.wait_connected():
        raise RuntimeError("tablet did not connect")
    time.sleep(1.6)
    return engine


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--apk", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    dcb.require_unlocked()
    print(adb("install", "-r", args.apk).strip().splitlines()[-1])
    adb("shell", "cmd", "package", "compile", "-m", "speed-profile", "-f", "com.andresmarpz.sidetab")
    adb("reverse", "tcp:7878", "tcp:7878")
    screen = Screen(args.out)
    short, long = sorted(int(v) for v in adb("shell", "wm", "size").split()[-1].split("x"))
    center = (long // 2, short // 2)
    engine = None
    try:
        engine = start_engine(args)
        move_cursor(engine, center)
        screen.check("baseline", BLUE, center, visible=False)
        extra(engine, "--es", "testGesture", "shapes")
        screen.check("shape-red", RED, center)
        time.sleep(2.0)
        screen.check("shape-blue", BLUE, center)
        screen.check("shape-red-gone", RED, center, visible=False)

        corners = [(60, 60), (long - 100, 60), (60, short - 100), (long - 100, short - 100)]
        for i, point in enumerate(corners):
            move_cursor(engine, point)
            screen.check("corner-%d" % i, BLUE, point)
        move_cursor(engine, center)

        extra(engine, "--ez", "showStats", "true")
        screen.check("stats-on", BLUE, center)
        move_cursor(engine, (300, 150))
        screen.check("stats-over-text", BLUE, (300, 150))
        extra(engine, "--ez", "showStats", "true")
        move_cursor(engine, center)

        extra(engine, "--ez", "showHosts", "true")
        screen.check("hostlist", BLUE, center, visible=False)
        extra(engine, "--ez", "hideHosts", "true")
        screen.check("after-hostlist", BLUE, center)
        extra(engine, "--es", "testGesture", "switchOverlay")
        screen.check("switch-overlay", BLUE, center, visible=False)
        extra(engine, "--es", "testGesture", "hideSwitchOverlay")
        screen.check("after-switch", BLUE, center)

        try:
            adb("shell", "wm", "user-rotation", "lock", "3")
            time.sleep(1.2)
            move_cursor(engine, center)
            screen.check("rotated", BLUE, center)
        finally:
            adb("shell", "wm", "user-rotation", "free")
        time.sleep(1.0)
        move_cursor(engine, center)
        screen.check("after-rotation", BLUE, center)

        extra(engine, "--es", "testGesture", "halfStream")
        time.sleep(0.5)
        screen.check("half-stream", BLUE, center, scale=2.0)

        require_connected(engine)
        before = engine.text().count('"state":"connected"')
        adb("shell", "input", "keyevent", "KEYCODE_HOME")
        time.sleep(0.8)
        screen.check("home", BLUE, center, visible=False)
        adb("shell", "am", "start", "-n", ACTIVITY)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and engine.text().count('"state":"connected"') <= before:
            time.sleep(0.1)
        time.sleep(1.6)
        blue_pointer(engine, (1000, 700))
        screen.check("resumed", BLUE, (1000, 700))

        engine.stop()
        time.sleep(1.0)
        screen.check("disconnected", BLUE, (1000, 700), visible=False)
    finally:
        if engine is not None:
            engine.stop()
        adb("shell", "wm", "user-rotation", "free")
        adb("reverse", "--remove", "tcp:7878")
        adb("shell", "am", "force-stop", "com.andresmarpz.sidetab")
    print("screenshots in " + args.out)
    if screen.failures:
        print("FAIL: " + ", ".join(screen.failures))
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
