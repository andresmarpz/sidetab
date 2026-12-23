#!/usr/bin/env python3
"""Render the headless panel snapshots used by Windows/macOS parity checks.

Every scene is rendered in both themes at Retina 2x through the panel's `--snap` path,
which only opens headless offscreen windows (no visible window, tray icon or engine).
On Windows the run is forced onto WARP for deterministic software rasterization.

Usage:
    python tools/panel_snapshots.py --panel PATH --out DIR [--workers 4]
"""
import argparse
import concurrent.futures
import os
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The 35 historical scenes (including `default`) plus the welcome onboarding screen.
SCENES = [
    "advanced",
    "airdrop-wifi",
    "connected-usb",
    "connected-wifi",
    "default",
    "driver-missing",
    "engine-cooling",
    "engine-failed",
    "engine-missing",
    "engine-silent",
    "error",
    "get-app",
    "install-signature-mismatch",
    "login-item-approval",
    "login-item-enabled",
    "login-item-hidden",
    "pair-qr",
    "pair-qr-error",
    "pair-qr-expired",
    "paired-usb-toast",
    "pairing-request",
    "pairing-usb",
    "pairing-usb-no-device",
    "permissions",
    "stream-scaled",
    "streaming",
    "tablet-app-installing",
    "tablet-app-missing",
    "tablet-attached",
    "tablet-forget",
    "tablet-offline",
    "tablet-rename",
    "tablets-empty",
    "tablets-list",
    "waiting",
    "welcome",
]

# Popovers render at their own 340 pt width; the connected one has the meta line.
POPOVERS = ["popover", "popover-idle"]

THEMES = ["dark", "light"]

SIZES = {
    "default": (1040, 1440),
    "popover": (680, 674),
    "popover-idle": (680, 636),
}


def snap_size(scene):
    return SIZES.get(scene, (1040, 1440))


def manifest():
    files = []
    for scene in SCENES + POPOVERS:
        for theme in THEMES:
            files.append(("%s-%s" % (scene, theme), scene, theme))
    return files


def snap_env():
    env = os.environ.copy()
    if sys.platform == "win32":
        env["BLOOD_UI_FORCE_WARP"] = "1"
        env["BLOOD_UI_PREFER_WARP"] = "1"
        env["SIDETAB_REGIONS_WARP"] = "1"
    return env


def validate_png(path, scene):
    from PIL import Image

    if not os.path.isfile(path) or os.path.getsize(path) < 1000:
        raise RuntimeError("%s: snapshot was not written" % scene)
    with Image.open(path) as image:
        image.load()
        want = snap_size(scene)
        if image.size != want:
            raise RuntimeError("%s: size %s, expected %s" % (scene, image.size, want))
        extrema = image.convert("RGB").getextrema()
        if not any(lo != hi for lo, hi in extrema):
            raise RuntimeError("%s: image is flat" % scene)


def capture(panel, out, workers=4, scenes=None, themes=None):
    panel = os.path.abspath(panel)
    out = os.path.abspath(out)
    os.makedirs(out, exist_ok=True)
    jobs = []
    for name, scene, theme in manifest():
        if scenes and scene not in scenes:
            continue
        if themes and theme not in themes:
            continue
        jobs.append((name, scene, theme))
    env = snap_env()
    started = time.monotonic()

    def run(job):
        name, scene, theme = job
        path = os.path.join(out, name + ".png")
        cmd = [panel, "--snap", path, "--scene", scene, "--theme", theme]
        result = subprocess.run(
            cmd, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90.0
        )
        if result.returncode != 0:
            raise RuntimeError(
                "%s failed (exit %d): %s"
                % (name, result.returncode,
                   (result.stdout + result.stderr).decode("utf-8", "replace")[-400:])
            )
        validate_png(path, scene)
        return name, path

    workers = max(1, min(int(workers), len(jobs)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run, job) for job in jobs]
        for index, future in enumerate(concurrent.futures.as_completed(futures), 1):
            name, path = future.result()
            print(
                "snap %d/%d: %s %s %d bytes"
                % (index, len(jobs), name, snap_size(name.rsplit("-", 1)[0]), os.path.getsize(path)),
                flush=True,
            )
    print("panel snapshots: %d files in %.1fs (%s)" % (len(jobs), time.monotonic() - started, out))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, help="path to sidetab / sidetab.exe")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--scene", action="append", default=None)
    parser.add_argument("--theme", action="append", choices=THEMES, default=None)
    args = parser.parse_args(argv)
    try:
        return capture(args.panel, args.out, args.workers, args.scene, args.theme)
    except Exception as exc:
        print("panel_snapshots: FAIL: %s" % exc, file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
