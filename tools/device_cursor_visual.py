#!/usr/bin/env python3
"""Capture tablet screenshots for the cursor layer visual checks.

Hold both locks:
  lockf -k $TMPDIR/opencode/tablet.lock lockf -k $TMPDIR/opencode/quiet.lock \
    .venv/bin/python tools/device_cursor_visual.py --engine build/sidetab-engine \
    --apk build/sidetab-release.apk --out /tmp/cursor-visual
"""
import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import device_control_bench as dcb  # noqa: E402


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


def connected_count(engine):
    return engine.text().count('"state":"connected"')


def inject(engine, *args):
    if '"state":"connected"' not in engine.text():
        raise RuntimeError("not connected before injection")
    return adb("shell", *args)


def move_cursor(engine, x, y):
    inject(engine, "input", "touchscreen", "swipe", str(x), str(y), str(x), str(y), "25")
    time.sleep(0.25)


def test_gesture(engine, name):
    if '"state":"connected"' not in engine.text():
        raise RuntimeError("not connected before test gesture")
    adb(
        "shell", "am", "start", "-n", "com.andresmarpz.sidetab/.MainActivity",
        "--es", "trace", "touch,sf", "--es", "testGesture", name,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--apk", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--scale", default=None)
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    out = adb("install", "-r", args.apk)
    print(out.strip().splitlines()[-1])
    adb("shell", "cmd", "package", "compile", "-m", "speed-profile", "-f", "com.andresmarpz.sidetab")
    adb("reverse", "tcp:7878", "tcp:7878")
    dcb.require_unlocked()
    engine = dcb.EngineProc(args.engine, "visual", {"SIDETAB_FAKE_STATIC": "1"}, ["--no-regions", "--no-dynamic-resolution"] + (["--scale", args.scale] if args.scale else []), auto_pair=True)
    try:
        engine.wait_ready()
        dcb.launch_app("touch,sf")
        if not engine.wait_connected():
            raise RuntimeError("tablet did not connect")
        time.sleep(1.6)
        for i, (x, y) in enumerate([(60, 60), (2300, 60), (60, 1500), (2300, 1500)]):
            move_cursor(engine, x, y)
            screenshot(args.out, "corner-%d-%d-%d" % (i, x, y))
        move_cursor(engine, 1200, 800)
        screenshot(args.out, "center.png")
        test_gesture(engine, "hostlist")
        time.sleep(0.5)
        screenshot(args.out, "hostlist.png")
        test_gesture(engine, "hidehosts")
        time.sleep(0.3)
        screenshot(args.out, "after-hostlist.png")
        test_gesture(engine, "stats")
        time.sleep(0.4)
        screenshot(args.out, "stats.png")
        test_gesture(engine, "stats")
        time.sleep(0.3)
        screenshot(args.out, "after-stats.png")
        test_gesture(engine, "switchoverlay")
        time.sleep(0.4)
        screenshot(args.out, "switchoverlay.png")
        test_gesture(engine, "hideswitch")
        time.sleep(0.3)
        screenshot(args.out, "after-switch.png")

        try:
            adb("shell", "wm", "user-rotation", "lock", "3")
            time.sleep(1.0)
            move_cursor(engine, 1200, 800)
            screenshot(args.out, "rotated.png")
        finally:
            adb("shell", "wm", "user-rotation", "free")
        time.sleep(0.7)
        move_cursor(engine, 1200, 800)
        screenshot(args.out, "after-rotation.png")

        # Pause and resume: home, then relaunch and wait for the new connection.
        before = connected_count(engine)
        inject(engine, "input", "keyevent", "KEYCODE_HOME")
        time.sleep(0.7)
        screenshot(args.out, "home.png")
        adb("shell", "am", "start", "-n", "com.andresmarpz.sidetab/.MainActivity", "--es", "trace", "touch,sf")
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and connected_count(engine) <= before:
            time.sleep(0.1)
        time.sleep(1.4)
        move_cursor(engine, 1000, 700)
        screenshot(args.out, "resumed.png")

        # Shape change at a fixed point: small red square, then large blue square 1.2 s later.
        move_cursor(engine, 1200, 800)
        test_gesture(engine, "shapes")
        for i in range(8):
            time.sleep(0.18)
            screenshot(args.out, "shape-%02d.png" % i)

        # Disconnect removes the pointer.
        engine.stop()
        time.sleep(0.8)
        screenshot(args.out, "disconnected.png")

        # Second resolution: --scale 1 changes the stream size and the cursor pixel scale.
        engine = dcb.EngineProc(args.engine, "visual-scale1", {"SIDETAB_FAKE_STATIC": "1"}, ["--no-regions", "--no-dynamic-resolution", "--scale", "1"], auto_pair=True)
        engine.wait_ready()
        dcb.launch_app("touch,sf")
        if not engine.wait_connected():
            raise RuntimeError("tablet did not connect at scale 1")
        time.sleep(1.6)
        move_cursor(engine, 1200, 800)
        screenshot(args.out, "scale1-center.png")
        move_cursor(engine, 60, 60)
        screenshot(args.out, "scale1-corner.png")
        engine.stop()
    finally:
        try:
            engine.stop()
        except Exception:
            pass
        adb("shell", "wm", "user-rotation", "free")
        adb("reverse", "--remove", "tcp:7878")
        adb("shell", "am", "force-stop", "com.andresmarpz.sidetab")
    print("screenshots in " + args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
