"""Builds the picture of the lab's `real_drag` scene from this Mac: a macOS wallpaper and a
browser window of real text and photos, with rounded corners and a shadow.

The file is local only (build/lab/), because the wallpaper and photos are Apple's. Layout:
wallpaper RGB (WIDTH x HEIGHT), then the window with its shadow margin as premultiplied RGB
and a "keep" plane (how much of the background stays). A composite is
`premultiplied + background * keep // 255`; engine/lab_scene.blood and lab_scene.py both do that.
"""
import html
import os
import subprocess
import sys
import tempfile

from PIL import Image, ImageChops, ImageDraw, ImageFilter

WIDTH, HEIGHT = 2400, 1600
WINDOW_W, WINDOW_H = 960, 640
MARGIN = 48
RADIUS = 20
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "build", "lab", "drag_picture.bin")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DESKTOP = "/System/Library/Desktop Pictures"
WALLPAPER = os.path.join(DESKTOP, ".wallpapers", "Sonoma Horizon", "Sonoma Horizon.heic")
PHOTOS = ("Big Sur Coastline",)


def _png(source, target, size):
    subprocess.run(["sips", "-s", "format", "png", "-z", str(size[1]), str(size[0]),
                    source, "--out", target], check=True, capture_output=True)


def _window(tmp):
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
        text = f.read()
    with open(os.path.join(ROOT, "docs", "architecture.md"), encoding="utf-8") as f:
        text += f.read()
    paragraphs = [p for p in text.split("\n\n") if p[:1].isalpha() and len(p) > 80]
    for i, name in enumerate(PHOTOS):
        _png(os.path.join(DESKTOP, ".thumbnails", name + ".heic"),
             os.path.join(tmp, "photo%d.png" % i), (356, 356))
    rows = "".join("<div class=row%s><i></i>%s</div>" % (" class=sel" if i == 2 else "", html.escape(
        p.split()[0] + " " + p.split()[1])) for i, p in enumerate(paragraphs[:14]))
    body = "".join("<p>%s</p>" % html.escape(p) for p in paragraphs[:8])
    page = """<!doctype html><meta charset=utf-8><style>
body{margin:0;width:560px;height:380px;overflow:hidden;display:grid;grid-template:28px 1fr/120px 1fr 112px;
font:9px/21px -apple-system,sans-serif;color:#1d1d1f;background:#fff}
header{grid-column:1/4;background:#f2f2f4;border-bottom:1px solid #d8d8dc;display:flex;align-items:center;gap:6px;padding-left:9px;font-weight:600;font-size:10px}
header b{width:9px;height:9px;border-radius:50%%;background:#ff5f57}header b+b{background:#febc2e}header b+b+b{background:#28c840;margin-right:80px}
nav{background:#f7f7f8;border-right:1px solid #e3e3e6;padding-top:6px}
.row{display:flex;gap:6px;padding:3px 9px;white-space:nowrap;overflow:hidden}.row i{width:8px;height:8px;border:1px solid #888;border-radius:2px;margin-top:2px}
.sel{background:#dce8fb}main{padding:4px 40px 0 16px}h1{font-size:15px;margin:6px 0}p{margin:0 0 16px}
aside{padding:6px 8px 0 0}img{width:104px;height:104px;border-radius:5px;display:block;margin-bottom:6px}
</style><header><b></b><b></b><b></b>Sidetab — architecture.md</header><nav>%s</nav>
<main><h1>Sidetab architecture</h1>%s</main><aside><img src=photo0.png></aside>""" % (rows, body)
    with open(os.path.join(tmp, "window.html"), "w", encoding="utf-8") as f:
        f.write(page)
    shot = os.path.join(tmp, "window.png")
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                    "--user-data-dir=" + os.path.join(tmp, "chrome"), "--force-device-scale-factor=2",
                    "--window-size=%d,%d" % (WINDOW_W // 2, WINDOW_H // 2), "--screenshot=" + shot,
                    "file://" + os.path.join(tmp, "window.html")], check=True, capture_output=True, timeout=120)
    return Image.open(shot).convert("RGB").crop((0, 0, WINDOW_W, WINDOW_H))


def build(path=PATH):
    """Writes the picture if it is missing and returns its path."""
    if os.path.exists(path):
        return path
    with tempfile.TemporaryDirectory() as tmp:
        wall = os.path.join(tmp, "wall.png")
        _png(WALLPAPER, wall, (WIDTH, HEIGHT))
        # Softened, because a raw photo behind the window would dominate the bytes of a drag.
        wallpaper = Image.open(wall).convert("RGB").filter(ImageFilter.GaussianBlur(56))
        window = _window(tmp)
    size = (WINDOW_W + 2 * MARGIN, WINDOW_H + 2 * MARGIN)
    box = (MARGIN, MARGIN, MARGIN + WINDOW_W - 1, MARGIN + WINDOW_H - 1)
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, RADIUS, fill=255)
    shade = Image.new("L", size, 0)
    ImageDraw.Draw(shade).rounded_rectangle((box[0], box[1] + 12, box[2], box[3] + 12), RADIUS, fill=110)
    keep = ImageChops.invert(shade.filter(ImageFilter.GaussianBlur(16)))
    keep.paste(0, (0, 0), mask)
    premultiplied = Image.new("RGB", size, (0, 0, 0))
    premultiplied.paste(window, (MARGIN, MARGIN), mask.crop((MARGIN, MARGIN, MARGIN + WINDOW_W, MARGIN + WINDOW_H)))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "wb") as f:
        f.write(wallpaper.tobytes() + premultiplied.tobytes() + keep.tobytes())
    os.replace(path + ".tmp", path)
    return path


if __name__ == "__main__":
    print(build(sys.argv[1] if len(sys.argv) > 1 else PATH))
