#!/usr/bin/env python3
"""Windows desktop and WARP snapshot checks for the Blood panel.

Run on Windows (windows-latest CI):

  python tools/windows_panel_e2e.py --snaps --app PATH\\sidetab.exe --out DIR
      Render representative scenes headlessly with --snap under WARP and verify each PNG.

  python tools/windows_panel_e2e.py --app PATH\\sidetab.exe --out DIR\\desktop.png
      Launch the real panel with the fake-source engine, show its window and open the tray
      popover through the native tray callback, screenshot the desktop, then close the window
      and verify the app and its engine quit cleanly.
"""
import argparse
import csv
import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SNAP_CASES = [
    ("connected-usb", "dark"),
    ("connected-usb", "light"),
    ("tablets-list", "dark"),
    ("tablets-list", "light"),
    ("pair-qr", "dark"),
    ("pairing-usb", "dark"),
    ("permissions", "light"),
    ("get-app", "dark"),
]


def warp_env(extra=None):
    env = os.environ.copy()
    env["BLOOD_UI_FORCE_WARP"] = "1"
    env["BLOOD_UI_PREFER_WARP"] = "1"
    env["SIDETAB_REGIONS_WARP"] = "1"
    if extra:
        env.update(extra)
    return env


def run_snaps(args):
    from PIL import Image

    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    for scene, theme in SNAP_CASES:
        path = os.path.join(out_dir, "%s-%s.png" % (scene, theme))
        command = [os.path.abspath(args.app), "--snap", path, "--scene", scene, "--theme", theme]
        result = subprocess.run(
            command, cwd=REPO, env=warp_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=60.0,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "snap %s/%s failed (exit %s): %s" %
                (scene, theme, result.returncode,
                 (result.stdout + result.stderr).decode("utf-8", "replace")[-400:])
            )
        if not os.path.isfile(path) or os.path.getsize(path) < 10000:
            raise RuntimeError("snap %s/%s produced no usable PNG" % (scene, theme))
        with Image.open(path) as image:
            image.load()
            if image.size != (1040, 1440):
                raise RuntimeError("snap %s/%s has size %s, expected (1040, 1440)" % (scene, theme, image.size))
            extrema = image.convert("RGB").getextrema()
            if not any(lo != hi for lo, hi in extrema):
                raise RuntimeError("snap %s/%s is a flat image" % (scene, theme))
        print("windows snap: %s-%s %dx%d %d bytes" % (scene, theme, 1040, 1440, os.path.getsize(path)), flush=True)
    return 0


def window_title(hwnd, user32):
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buffer, len(buffer))
    return buffer.value


def window_class(hwnd, user32):
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, len(buffer))
    return buffer.value


def window_rect(hwnd, user32, wintypes):
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)


def enum_windows(user32, wintypes):
    handles = []
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def collect(hwnd, _lparam):
        handles.append(hwnd)
        return True

    callback = proc_type(collect)
    user32.EnumWindows.argtypes = [proc_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.EnumWindows(callback, 0)
    return handles


def pid_windows(user32, wintypes, pid, visible_only=False):
    result = []
    for hwnd in enum_windows(user32, wintypes):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid:
            continue
        visible = bool(user32.IsWindowVisible(hwnd))
        if visible_only and not visible:
            continue
        rect = window_rect(hwnd, user32, wintypes)
        if rect is None:
            continue
        result.append({
            "hwnd": hwnd,
            "visible": visible,
            "rect": rect,
            "class": window_class(hwnd, user32),
            "title": window_title(hwnd, user32),
        })
    return result


def engine_pids():
    pids = set()
    try:
        output = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq sidetab-engine.exe", "/FO", "CSV", "/NH"],
            text=True, errors="replace", timeout=10.0,
        )
    except Exception:
        return pids
    for row in csv.reader(io.StringIO(output)):
        if len(row) >= 2 and row[0].lower() == "sidetab-engine.exe":
            try:
                pids.add(int(row[1]))
            except ValueError:
                pass
    return pids


def read_log(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()[-1200:]
    except OSError:
        return ""


def run_desktop(args):
    if sys.platform != "win32":
        raise RuntimeError("real-window desktop check only runs on Windows")
    from ctypes import wintypes
    from PIL import Image, ImageGrab

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int

    workdir = os.path.abspath(args.work_dir or tempfile.mkdtemp(prefix="sidetab-windows-e2e-"))
    os.makedirs(workdir, exist_ok=True)
    appdata = os.path.join(workdir, "appdata")
    os.makedirs(appdata, exist_ok=True)
    stdout_path = os.path.join(workdir, "panel.stdout.log")
    stderr_path = os.path.join(workdir, "panel.stderr.log")
    out_path = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    before_engines = engine_pids()
    command = [os.path.abspath(args.app), "--fake-source"]
    env = warp_env({"APPDATA": appdata})
    stdout_file = open(stdout_path, "wb")
    stderr_file = open(stderr_path, "wb")
    proc = subprocess.Popen(
        command, cwd=REPO, env=env, stdout=stdout_file, stderr=stderr_file,
    )
    info = {"command": command, "workdir": workdir}
    try:
        main = None
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("panel exited early with code %s\n%s" %
                                   (proc.returncode, read_log(stderr_path) + read_log(stdout_path)))
            candidates = [
                w for w in pid_windows(user32, wintypes, proc.pid, visible_only=True)
                if w["rect"][2] >= 200 and w["rect"][3] >= 150
            ]
            if candidates:
                main = max(candidates, key=lambda w: w["rect"][2] * w["rect"][3])
                break
            time.sleep(0.1)
        if main is None:
            raise RuntimeError("panel main window did not appear\n%s" % read_log(stderr_path))
        info["main_before"] = {k: v for k, v in main.items() if k != "hwnd"}

        screen_w = user32.GetSystemMetrics(0)
        screen_h = user32.GetSystemMetrics(1)
        x = 20
        y = 20
        width = 520
        height = min(720, max(420, screen_h - 40))
        # Keep the main window on the left so the tray popover on the right is not covered.
        user32.ShowWindow(main["hwnd"], 5)  # SW_SHOW
        user32.SetWindowPos(main["hwnd"], 0, x, y, width, height, 0x0040 | 0x0010)  # SWP_SHOWWINDOW | SWP_NOACTIVATE
        time.sleep(0.4)
        moved_rect = window_rect(main["hwnd"], user32, wintypes)
        if moved_rect is not None:
            main["rect"] = moved_rect

        tray = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and tray is None:
            for w in pid_windows(user32, wintypes, proc.pid, visible_only=False):
                if w["class"] == "SidetabPanelTray":
                    tray = w
                    break
            if tray is None:
                time.sleep(0.1)
        if tray is None:
            raise RuntimeError("panel tray window was not created\n%s" % read_log(stderr_path))
        info["tray"] = {k: v for k, v in tray.items() if k != "hwnd"}

        # Native tray callback: TRAY_CALLBACK = WM_APP + 1, TRAY_ICON_ID = 1, WM_LBUTTONUP.
        if not user32.PostMessageW(tray["hwnd"], 0x8001, 1, 0x0202):
            raise RuntimeError("could not post the tray click callback")

        popover = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("panel exited while opening tray popover (code %s)" % proc.returncode)
            visible = pid_windows(user32, wintypes, proc.pid, visible_only=True)
            others = [
                w for w in visible
                if w["hwnd"] != main["hwnd"] and w["rect"][2] >= 120 and w["rect"][3] >= 100
            ]
            if others:
                popover = max(others, key=lambda w: w["rect"][2] * w["rect"][3])
                break
            time.sleep(0.1)
        if popover is None:
            raise RuntimeError("tray popover did not appear\n%s" % read_log(stderr_path))
        info["popover"] = {k: v for k, v in popover.items() if k != "hwnd"}

        time.sleep(1.5)  # settle the popover entrance and let the frames finish
        visible = pid_windows(user32, wintypes, proc.pid, visible_only=True)
        visible_handles = {w["hwnd"] for w in visible}
        if main["hwnd"] not in visible_handles:
            raise RuntimeError("main window disappeared before screenshot")
        if popover["hwnd"] not in visible_handles:
            raise RuntimeError("tray popover disappeared before screenshot")

        image = ImageGrab.grab()
        rgb = image.convert("RGB")
        extrema = rgb.getextrema()
        if not any(lo != hi for lo, hi in extrema):
            raise RuntimeError("desktop screenshot is entirely blank")
        image.save(out_path)

        # Also save window crops for quick inspection.
        root, _ext = os.path.splitext(out_path)
        for label, window in (("main", main), ("popover", popover)):
            wx, wy, ww, wh = window["rect"]
            left = max(0, wx)
            top = max(0, wy)
            right = min(image.width, wx + ww)
            bottom = min(image.height, wy + wh)
            if right > left and bottom > top:
                image.crop((left, top, right, bottom)).save("%s-%s.png" % (root, label))

        info["screenshot"] = {
            "path": out_path,
            "size": [image.width, image.height],
            "main_rect": window_rect(main["hwnd"], user32, wintypes),
            "popover_rect": window_rect(popover["hwnd"], user32, wintypes),
        }
        json_path = os.path.splitext(out_path)[0] + ".json"

        # Close the main window; the panel's close handler quits the app and its engine cleanly.
        user32.PostMessageW(main["hwnd"], 0x0010, 0, 0)  # WM_CLOSE
        try:
            proc.wait(timeout=20.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise RuntimeError("panel did not quit after WM_CLOSE")
        info["exit_code"] = proc.returncode

        deadline = time.monotonic() + 8.0
        leftover = set()
        while time.monotonic() < deadline:
            leftover = engine_pids() - before_engines
            if not leftover:
                break
            time.sleep(0.2)
        if leftover:
            raise RuntimeError("sidetab-engine.exe processes left running after quit: %s" % sorted(leftover))
        if proc.returncode != 0:
            raise RuntimeError("panel exited with code %s\n%s" %
                               (proc.returncode, read_log(stderr_path) + read_log(stdout_path)))
        with open(json_path, "w", encoding="utf-8") as handle:
            json.dump(info, handle, indent=2)
        print("windows desktop: main %s popover %s screen %dx%d exit %d" %
              (info["main_before"]["rect"], info["popover"]["rect"], image.width, image.height,
               proc.returncode), flush=True)
        print("windows desktop: PASS (%s)" % out_path, flush=True)
        return 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        stdout_file.close()
        stderr_file.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, help="path to sidetab.exe")
    parser.add_argument("--out", required=True, help="snapshot directory (--snaps) or desktop PNG")
    parser.add_argument("--snaps", action="store_true", help="render and verify WARP snapshots")
    parser.add_argument("--work-dir", help="directory for app logs and appdata")
    args = parser.parse_args(argv)
    try:
        if args.snaps:
            return run_snaps(args)
        return run_desktop(args)
    except Exception as exc:
        print("windows_panel_e2e: FAIL: %s" % exc, file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
