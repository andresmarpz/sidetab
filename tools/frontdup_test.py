#!/usr/bin/env python3
"""The front-buffer duplication test of docs/specs/02-front-buffer.md §8.1.

The app draws a deterministic picture one step at a time (`--es selftest frontdup`) and logs a
`FRONTDUP step=<n> ready ...` line for each. On every line this script screencaps the tablet and
compares the picture against the same definition: blocks not written yet must still be the
background (a glyph there is Neon's duplication), and written blocks must carry their bars
exactly.

It never installs, uninstalls or clears anything: it starts the activity, reads logcat,
screencaps and dumps SurfaceFlinger.
"""

import argparse
import os
import queue
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib

BLOCK = 64
BACKGROUND = (0x20, 0x24, 0x28)
GLYPH = (0xE8, 0xE8, 0xE8)
STEPS = 14
TAG = "SidetabSelfTest"
PACKAGE = "com.andresmarpz.sidetab"
ACTIVITY = PACKAGE + "/.MainActivity"
READY_RE = re.compile(
    r"FRONTDUP step=(\d+) ready front=(\w+) copy=(\w+) buffer=0x([0-9a-fA-F]+)")
MODE_TIMEOUT_S = 60.0
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


# --- the picture definition, mirrored from android/.../FrontDupFrames.kt ---

def bars(step):
    """Three 6x40 bars inside a 64x64 block, 18 px apart (spec §8.1)."""
    k = (step - 1) % 4
    x0 = 4 + 3 * k
    return [(x0 + 18 * i, 12, 6, 40) for i in range(3)]


def block_rect(step, width, height):
    """Pixel rect of the block step 1..13 writes."""
    if 1 <= step <= 12:
        k = step - 1
        return ((k % 6) * BLOCK, (2 + k // 6) * BLOCK, BLOCK, BLOCK)
    x = ((width - BLOCK) // BLOCK) * BLOCK
    y = ((height - BLOCK) // BLOCK) * BLOCK
    return (x, y, BLOCK, BLOCK)


def written_blocks(step, width, height):
    """Block origins written by steps 0..step, with the step that drew each."""
    return {block_rect(s, width, height)[:2]: s for s in range(1, min(step, 13) + 1)}


def _abs_table(target):
    return bytes(abs(value - target) for value in range(256))


def _bad_table(target):
    return bytes(0 if abs(value - target) <= 2 else 1 for value in range(256))


BG_ABS = [_abs_table(channel) for channel in BACKGROUND]
GLYPH_ABS = [_abs_table(channel) for channel in GLYPH]
BG_BAD = [_bad_table(channel) for channel in BACKGROUND]


def _row(pixels, width, x, y, count):
    start = (y * width + x) * 3
    return pixels[start:start + count * 3]


def block_mae(pixels, width, x0, y0, w, h, step):
    """Mean absolute error of a written block against its bars, as a fraction of 255."""
    glyph_rows = bars(step)
    y_top = glyph_rows[0][1]
    y_bottom = y_top + glyph_rows[0][3]
    ranges = sorted((bar[0], bar[0] + bar[2]) for bar in glyph_rows)
    total = 0
    for ry in range(h):
        row = _row(pixels, width, x0, y0 + ry, w)
        segments = []
        if y_top <= ry < y_bottom:
            cursor = 0
            for left, right in ranges:
                if cursor < left:
                    segments.append((cursor, min(left, w), BG_ABS))
                low, high = max(cursor, left), min(right, w)
                if low < high:
                    segments.append((low, high, GLYPH_ABS))
                cursor = max(cursor, right)
            if cursor < w:
                segments.append((cursor, w, BG_ABS))
        else:
            segments.append((0, w, BG_ABS))
        for low, high, tables in segments:
            if low >= high:
                continue
            chunk = row[low * 3:high * 3]
            for channel in range(3):
                total += sum(chunk[channel::3].translate(tables[channel]))
    return total / (w * h * 3) / 255.0


def block_bad_pixels(pixels, width, x0, y0, w, h):
    """Pixels of an unwritten block further than 2 from the background, exactly counted."""
    bad = 0
    for ry in range(h):
        row = _row(pixels, width, x0, y0 + ry, w)
        counts = []
        for channel in range(3):
            marked = row[channel::3].translate(BG_BAD[channel])
            counts.append(len(marked) - marked.count(0))
        if sum(counts) == 0:
            continue
        for px in range(w):
            if any(abs(row[px * 3 + channel] - BACKGROUND[channel]) > 2 for channel in range(3)):
                bad += 1
    return bad


def compare(pixels, width, height, step):
    """Problems of the picture at [step]: (kind, blockX, blockY, detail) tuples."""
    written = written_blocks(step, width, height)
    problems = []
    for block_y in range((height + BLOCK - 1) // BLOCK):
        for block_x in range((width + BLOCK - 1) // BLOCK):
            x = block_x * BLOCK
            y = block_y * BLOCK
            w = min(BLOCK, width - x)
            h = min(BLOCK, height - y)
            if w <= 0 or h <= 0:
                continue
            origin = (x, y)
            if origin in written:
                mae = block_mae(pixels, width, x, y, w, h, written[origin])
                if mae > 0.01:
                    problems.append(("glyph", block_x, block_y, "MAE %.2f%%" % (mae * 100.0)))
            else:
                bad = block_bad_pixels(pixels, width, x, y, w, h)
                allowed = int(0.001 * w * h)
                if bad > allowed:
                    problems.append(
                        ("duplication", block_x, block_y, "%d of %d pixels off background" % (bad, w * h)))
    return problems


# --- PNG (stdlib only: no PIL) ---

def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png(data):
    """RGB bytes, width, height. 8-bit, non-interlaced, RGB or RGBA (screencap's format)."""
    if data[:8] != PNG_MAGIC:
        raise ValueError("not a PNG")
    pos = 8
    idat = []
    width = height = depth = color = interlace = None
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
    if depth != 8 or interlace != 0:
        raise ValueError("unsupported PNG depth=%r interlace=%r" % (depth, interlace))
    if color not in (2, 6):
        raise ValueError("unsupported PNG colour type %r" % (color,))
    channels = 3 if color == 2 else 4
    raw = zlib.decompress(b"".join(idat))
    stride = width * channels
    out = bytearray(width * height * channels)
    prev = bytearray(stride)
    offset = 0
    for y in range(height):
        kind_filter = raw[offset]
        offset += 1
        line = bytearray(raw[offset:offset + stride])
        offset += stride
        if kind_filter == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif kind_filter == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif kind_filter == 3:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif kind_filter == 4:
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                up_left = prev[i - channels] if i >= channels else 0
                line[i] = (line[i] + _paeth(left, prev[i], up_left)) & 0xFF
        elif kind_filter != 0:
            raise ValueError("unknown PNG filter %r" % (kind_filter,))
        out[y * stride:(y + 1) * stride] = line
        prev = line
    if channels == 3:
        return bytes(out), width, height
    rgb = bytearray(width * height * 3)
    for channel in range(3):
        rgb[channel::3] = out[channel::channels]
    return bytes(rgb), width, height


def encode_png(width, height, rgb, filters=None):
    """Test helper: a PNG so the decoder can be checked without a device."""
    stride = width * 3
    raw = bytearray()
    prev = bytes(stride)
    for y in range(height):
        row = rgb[y * stride:(y + 1) * stride]
        kind_filter = 0 if not filters else filters[y % len(filters)]
        raw.append(kind_filter)
        filtered = bytearray(stride)
        for i in range(stride):
            left = row[i - 3] if i >= 3 else 0
            up = prev[i]
            up_left = prev[i - 3] if i >= 3 else 0
            if kind_filter == 0:
                value = row[i]
            elif kind_filter == 1:
                value = row[i] - left
            elif kind_filter == 2:
                value = row[i] - up
            elif kind_filter == 3:
                value = row[i] - ((left + up) >> 1)
            else:
                value = row[i] - _paeth(left, up, up_left)
            filtered[i] = value & 0xFF
        raw += filtered
        prev = row

    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return PNG_MAGIC + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b"")


# --- orientation ---

def rotate_cw(pixels, width, height):
    """Quarter turn clockwise; output is height wide and width tall."""
    red = pixels[0::3]
    green = pixels[1::3]
    blue = pixels[2::3]
    out = bytearray(width * height * 3)
    row_bytes = height * 3
    for out_y in range(width):
        base = out_y * row_bytes
        out[base:base + row_bytes:3] = red[out_y::width][::-1]
        out[base + 1:base + row_bytes:3] = green[out_y::width][::-1]
        out[base + 2:base + row_bytes:3] = blue[out_y::width][::-1]
    return bytes(out), height, width


def rotate_ccw(pixels, width, height):
    """Quarter turn counter-clockwise; output is height wide and width tall."""
    red = pixels[0::3]
    green = pixels[1::3]
    blue = pixels[2::3]
    out = bytearray(width * height * 3)
    row_bytes = height * 3
    for out_y in range(width):
        base = out_y * row_bytes
        column = width - 1 - out_y
        out[base:base + row_bytes:3] = red[column::width]
        out[base + 1:base + row_bytes:3] = green[column::width]
        out[base + 2:base + row_bytes:3] = blue[column::width]
    return bytes(out), height, width


def choose_rotation(images):
    """The rotation that matches the drawn picture: (rotate function, label)."""
    for step in sorted(images):
        if step < 1:
            continue
        pixels, width, height = images[step]
        if width >= height:
            return None, "none"
        cw = rotate_cw(pixels, width, height)
        ccw = rotate_ccw(pixels, width, height)
        cw_problems = len(compare(cw[0], cw[1], cw[2], step))
        ccw_problems = len(compare(ccw[0], ccw[1], ccw[2], step))
        if cw_problems <= ccw_problems:
            return rotate_cw, "90 cw"
        return rotate_ccw, "90 ccw"
    return None, "none"


# --- device run ---

def adb(serial, *args, capture=False):
    command = ["adb", "-s", serial] + list(args)
    if capture:
        return subprocess.run(command, check=True, stdout=subprocess.PIPE).stdout
    return subprocess.run(command, check=True)


def _logcat_reader(handle, lines):
    for line in handle:
        lines.put(line)
    lines.put(None)


def run_mode(serial, mode, out_dir):
    """One activity run; returns (ok, report lines, first problem step and blocks)."""
    front = mode != "queue"
    copy = "damage" if mode == "queue" else mode
    mode_dir = os.path.join(out_dir, mode)
    os.makedirs(mode_dir, exist_ok=True)

    logcat = subprocess.Popen(
        ["adb", "-s", serial, "logcat", "-s", TAG],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
    lines = queue.Queue()
    threading.Thread(target=_logcat_reader, args=(logcat.stdout, lines), daemon=True).start()

    start = ["adb", "-s", serial, "shell", "am", "start", "-S", "-n", ACTIVITY,
             "--es", "selftest", "frontdup"]
    if front:
        start += ["--ez", "front", "true", "--es", "frontcopy", copy]
    else:
        start += ["--ez", "front", "false"]
    subprocess.run(start, check=True, stdout=subprocess.DEVNULL)

    shots = {}
    unavailable = None
    ready = []
    failed_steps = []
    done = False
    deadline = time.time() + MODE_TIMEOUT_S
    while time.time() < deadline:
        try:
            line = lines.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            break
        match = READY_RE.search(line)
        if match:
            step = int(match.group(1))
            ready.append((step, match.group(2), match.group(3)))
            path = os.path.join(mode_dir, "step%02d.png" % step)
            with open(path, "wb") as handle:
                subprocess.run(["adb", "-s", serial, "exec-out", "screencap", "-p"],
                               check=True, stdout=handle)
            shots[step] = path
        elif "FRONTDUP step=" in line and " failed" in line:
            failed_steps.append(int(line.split("FRONTDUP step=")[1].split()[0]))
        elif "FRONTDUP done" in line:
            done = True
            break
        elif "FRONTDUP unavailable" in line:
            unavailable = line.strip()
            break
    try:
        logcat.terminate()
        logcat.wait(timeout=2)
    except Exception:
        pass

    try:
        sf = adb(serial, "shell", "dumpsys", "SurfaceFlinger", capture=True)
        with open(os.path.join(mode_dir, "surfacelinger.txt"), "wb") as handle:
            handle.write(sf)
    except (OSError, subprocess.CalledProcessError) as error:
        with open(os.path.join(mode_dir, "surfacelinger.txt"), "w") as handle:
            handle.write("dumpsys SurfaceFlinger failed: %s\n" % (error,))

    report = ["mode: %s (front=%s copy=%s)" % (mode, front, copy)]
    if unavailable:
        report.append("FAIL: %s" % unavailable)
        return False, report, (None, [])
    if not ready:
        report.append("FAIL: no FRONTDUP ready line")
        return False, report, (None, [])
    if not done:
        report.append("FAIL: the run did not finish (timed out after %.0f s)" % MODE_TIMEOUT_S)
        return False, report, (None, [])
    if front:
        off = [step for step, engaged, _ in ready if engaged != "true"]
        if off:
            report.append("FAIL: front did not engage (steps %s logged front=false)" % (off[:5],))
            return False, report, (None, [])
    missing = sorted(set(range(STEPS)) - set(shots))
    if failed_steps or missing:
        report.append("FAIL: steps without a picture: failed=%s missing=%s" % (failed_steps[:5], missing[:5]))
        return False, report, (None, [])

    images = {}
    for step, path in sorted(shots.items()):
        with open(path, "rb") as handle:
            pixels, width, height = decode_png(handle.read())
        images[step] = (pixels, width, height)

    rotate, label = choose_rotation(images)
    if rotate is not None:
        images = {step: rotate(*image) for step, image in images.items()}
    first_problem = None
    failures = 0
    for step in sorted(images):
        pixels, width, height = images[step]
        problems = compare(pixels, width, height, step)
        if problems:
            failures += 1
            if first_problem is None:
                first_problem = (step, problems[:8])
    if failures:
        report.append("rotation: %s | canvas %dx%d" % (label, images[min(images)][1], images[min(images)][2]))
        step, problems = first_problem
        report.append("FAIL: first bad step %d" % step)
        for kind, block_x, block_y, detail in problems:
            report.append("  step %d block (%d,%d) %s: %s" % (step, block_x, block_y, kind, detail))
        report.append("  %d of %d steps differ" % (failures, len(images)))
        return False, report, first_problem
    report.append("rotation: %s | canvas %dx%d" % (label, images[min(images)][1], images[min(images)][2]))
    report.append("PASS: %d steps match" % len(images))
    return True, report, (None, [])


# --- self-check ---

def _paint(pixels, width, x, y, w, h, color):
    for row in range(y, y + h):
        start = (row * width + x) * 3
        for channel in range(3):
            pixels[start + channel:(row * width + x + w) * 3:3] = bytes([color[channel]]) * w


def _synthetic(step, width, height):
    pixels = bytearray(bytes(BACKGROUND) * (width * height))
    for index in range(1, min(step, 13) + 1):
        x, y, w, h = block_rect(index, width, height)
        _paint(pixels, width, x, y, w, h, BACKGROUND)
        for bar_x, bar_y, bar_w, bar_h in bars(index):
            _paint(pixels, width, x + bar_x, y + bar_y, bar_w, bar_h, GLYPH)
    return bytes(pixels)


def self_check():
    width, height = 320, 192
    try:
        clean = _synthetic(3, width, height)
        problems = compare(clean, width, height, 3)
        if problems:
            print("SELF-CHECK FAIL: a clean picture reported %r" % (problems[:3],))
            return 1

        duplicated = bytearray(clean)
        x, y, w, h = block_rect(1, width, height)
        tx, ty, _, _ = (3 * BLOCK, 2 * BLOCK, w, h)
        for row in range(h):
            source = (y + row) * width * 3 + x * 3
            target = (ty + row) * width * 3 + tx * 3
            duplicated[target:target + w * 3] = duplicated[source:source + w * 3]
        problems = compare(bytes(duplicated), width, height, 3)
        if not any(kind == "duplication" and (block_x, block_y) == (3, 2)
                   for kind, block_x, block_y, _ in problems):
            print("SELF-CHECK FAIL: a duplicated glyph was not reported: %r" % (problems[:3],))
            return 1

        missing = bytearray(clean)
        x, y, w, h = block_rect(1, width, height)
        _paint(missing, width, x, y, w, h, BACKGROUND)
        problems = compare(bytes(missing), width, height, 3)
        if not any(kind == "glyph" and (block_x, block_y) == (0, 2)
                   for kind, block_x, block_y, _ in problems):
            print("SELF-CHECK FAIL: a missing glyph was not reported: %r" % (problems[:3],))
            return 1

        png = encode_png(width, height, clean, filters=[0, 1, 2, 3, 4])
        decoded, got_width, got_height = decode_png(png)
        if (got_width, got_height) != (width, height) or decoded != clean:
            print("SELF-CHECK FAIL: the PNG decoder changed the picture")
            return 1

        print("SELF-CHECK OK")
        return 0
    except Exception as error:  # noqa: BLE001 - the self-check must explain any failure
        print("SELF-CHECK FAIL: %s" % (error,))
        return 1


# --- CLI ---

def main():
    parser = argparse.ArgumentParser(description="Front-buffer duplication test (spec 02 §8.1)")
    parser.add_argument("--serial", help="adb serial of the tablet")
    parser.add_argument("--modes", default="queue,damage,full",
                        help="comma separated: queue, damage, full (default: all three)")
    parser.add_argument("--out", help="output directory (default: a fresh temp dir)")
    parser.add_argument("--self-check", action="store_true",
                        help="check the comparator and the PNG decoder without a device")
    args = parser.parse_args()

    if args.self_check:
        return self_check()

    if not args.serial:
        parser.error("--serial is required unless --self-check is used")
    modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
    unknown = [mode for mode in modes if mode not in ("queue", "damage", "full")]
    if unknown:
        parser.error("unknown mode(s): %s" % ", ".join(unknown))

    out_dir = args.out or tempfile.mkdtemp(prefix="sidetab-frontdup-")
    os.makedirs(out_dir, exist_ok=True)
    report_lines = []
    results = {}
    for mode in modes:
        ok, report, _ = run_mode(args.serial, mode, out_dir)
        results[mode] = ok
        report_lines.extend(report)
        print("\n".join(report), flush=True)
        print("", flush=True)

    report_path = os.path.join(out_dir, "report.txt")
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(report_lines) + "\n")
    print("report: %s" % report_path)

    failed = [mode for mode, ok in results.items() if not ok]
    if failed:
        print("FRONTDUP FAIL: %s" % ", ".join(failed))
        return 1
    print("FRONTDUP PASS: %s" % ", ".join(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
