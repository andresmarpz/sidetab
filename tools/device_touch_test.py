#!/usr/bin/env python3
"""Touch input correctness test on the real tablet with the fake-source engine.

Needs the bench APK (test hooks). Hold both locks for the whole run:
  lockf -k $TMPDIR/opencode/tablet.lock lockf -k $TMPDIR/opencode/quiet.lock \
    .venv/bin/python tools/device_touch_test.py --engine build/sidetab-engine \
    --apk android/app/build/outputs/apk/bench/app-bench.apk \
    --release-apk android/app/build/outputs/apk/release/app-release.apk --rounds 10

Each round checks swipe, fast taps, long press, two-finger scroll and a swipe while
the engine is SIGSTOPped for 3 s, once with a static picture and once with full-motion
video. Checks: no disconnect, no NetworkOnMainThread/FATAL, every pointer down has an
up and no button is left held, host positions match the tablet's written positions
within 1 px, event counts match, and the touch trace exists after the network resumes.
While the engine reads normally, every sample the app queued must also be written (no merge).
--release-apk then installs the release build and checks that it ignores the test hooks.
"""
import argparse
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import device_control_bench as dcb  # noqa: E402


def adb(*args):
    return dcb.adb(*args)


def connected_state(engine):
    return '"state":"connected"' in engine.text()


def inject(engine, *args):
    if not connected_state(engine):
        raise RuntimeError("session is not the active connected computer before injection")
    out = adb("shell", *args)
    if out is None:
        raise RuntimeError("adb injection failed")
    return out


def app_bad_lines(text):
    bad = []
    for line in text.splitlines():
        if re.search(r"NetworkOnMainThreadException|FATAL EXCEPTION|ANR in com\.andresmarpz\.sidetab", line):
            bad.append(line.strip())
    return bad


def parse_tablet_log(log_text):
    pointer = []
    scroll = []
    right = []
    for line in log_text.splitlines():
        if "SidetabTouch" not in line or " w " not in line:
            continue
        m = re.search(r"w t=(-?\d+) w0=(-?\d+) w1=(-?\d+) ph=(\d+) x=([0-9.eE+-]+) y=([0-9.eE+-]+)", line)
        if m:
            pointer.append({
                "t": int(m.group(1)), "w0": int(m.group(2)), "w1": int(m.group(3)),
                "ph": int(m.group(4)), "x": float(m.group(5)), "y": float(m.group(6)),
            })
            continue
        m = re.search(r"w t=(-?\d+) w0=(-?\d+) w1=(-?\d+) dx=([0-9.eE+-]+) dy=([0-9.eE+-]+)", line)
        if m:
            scroll.append({
                "t": int(m.group(1)), "w0": int(m.group(2)), "w1": int(m.group(3)),
                "dx": float(m.group(4)), "dy": float(m.group(5)),
            })
            continue
        m = re.search(r"w t=(-?\d+) w0=(-?\d+) w1=(-?\d+) x=([0-9.eE+-]+) y=([0-9.eE+-]+)", line)
        if m:
            right.append({
                "t": int(m.group(1)), "w0": int(m.group(2)), "w1": int(m.group(3)),
                "x": float(m.group(4)), "y": float(m.group(5)),
            })
    return pointer, scroll, right


def tablet_ui_processed(log_text):
    return any("SidetabTouch" in line and " p t=" in line for line in log_text.splitlines())


def host_display_bounds(engine):
    text = engine.text()
    bounds = None
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("event") == "display":
            bounds = (float(obj.get("x", 0)), float(obj.get("y", 0)),
                      float(obj.get("widthPt", 0)), float(obj.get("heightPt", 0)))
    if not bounds or bounds[2] <= 0 or bounds[3] <= 0:
        # The standard fake display when no display event is logged.
        bounds = (1920.0, 0.0, 1200.0, 800.0)
    return bounds


def host_traces(lines):
    mouse = []
    scroll = []
    for t in lines:
        if t.get("t") != "in":
            continue
        if t.get("a") == "mouse":
            mouse.append(t)
        elif t.get("a") == "scroll":
            scroll.append(t)
    return mouse, scroll


def validate_segment(name, tablet_log, host_lines, bounds, check_scroll=False):
    errors = []
    tx, ty, tw, th = bounds
    w_pointer, w_scroll, w_right = parse_tablet_log(tablet_log)
    w_pointer.sort(key=lambda e: e["w0"])
    w_scroll.sort(key=lambda e: e["w0"])
    w_right.sort(key=lambda e: e["w0"])
    host_mouse, host_scroll = host_traces(host_lines)

    if not w_pointer and not w_scroll and not w_right:
        errors.append("%s: no SidetabTouch write trace lines" % name)
        return errors, {}
    if not host_mouse and not host_scroll:
        errors.append("%s: no host input trace lines" % name)
        return errors, {}

    # Every written pointer action maps to one host mouse action; a right click maps to
    # the right down and right up pair. Check count, phase mapping and position within 1 px.
    expected = []
    pointer_down = False
    for e in w_pointer:
        if e["ph"] == 0:
            m = 2
            pointer_down = True
        elif e["ph"] == 2:
            m = 3
            pointer_down = False
        else:
            m = 1 if pointer_down else 0
        expected.append((m, e["x"], e["y"], "pointer"))
    for e in w_right:
        expected.append((4, e["x"], e["y"], "right"))
        expected.append((5, e["x"], e["y"], "right"))
    if len(expected) != len(host_mouse):
        errors.append("%s: host mouse actions %d != tablet writes %d (pointer=%d right=%d)" % (
            name, len(host_mouse), len(expected), len(w_pointer), len(w_right)))
    else:
        for index, ((m, nx, ny, _kind), trace) in enumerate(zip(expected, host_mouse)):
            if int(trace.get("m", -1)) != m:
                errors.append("%s: action %d host m=%s expected %d" % (name, index, trace.get("m"), m))
                break
            gx = tx + nx * tw
            gy = ty + ny * th
            dx = abs(float(trace.get("x", 0.0)) - gx)
            dy = abs(float(trace.get("y", 0.0)) - gy)
            if dx > 1.0 or dy > 1.0:
                errors.append("%s: action %d position off by %.2f, %.2f px (host %.2f,%.2f expected %.2f,%.2f)" % (
                    name, index, dx, dy, float(trace.get("x", 0)), float(trace.get("y", 0)), gx, gy))
                break

    # Button state: every down has an up, no double down and nothing left held.
    left_down = False
    right_down = False
    downs = ups = right_downs = right_ups = 0
    for trace in host_mouse:
        m = int(trace.get("m", -1))
        if m == 2:
            downs += 1
            if left_down:
                errors.append("%s: double left down" % name)
            left_down = True
        elif m == 3:
            ups += 1
            if not left_down:
                errors.append("%s: left up without down" % name)
            left_down = False
        elif m == 4:
            right_downs += 1
            if right_down:
                errors.append("%s: double right down" % name)
            right_down = True
        elif m == 5:
            right_ups += 1
            if not right_down:
                errors.append("%s: right up without down" % name)
            right_down = False
    if left_down:
        errors.append("%s: left button left held (stuck down)" % name)
    if right_down:
        errors.append("%s: right button left held (stuck down)" % name)
    if right_downs != right_ups:
        errors.append("%s: right clicks down=%d up=%d" % (name, right_downs, right_ups))

    if w_scroll:
        host_dx = sum(float(t.get("dx", 0.0)) for t in host_scroll)
        host_dy = sum(float(t.get("dy", 0.0)) for t in host_scroll)
        tab_dx = sum(e["dx"] for e in w_scroll)
        tab_dy = sum(e["dy"] for e in w_scroll)
        # The fake display is half the video height (bounds height 800 / video 1600).
        scale = th / 1600.0
        want_dx = tab_dx * scale
        want_dy = tab_dy * scale
        if abs(host_dx - want_dx) > 2.0 or abs(host_dy - want_dy) > 2.0:
            errors.append("%s: scroll sum host %.1f,%.1f != expected %.1f,%.1f" % (
                name, host_dx, host_dy, want_dx, want_dy))
        if check_scroll and (abs(host_dx) + abs(host_dy)) < 1.0:
            errors.append("%s: scroll produced no host scroll action" % name)
    elif check_scroll:
        errors.append("%s: no tablet scroll writes" % name)

    return errors, {
        "left_down": downs, "left_up": ups, "right_down": right_downs, "right_up": right_ups,
        "tablet_pointer": len(w_pointer), "tablet_scroll": len(w_scroll),
        "host_mouse": len(host_mouse), "host_scroll": len(host_scroll),
    }


class Case:
    def __init__(self, engine, telemetry):
        self.engine = engine
        self.telemetry = telemetry

    def run_gesture(self, name, expected, action, check_scroll=False, stall=False, settle=0.35):
        started = time.monotonic()
        self.telemetry.take()
        adb("logcat", "-c")
        if stall:
            self.engine.proc.send_signal(signal.SIGSTOP)
            try:
                time.sleep(0.2)
                action()
                time.sleep(0.25)
                mid_log = adb("logcat", "-d")
                if not tablet_ui_processed(mid_log):
                    raise RuntimeError("%s: app did not process touch while engine was stopped" % name)
                deadline = started + 3.1
                left = deadline - time.monotonic()
                if left > 0:
                    time.sleep(left)
            finally:
                self.engine.proc.send_signal(signal.SIGCONT)
            time.sleep(0.8)
        else:
            action()
            time.sleep(settle)
        log = adb("logcat", "-d")
        bad = app_bad_lines(log)
        if bad:
            raise RuntimeError("%s: bad logcat: %s" % (name, " | ".join(bad[:3])))
        if not stall:
            queued = sum("SidetabTouch" in l and " p t=" in l for l in log.splitlines())
            written = len(parse_tablet_log(log)[0])
            if queued != written:
                raise RuntimeError("%s: %d samples queued but %d written" % (name, queued, written))
        lines = self.telemetry.take()
        errors, counts = validate_segment(name, log, lines, host_display_bounds(self.engine), check_scroll)
        for key, want in expected.items():
            if counts.get(key) != want:
                errors.append("%s: %s=%s expected %d" % (name, key, counts.get(key), want))
        if errors:
            raise RuntimeError("\n  ".join(errors))
        return counts


def run_round(engine_path, label, motion, round_index):
    env = {"SIDETAB_INPUT_TRACE": "1"}
    args = []
    if motion:
        env["SIDETAB_FAKE_FULL_MOTION"] = "1"
        args += ["--no-regions", "--no-dynamic-resolution"]
    else:
        env["SIDETAB_FAKE_STATIC"] = "1"
    engine = dcb.EngineProc(engine_path, "%s-r%d" % (label, round_index), env, args, auto_pair=True)
    tele = None
    errors = []
    try:
        engine.wait_ready()
        tele = dcb.Telemetry(os.path.join(dcb.DATA_DIR, "telemetry.sock"))
        tele.start()
        dcb.launch_app("touch")
        if not engine.wait_connected():
            raise RuntimeError("tablet did not connect")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and '"event":"stats"' not in engine.text():
            time.sleep(0.1)
        time.sleep(1.0)
        startup_log = adb("logcat", "-d")
        bad = app_bad_lines(startup_log)
        if bad:
            raise RuntimeError("startup bad logcat: %s" % " | ".join(bad[:3]))
        case = Case(engine, tele)

        def swipe():
            inject(engine, "input", "touchscreen", "swipe", "600", "800", "1500", "900", "300")

        case.run_gesture("swipe", {"left_down": 1, "left_up": 1, "right_down": 0}, swipe)

        def taps():
            for i in range(5):
                x = 400 + i * 220
                y = 500 + i * 90
                inject(engine, "input", "touchscreen", "tap", str(x), str(y))
                time.sleep(0.06)

        case.run_gesture("taps", {"left_down": 5, "left_up": 5, "right_down": 0}, taps)

        def longpress():
            inject(engine, "input", "touchscreen", "swipe", "800", "800", "800", "800", "800")

        case.run_gesture("longpress", {"left_down": 1, "left_up": 1, "right_down": 1, "right_up": 1}, longpress)

        def scroll():
            inject(
                engine, "am", "start", "-n", "com.andresmarpz.sidetab/.MainActivity",
                "--es", "trace", "touch", "--es", "testGesture", "scroll",
            )

        case.run_gesture(
            "scroll", {"left_down": 1, "left_up": 1, "right_down": 0}, scroll,
            check_scroll=True, settle=0.55,
        )

        if not motion:
            case.run_gesture("stall-swipe", {"left_down": 1, "left_up": 1, "right_down": 0}, swipe, stall=True)

        text = engine.text()
        connects = text.count('"state":"connected"')
        disconnects = text.count('"state":"disconnected"')
        if connects != 1 or disconnects != 0:
            errors.append("round %d: connects=%d disconnects=%d" % (round_index, connects, disconnects))
        final_log = adb("logcat", "-d")
        bad = app_bad_lines(final_log)
        if bad:
            errors.append("final logcat: %s" % " | ".join(bad[:3]))
    except Exception as exc:
        detail = str(exc)
        try:
            tail = [l for l in adb("logcat", "-d").splitlines() if "Sidetab" in l or "FATAL" in l or "AndroidRuntime" in l]
            if tail:
                detail += " | logcat: " + " | ".join(tail[-6:])
        except Exception:
            pass
        errors.append("round %d: %s" % (round_index, detail))
    finally:
        if tele is not None:
            tele.close()
        engine.stop()
        adb("shell", "am", "force-stop", "com.andresmarpz.sidetab")
    return errors


def release_ignores_hooks(engine_path, apk):
    """The release build must not run a test gesture or trace touch for an outside intent."""
    print(adb("install", "-r", apk).strip().splitlines()[-1])
    engine = dcb.EngineProc(engine_path, "release-hooks", {"SIDETAB_INPUT_TRACE": "1", "SIDETAB_FAKE_STATIC": "1"},
                            [], auto_pair=True)
    tele = None
    try:
        engine.wait_ready()
        tele = dcb.Telemetry(os.path.join(dcb.DATA_DIR, "telemetry.sock"))
        tele.start()
        dcb.launch_app("touch")
        if not engine.wait_connected():
            return ["release: tablet did not connect"]
        time.sleep(2.5)
        tele.take()
        inject(engine, "am", "start", "-n", "com.andresmarpz.sidetab/.MainActivity",
               "--es", "trace", "touch", "--es", "testGesture", "scroll")
        time.sleep(1.0)
        mouse, scroll = host_traces(tele.take())
        if mouse or scroll:
            return ["release: the test gesture reached the host (%d mouse, %d scroll)" % (len(mouse), len(scroll))]
        # Positive control: real touch still arrives, so the check above could have failed.
        inject(engine, "input", "touchscreen", "swipe", "600", "800", "1500", "900", "300")
        time.sleep(0.6)
        mouse, _ = host_traces(tele.take())
        if not mouse:
            return ["release: a real swipe did not reach the host"]
        if "SidetabTouch" in adb("logcat", "-d"):
            return ["release: touch positions were logged"]
        return []
    finally:
        if tele is not None:
            tele.close()
        engine.stop()
        adb("shell", "am", "force-stop", "com.andresmarpz.sidetab")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--apk", required=True)
    ap.add_argument("--release-apk", default=None)
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--label", default="touch")
    ap.add_argument("--skip-motion", action="store_true")
    args = ap.parse_args()
    out = adb("install", "-r", args.apk)
    print(out.strip().splitlines()[-1])
    adb("shell", "cmd", "package", "compile", "-m", "speed-profile", "-f", "com.andresmarpz.sidetab")
    adb("reverse", "tcp:7878", "tcp:7878")
    dcb.require_unlocked()
    failures = []
    try:
        for i in range(1, args.rounds + 1):
            errors = run_round(args.engine, args.label + "-idle", False, i)
            if errors:
                failures.extend(errors)
                print("idle round %d FAIL: %s" % (i, "; ".join(errors)))
            else:
                print("idle round %d PASS" % i)
            if not args.skip_motion:
                errors = run_round(args.engine, args.label + "-motion", True, i)
                if errors:
                    failures.extend(errors)
                    print("motion round %d FAIL: %s" % (i, "; ".join(errors)))
                else:
                    print("motion round %d PASS" % i)
        if args.release_apk:
            errors = release_ignores_hooks(args.engine, args.release_apk)
            failures.extend(errors)
            print("release ignores test hooks: %s" % ("FAIL: " + "; ".join(errors) if errors else "PASS"))
    finally:
        adb("reverse", "--remove", "tcp:7878")
        adb("shell", "am", "force-stop", "com.andresmarpz.sidetab")
    if failures:
        print("FAIL (%d):" % len(failures))
        for line in failures:
            print("  " + line)
        return 1
    print("PASS: %d idle and %d motion rounds" % (
        args.rounds, 0 if args.skip_motion else args.rounds))
    return 0


if __name__ == "__main__":
    sys.exit(main())
