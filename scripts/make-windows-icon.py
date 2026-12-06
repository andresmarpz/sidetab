#!/usr/bin/env python3
"""Regenerate app/windows/sidetab.ico from brand/app-icon.svg.

The .ico is committed, so a normal build doesn't need this. Run it after changing the SVG:

    python -m pip install pillow
    python scripts/make-windows-icon.py

It renders the SVG with headless Microsoft Edge (always present on Windows 10/11), crops the
macOS icon-grid margin so the mark fills the Start menu tile like other Windows apps, and
writes a multi-size .ico (16-256 px).
"""
import os
import shutil
import subprocess
import sys
import tempfile

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SVG = os.path.join(ROOT, "brand", "app-icon.svg")
ICO = os.path.join(ROOT, "app", "windows", "sidetab.ico")
SIZES = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256]
RENDER = 1024
# The SVG's body is 824x824 at inset 100 (macOS grid); keep a thin margin around it.
CROP = (88, 88, 936, 936)


def find_edge():
    candidates = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        shutil.which("msedge") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    sys.exit("Microsoft Edge not found; it renders the SVG")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy(SVG, os.path.join(tmp, "icon.svg"))
        html = os.path.join(tmp, "wrap.html")
        with open(html, "w", encoding="utf-8") as f:
            f.write(
                "<!doctype html><html><head><style>html,body{margin:0;background:transparent}"
                "img{display:block;width:%dpx;height:%dpx}</style></head>"
                '<body><img src="icon.svg"></body></html>' % (RENDER, RENDER)
            )
        png = os.path.join(tmp, "render.png")
        subprocess.run(
            [
                find_edge(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                "--force-device-scale-factor=1", "--default-background-color=00000000",
                "--window-size=%d,%d" % (RENDER, RENDER), "--screenshot=" + png,
                "file:///" + html.replace("\\", "/"),
            ],
            check=True,
            capture_output=True,
        )
        art = Image.open(png).convert("RGBA").crop(CROP)
        os.makedirs(os.path.dirname(ICO), exist_ok=True)
        # Each size resampled from the large render, not from the 256 px frame.
        frames = [art.resize((s, s), Image.LANCZOS) for s in sorted(SIZES, reverse=True)]
        frames[0].save(ICO, format="ICO", sizes=[(s, s) for s in SIZES], append_images=frames[1:])
    print("wrote", ICO)


if __name__ == "__main__":
    main()
