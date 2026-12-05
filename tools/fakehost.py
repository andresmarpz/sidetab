#!/usr/bin/env python3
"""A tiny fake Sidetab host for testing the tablet app without the Mac engine.

Listens on a TCP port, reads HELLO, picks a stream mode from HELLO's `modes` the same way the
real engine does (docs/protocol.md, "Stream mode selection"), generates (or loads) an Annex-B
H.264 file at that size, sends CONFIG, then loops the file as FRAMEs at the stream rate. It
splits access units on AUD NALs (type 9), drops the AUDs, starts every keyframe with SPS+PPS,
and answers the tablet's PINGs. It also sends its own PINGs and reports the RTT it measures
from the tablet's PONGs (reported as the minimum, because a blocking frame write can make a
single sample look slow).

Tiled streams: when the chosen mode has `tilesX`/`tilesY` (or `--tiles 2x2` is passed), one
testsrc2 picture is cut into tiles with ffmpeg's crop filter, each tile is encoded on its own,
and every pts goes out as a set of TILE messages (ascending index, shared mask, all tiles).

Lossless stills (`--stills`): a test picture with 1-px colored lines and 5x7 colored text, plus a
ball that crosses it, at the exact stream size. The video shows it through H.264 4:2:0, then,
after each region is quiet for 200 ms, the host sends STILL messages carrying the exact source
pixels as PNG. DIRTY goes out before every video frame or set that changed. The screen should be
pixel-identical to the source (base.png / rest.png in the printed temp directory) once a phase
settles, and the ball must move with the video during the animated phase.

It logs taps, drags, long presses (RIGHT_CLICK) and scrolls, so touch can be checked without
a Mac.

The test pattern is made with ffmpeg (testsrc2) on first use and cached in the temp directory.
Pass `--size WxH` to force a stream size, for example a size smaller than the tablet screen.

Usage:

    python3 tools/fakehost.py --port 7880
    python3 tools/fakehost.py --port 7880 --size 1280x800
    python3 tools/fakehost.py --port 7880 --tiles 2x2
    python3 tools/fakehost.py --port 7880 --tiles 2x2 --then-size 1632x1088 --then-after 6
    python3 tools/fakehost.py --port 7880 --delay-config 8
    python3 tools/fakehost.py --port 7880 --stills
    adb reverse tcp:7878 tcp:7880
"""
import argparse
import json
import math
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib

HELLO, POINTER, SCROLL, RIGHT_CLICK, KEYFRAME_REQUEST, PING, PONG = 1, 2, 3, 4, 5, 6, 7
CONFIG, FRAME, TILE, STILL, DIRTY, HOST_PONG, BYE, HOST_PING = 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88

STILL_BLOCK = 64
STILL_FORMAT_PNG = 1
STILL_VERSION = 2


def recv_exact(sock, size, buffer):
    """Reads size bytes, keeping partial data across timeouts in `buffer` (a list)."""
    while len(buffer[0]) < size:
        chunk = sock.recv(65536)
        if not chunk:
            raise EOFError("connection closed")
        buffer[0] += chunk
    data, buffer[0] = buffer[0][:size], buffer[0][size:]
    return data


def send(sock, kind, payload=b""):
    sock.sendall(struct.pack(">BI", kind, len(payload)) + payload)


def nal_units(data):
    """(type, start, end) for every NAL in an Annex-B buffer."""
    units, start, i = [], None, 0
    size = len(data)
    while i + 2 < size:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            if start is not None:
                units.append((data[start + 3] & 0x1F, start, i))
            start = i
            i += 3
        else:
            i += 1
    if start is not None and start + 3 < size:
        units.append((data[start + 3] & 0x1F, start, size))
    return units


def split_access_units(data):
    """Access units without their AUD NALs, each a list of (type, bytes)."""
    units = nal_units(data)
    aus, current = [], []
    for kind, start, end in units:
        if kind == 9:
            if current:
                aus.append(current)
            current = []
            continue
        current.append((kind, data[start:end]))
    if current:
        aus.append(current)
    return aus


def load_aus(path):
    with open(path, "rb") as handle:
        data = handle.read()
    aus = split_access_units(data)
    out = []
    for au in aus:
        keyframe = any(kind == 5 for kind, _ in au)
        payload = b"".join(chunk for _, chunk in au)
        out.append((payload, keyframe))
    return out


def mode_area(mode):
    return int(mode.get("widthPx", 0)) * int(mode.get("heightPx", 0))


def mode_tiles(mode):
    return int(mode.get("tilesX", 1)), int(mode.get("tilesY", 1))


def choose_stream(hello, prefer, desired):
    """docs/protocol.md, "Stream mode selection". Returns width, height, fps, tilesX, tilesY."""
    modes = hello.get("modes") or []
    if not modes:
        width = int(hello.get("widthPx", 1920))
        height = int(hello.get("heightPx", 1200))
        return width, height, min(desired, 60), 1, 1
    if prefer == "smoothness":
        smooth = [mode for mode in modes if int(mode.get("maxFps", 0)) >= desired]
        if smooth:
            mode = max(smooth, key=mode_area)
        else:
            mode = max(modes, key=lambda m: (int(m.get("maxFps", 0)), mode_area(m)))
        tiles_x, tiles_y = mode_tiles(mode)
        return int(mode["widthPx"]), int(mode["heightPx"]), int(mode["maxFps"]), tiles_x, tiles_y
    mode = max(modes, key=mode_area)
    tiles_x, tiles_y = mode_tiles(mode)
    return (
        int(mode["widthPx"]),
        int(mode["heightPx"]),
        min(desired, int(mode.get("maxFps", desired))),
        tiles_x,
        tiles_y,
    )


def parse_size(text, desired, hello):
    try:
        width, height = (int(part) for part in text.lower().split("x"))
    except ValueError:
        raise SystemExit("--size must look like 1280x800")
    width -= width % 2
    height -= height % 2
    if width <= 0 or height <= 0:
        raise SystemExit("--size must be positive and even")
    fps = min(desired, 60)
    for mode in hello.get("modes") or []:
        if int(mode.get("widthPx", 0)) == width and int(mode.get("heightPx", 0)) == height:
            fps = min(desired, int(mode.get("maxFps", fps)))
            break
    return width, height, fps, 1, 1


def parse_tiles(text):
    try:
        tiles_x, tiles_y = (int(part) for part in text.lower().split("x"))
    except ValueError:
        raise SystemExit("--tiles must look like 2x2")
    if tiles_x < 1 or tiles_y < 1:
        raise SystemExit("--tiles must be positive")
    return tiles_x, tiles_y


def tile_grid(width, height, tiles_x, tiles_y):
    if width % tiles_x or height % tiles_y:
        raise SystemExit("%dx%d does not divide into %dx%d tiles" % (width, height, tiles_x, tiles_y))
    tile_w, tile_h = width // tiles_x, height // tiles_y
    if tile_w % 2 or tile_h % 2:
        raise SystemExit("tile size %dx%d is not even" % (tile_w, tile_h))
    return tile_w, tile_h


def encode(ffmpeg, fps, size, seconds, extra, path):
    width, height = size
    command = [
        ffmpeg, "-y",
        "-f", "lavfi",
        "-i", "testsrc2=size=%dx%d:rate=%d" % (width, height, fps),
        "-t", str(seconds),
    ]
    command += extra
    command += [
        "-c:v", "libx264", "-profile:v", "high", "-bf", "0", "-g", "30",
        "-x264-params", "aud=1", "-pix_fmt", "yuv420p",
        "-f", "h264", path,
    ]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def ensure_stream(ffmpeg, width, height, fps, seconds=3):
    path = os.path.join(
        tempfile.gettempdir(), "sidetab-testsrc-%dx%d-%d.h264" % (width, height, fps)
    )
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    print("generating %dx%d @ %d with ffmpeg" % (width, height, fps), flush=True)
    encode(ffmpeg, fps, (width, height), seconds, [], path)
    return path


def ensure_tile_streams(ffmpeg, width, height, fps, tiles_x, tiles_y, seconds=3):
    """One H.264 file per tile, each cropped from the same full-size testsrc2 picture."""
    tile_w, tile_h = tile_grid(width, height, tiles_x, tiles_y)
    paths = []
    for row in range(tiles_y):
        for column in range(tiles_x):
            path = os.path.join(
                tempfile.gettempdir(),
                "sidetab-testsrc2-%dx%d-%d-%dx%d-%d.h264"
                % (width, height, fps, tiles_x, tiles_y, row * tiles_x + column),
            )
            if not os.path.exists(path) or os.path.getsize(path) == 0:
                print(
                    "generating %dx%d @ %d tile %d,%d of %dx%d" % (width, height, fps, column, row, tiles_x, tiles_y),
                    flush=True,
                )
                crop = "crop=%d:%d:%d:%d" % (tile_w, tile_h, column * tile_w, row * tile_h)
                encode(ffmpeg, fps, (width, height), seconds, ["-vf", crop], path)
            paths.append(path)
    return [load_aus(path) for path in paths]


def load_stream(args, cache, ffmpeg, width, height, fps, tiles_x, tiles_y):
    if args.file:
        key = ("file", args.file)
        if key not in cache:
            cache[key] = [load_aus(args.file)]
        return cache[key]
    if tiles_x * tiles_y > 1:
        key = ("tiles", width, height, fps, tiles_x, tiles_y)
        if key not in cache:
            cache[key] = ensure_tile_streams(ffmpeg, width, height, fps, tiles_x, tiles_y)
        return cache[key]
    key = (width, height, fps)
    if key not in cache:
        path = ensure_stream(ffmpeg, width, height, fps)
        cache[key] = [load_aus(path)]
    return cache[key]


# --- lossless stills test source ---
#
# The picture is drawn here, in plain Python, so the PNGs sent as STILL carry the exact pixels
# the screen must end up with. The video is encoded from the same PNGs, with the ball overlaid
# by ffmpeg at the same integer positions, so the only difference the tablet sees between the
# video and the stills is what H.264 4:2:0 does to the colors.

FONT = {
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "B": ("####.", "#...#", "####.", "#...#", "#...#", "#...#", "####."),
    "C": (".####", "#....", "#....", "#....", "#....", "#....", ".####"),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "####.", "#....", "#....", "#....", "#####"),
    "F": ("#####", "#....", "####.", "#....", "#....", "#....", "#...."),
    "G": (".###.", "#...#", "#....", "#.###", "#...#", "#...#", ".###."),
    "H": ("#...#", "#...#", "#####", "#...#", "#...#", "#...#", "#...#"),
    "I": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "#####"),
    "J": ("..###", "...#.", "...#.", "...#.", "#..#.", "#..#.", ".##.."),
    "K": ("#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"),
    "L": ("#....", "#....", "#....", "#....", "#....", "#....", "#####"),
    "M": ("#...#", "##.##", "#.#.#", "#...#", "#...#", "#...#", "#...#"),
    "N": ("#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"),
    "O": (".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "Q": (".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "S": (".####", "#....", "#....", ".###.", "....#", "....#", "####."),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "W": ("#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"),
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "Y": ("#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."),
    "Z": ("#####", "....#", "...#.", "..#..", ".#...", "#....", "#####"),
    "0": (".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."),
    "1": ("..#..", ".##..", "..#..", "..#..", "..#..", "..#..", "#####"),
    "2": (".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"),
    "3": ("####.", "....#", "....#", ".###.", "....#", "....#", "####."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "5": ("#####", "#....", "####.", "....#", "....#", "#...#", ".###."),
    "6": (".###.", "#....", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "8": (".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "....#", ".###."),
    " ": (".....", ".....", ".....", ".....", ".....", ".....", "....."),
    ".": (".....", ".....", ".....", ".....", ".....", ".....", "..#.."),
    ",": (".....", ".....", ".....", ".....", ".....", "..#..", ".#..."),
    ":": (".....", "..#..", ".....", ".....", ".....", "..#..", "....."),
    "-": (".....", ".....", ".....", ".###.", ".....", ".....", "....."),
    "+": (".....", "..#..", "..#..", "#####", "..#..", "..#..", "....."),
    "/": ("....#", "...#.", "...#.", "..#..", ".#...", ".#...", "#...."),
    "#": (".#.#.", ".#.#.", "#####", ".#.#.", "#####", ".#.#.", ".#.#."),
    "(": ("...#.", "..#..", ".#...", ".#...", ".#...", "..#..", "...#."),
    ")": (".#...", "..#..", "...#.", "...#.", "...#.", "..#..", ".#..."),
    "!": ("..#..", "..#..", "..#..", "..#..", "..#..", ".....", "..#.."),
    "?": (".###.", "#...#", "....#", "...#.", "..#..", ".....", "..#.."),
}

BALL = 40


def fill_rect(buffer, width, height, x, y, rect_width, rect_height, color):
    left = max(0, x)
    right = min(width, x + rect_width)
    if right <= left:
        return
    row = bytes(color) * (right - left)
    size = (right - left) * 3
    for row_index in range(max(0, y), min(height, y + rect_height)):
        start = (row_index * width + left) * 3
        buffer[start:start + size] = row


def draw_text(buffer, width, height, x, y, text, color, scale=1):
    cursor = x
    for character in text:
        glyph = FONT.get(character.upper(), FONT["?"])
        for row_index, row in enumerate(glyph):
            for column_index, pixel in enumerate(row):
                if pixel == "#":
                    fill_rect(
                        buffer, width, height,
                        cursor + column_index * scale,
                        y + row_index * scale,
                        scale, scale, color,
                    )
        cursor += 6 * scale
    return cursor


def render_pattern(width, height):
    """White page, 1-px saturated lines, fine colored text and small saturated shapes."""
    buffer = bytearray(b"\xff" * (width * height * 3))
    colors = [
        (255, 0, 0), (0, 150, 0), (0, 0, 255), (220, 0, 220),
        (0, 170, 170), (200, 120, 0), (0, 0, 0),
    ]
    for column in range(0, width, 17):
        color = colors[(column // 17) % len(colors)]
        fill_rect(buffer, width, height, column + 3, 0, 1, height, color)
    for row in range(0, height, 23):
        color = colors[(row // 23 + 3) % len(colors)]
        fill_rect(buffer, width, height, 0, row + 5, width, 1, color)

    fill_rect(buffer, width, height, 0, 0, width, 46, (16, 42, 120))
    draw_text(buffer, width, height, 18, 12, "SIDETAB STILL TEST", (255, 255, 255), 3)
    draw_text(buffer, width, height, 18, 56, "PIXEL EXACT 1PX TEXT ABC 0123", (200, 0, 0))
    draw_text(buffer, width, height, 18, 72, "COLORED GLYPHS M W 8 9 !?", (0, 130, 0))
    draw_text(buffer, width, height, 18, 88, "H264 420 BLURS THE THIN COLORS", (0, 0, 200))
    draw_text(buffer, width, height, 18, 104, "THE PNG STILL RESTORES THEM", (190, 90, 0))

    for index in range(48):
        x = 18 + index * 13
        y = 132
        color = colors[index % len(colors)]
        fill_rect(buffer, width, height, x, y, 3, 3, color)
        fill_rect(buffer, width, height, x + 5, y, 7, 1, color)
        fill_rect(buffer, width, height, x + 5, y + 4, 1, 7, color)

    # 1-px diagonals and circles leave the most obvious chroma smear.
    for step in range(180):
        fill_rect(buffer, width, height, 24 + step, 190 + step, 1, 1, colors[step % 3])
    for angle_step in range(64):
        x = int(260 + 70 * math.cos(angle_step * math.pi / 32))
        y = int(300 + 70 * math.sin(angle_step * math.pi / 32))
        fill_rect(buffer, width, height, x, y, 1, 1, (255, 0, 180))

    # 1-px gray ramp, then saturated color steps: unsigned bytes make off-by-one obvious.
    for index in range(256):
        shade = index
        fill_rect(buffer, width, height, 20 + index * 2, 400, 2, 40, (shade, shade, shade))
    for index in range(64):
        red = min(255, index * 5)
        green = min(255, (64 - index) * 4)
        blue = 255 - min(255, index * 3)
        fill_rect(buffer, width, height, 20 + index * 6, 460, 6, 40, (red, green, blue))
    return buffer


def ball_image():
    size = BALL
    buffer = bytearray(size * size * 3)
    for y in range(size):
        for x in range(size):
            edge = 2
            if x < edge or y < edge or x >= size - edge or y >= size - edge:
                color = (0, 0, 0)
            elif x == size // 2 or y == size // 2:
                color = (255, 255, 255)
            else:
                color = (0, 200, 255)
            start = (y * size + x) * 3
            buffer[start:start + 3] = bytes(color)
    return buffer


def paste_ball(buffer, width, height, ball, ball_x, ball_y):
    left = max(0, ball_x)
    right = min(width, ball_x + BALL)
    if right <= left:
        return
    row_size = (right - left) * 3
    for row_index in range(max(0, ball_y), min(height, ball_y + BALL)):
        ball_offset = ((row_index - ball_y) * BALL + (left - ball_x)) * 3
        start = (row_index * width + left) * 3
        buffer[start:start + row_size] = ball[ball_offset:ball_offset + row_size]


def paste_ball_into(buffer, rect, ball, ball_x, ball_y):
    """Pastes the ball into a rectangle's own pixels, clipped to it."""
    x, y, width, height = rect
    left = max(x, ball_x)
    right = min(x + width, ball_x + BALL)
    top = max(y, ball_y)
    bottom = min(y + height, ball_y + BALL)
    if right <= left or bottom <= top:
        return
    row_size = (right - left) * 3
    for row in range(top, bottom):
        source = ((row - ball_y) * BALL + (left - ball_x)) * 3
        target = ((row - y) * width + (left - x)) * 3
        buffer[target:target + row_size] = ball[source:source + row_size]


def ball_positions(width, height, frames):
    x0 = max(40, min(160, width // 4))
    y0 = max(60, min(300, height // 3))
    span = max(1, width - x0 - BALL - x0)
    step_x = max(1, span // max(1, frames - 1))
    step_y = 2
    return [(x0 + index * step_x, y0 + index * step_y) for index in range(frames)]


def png_bytes(width, height, rgb):
    rows = bytearray()
    stride = width * 3
    for row in range(height):
        rows.append(0)
        rows += rgb[row * stride:(row + 1) * stride]

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data +
            struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n" +
        chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) +
        chunk(b"IDAT", zlib.compress(bytes(rows), 6)) +
        chunk(b"IEND", b"")
    )


def write_png(path, width, height, rgb):
    with open(path, "wb") as handle:
        handle.write(png_bytes(width, height, rgb))


H264_ARGS = [
    "-c:v", "libx264", "-profile:v", "high", "-preset", "veryfast", "-bf", "0",
    "-g", "30", "-x264-params", "aud=1", "-pix_fmt", "yuv420p", "-f", "h264",
]


def encode_looped_image(ffmpeg, image, fps, frames, path, crop=None):
    command = [ffmpeg, "-y", "-framerate", str(fps), "-loop", "1", "-i", image]
    if crop:
        command += ["-vf", "crop=%d:%d:%d:%d" % crop]
    command += ["-frames:v", str(frames)] + H264_ARGS + [path]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def encode_ball_overlay(ffmpeg, background, ball, fps, frames, path, positions, crop=None):
    start = positions[0]
    step_x = positions[1][0] - positions[0][0]
    step_y = positions[1][1] - positions[0][1]
    filters = "overlay=x='%d+n*%d':y='%d+n*%d':eval=frame" % (
        start[0], step_x, start[1], step_y,
    )
    if crop:
        filters += ",crop=%d:%d:%d:%d" % crop
    command = [
        ffmpeg, "-y",
        "-framerate", str(fps), "-loop", "1", "-i", background,
        "-framerate", str(fps), "-loop", "1", "-i", ball,
        "-filter_complex", "[0:v][1:v]" + filters + "[v]",
        "-map", "[v]", "-frames:v", str(frames),
    ] + H264_ARGS + [path]
    subprocess.run(command, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return path


def ensure_stills_source(ffmpeg, width, height, fps, tiles_x, tiles_y):
    """Builds (or reuses) the stills test source.

    Returns directory, base pixels, ball pixels, ball positions, phase frame counts and
    streams[phase][tile] lists of access units. Phases are base, anim, rest.
    """
    directory = os.path.join(
        tempfile.gettempdir(),
        "sidetab-stills-v%d-%dx%d-%d-%dx%d"
        % (STILL_VERSION, width, height, fps, tiles_x, tiles_y),
    )
    os.makedirs(directory, exist_ok=True)
    base_path = os.path.join(directory, "base.png")
    ball_path = os.path.join(directory, "ball.png")
    rest_path = os.path.join(directory, "rest.png")
    marker = os.path.join(directory, "done")

    base = render_pattern(width, height)
    ball = ball_image()
    if os.path.exists(marker):
        with open(marker) as handle:
            base_frames, anim_frames, rest_frames = (int(part) for part in handle.read().split())
    else:
        base_frames = max(1, round(3.0 * fps))
        anim_frames = max(2, round(2.0 * fps))
        rest_frames = max(1, round(3.0 * fps))
        positions = ball_positions(width, height, anim_frames)
        rest = bytearray(base)
        paste_ball(rest, width, height, ball, positions[-1][0], positions[-1][1])
        print("building stills test source in %s" % directory, flush=True)
        write_png(base_path, width, height, base)
        write_png(ball_path, BALL, BALL, ball)
        write_png(rest_path, width, height, rest)
        tile_w, tile_h = tile_grid(width, height, tiles_x, tiles_y)
        for row in range(tiles_y):
            for column in range(tiles_x):
                crop = (tile_w, tile_h, column * tile_w, row * tile_h)
                suffix = "%dx%d-%d-%d" % (tiles_x, tiles_y, column, row)
                encode_looped_image(ffmpeg, base_path, fps, base_frames,
                                    os.path.join(directory, "base-%s.h264" % suffix), crop)
                encode_ball_overlay(ffmpeg, base_path, ball_path, fps, anim_frames,
                                    os.path.join(directory, "anim-%s.h264" % suffix),
                                    positions, crop)
                encode_looped_image(ffmpeg, rest_path, fps, rest_frames,
                                    os.path.join(directory, "rest-%s.h264" % suffix), crop)
        with open(marker, "w") as handle:
            handle.write("%d %d %d\n" % (base_frames, anim_frames, rest_frames))
        print("stills test source ready", flush=True)
    positions = ball_positions(width, height, anim_frames)
    streams = []
    for name in ("base", "anim", "rest"):
        tile_streams = []
        for row in range(tiles_y):
            for column in range(tiles_x):
                suffix = "%dx%d-%d-%d" % (tiles_x, tiles_y, column, row)
                tile_streams.append(
                    load_aus(os.path.join(directory, "%s-%s.h264" % (name, suffix)))
                )
        streams.append(tile_streams)
    return directory, base, ball, positions, (base_frames, anim_frames, rest_frames), streams


class StillsSender:
    """Tracks settled blocks and sends DIRTY before changed pictures and STILL for quiet ones."""

    QUIET_SECONDS = 0.2

    def __init__(self, width, height, phases, base, ball, positions, streams, tiled):
        self.width = width
        self.height = height
        self.phases = phases
        self.base = base
        self.ball = ball
        self.positions = positions
        self.streams = streams
        self.tiled = tiled
        self.blocks_x = (width + STILL_BLOCK - 1) // STILL_BLOCK
        self.blocks_y = (height + STILL_BLOCK - 1) // STILL_BLOCK
        self.last_change = [[0.0] * self.blocks_x for _ in range(self.blocks_y)]
        self.settled = [[False] * self.blocks_x for _ in range(self.blocks_y)]
        self.phase = 0
        self.index = 0
        self.last_ball = None
        self.full_dirty = True
        self.stills_sent = 0
        self.dirty_sent = 0
        self.keyframes = 0
        self.keyframe_pending = False
        self.last_phase_name = None

    def request_keyframe(self):
        self.keyframe_pending = True

    def tick(self, conn, now, pts):
        frames = self.phases[self.phase]
        name = ("base", "anim", "rest")[self.phase]
        if name != self.last_phase_name:
            print("phase %s at %.2fs" % (name, time.time()), flush=True)
            self.last_phase_name = name
        keyframe = self.keyframe_pending
        self.keyframe_pending = False
        if keyframe and name == "anim":
            # The first frame of the animated phase is a keyframe; restart the path there.
            self.index = 0
            self.last_ball = None
            self.full_dirty = True
        if name == "base":
            ball = None
        elif name == "anim":
            ball = self.positions[min(self.index, len(self.positions) - 1)]
        else:
            ball = self.positions[-1]

        dirty = []
        if self.full_dirty:
            dirty = [(0, 0, self.width, self.height)]
        else:
            if self.last_ball is not None and ball != self.last_ball:
                dirty.append(self.block_rect(*self.last_ball))
            if ball is not None and ball != self.last_ball:
                dirty.append(self.block_rect(*ball))
        if dirty:
            self.send_dirty(conn, pts, dirty)
            for rect in dirty:
                self.mark(rect, now)
        self.full_dirty = False
        self.last_ball = ball

        # A static phase's first frame shows the same picture, so a keyframe request is answered
        # with it and no DIRTY.
        index = 0 if keyframe else self.index
        tile_streams = self.streams[self.phase]
        if self.tiled:
            mask = (1 << len(tile_streams)) - 1
            for tile, stream in enumerate(tile_streams):
                payload, is_keyframe = stream[min(index, len(stream) - 1)]
                if tile == 0 and is_keyframe:
                    self.keyframes += 1
                send(conn, TILE, struct.pack(">QBBB", pts, 1 if is_keyframe else 0, tile, mask) + payload)
        else:
            stream = tile_streams[0]
            payload, is_keyframe = stream[min(index, len(stream) - 1)]
            if is_keyframe:
                self.keyframes += 1
            send(conn, FRAME, struct.pack(">QB", pts, 1 if is_keyframe else 0) + payload)

        self.send_stills(conn, now, pts, ball)
        self.index += 1
        if self.index >= frames:
            self.index = 0
            self.phase = (self.phase + 1) % len(self.phases)

    def block_rect(self, ball_x, ball_y):
        x0 = max(0, (ball_x // STILL_BLOCK) * STILL_BLOCK)
        y0 = max(0, (ball_y // STILL_BLOCK) * STILL_BLOCK)
        x1 = min(self.width, ((ball_x + BALL + STILL_BLOCK - 1) // STILL_BLOCK) * STILL_BLOCK)
        y1 = min(self.height, ((ball_y + BALL + STILL_BLOCK - 1) // STILL_BLOCK) * STILL_BLOCK)
        return (x0, y0, x1 - x0, y1 - y0)

    def mark(self, rect, now):
        x, y, rect_width, rect_height = rect
        for block_y in range(y // STILL_BLOCK, (y + rect_height - 1) // STILL_BLOCK + 1):
            for block_x in range(x // STILL_BLOCK, (x + rect_width - 1) // STILL_BLOCK + 1):
                if block_y >= self.blocks_y or block_x >= self.blocks_x:
                    continue
                self.last_change[block_y][block_x] = now
                self.settled[block_y][block_x] = False

    def send_dirty(self, conn, pts, rects):
        payload = struct.pack(">QH", pts, len(rects))
        for rect in rects:
            payload += struct.pack(">HHHH", *rect)
        send(conn, DIRTY, payload)
        self.dirty_sent += 1

    def send_stills(self, conn, now, pts, ball):
        for block_y in range(self.blocks_y):
            block_x = 0
            while block_x < self.blocks_x:
                quiet = (
                    not self.settled[block_y][block_x] and
                    now - self.last_change[block_y][block_x] >= self.QUIET_SECONDS
                )
                if not quiet:
                    block_x += 1
                    continue
                start = block_x
                while block_x < self.blocks_x and (
                    not self.settled[block_y][block_x] and
                    now - self.last_change[block_y][block_x] >= self.QUIET_SECONDS
                ):
                    block_x += 1
                rect = self.row_run(start, block_x, block_y)
                if rect is None:
                    continue
                self.send_still(conn, pts, ball, rect)
                for column in range(start, block_x):
                    self.settled[block_y][column] = True

    def row_run(self, start_block, end_block, block_y):
        left = start_block * STILL_BLOCK
        top = block_y * STILL_BLOCK
        right = min(self.width, end_block * STILL_BLOCK)
        bottom = min(self.height, (block_y + 1) * STILL_BLOCK)
        if right <= left or bottom <= top:
            return None
        return (left, top, right - left, bottom - top)

    def send_still(self, conn, pts, ball, rect):
        x, y, width, height = rect
        image = bytearray(width * height * 3)
        stride = self.width * 3
        for row in range(height):
            source = ((y + row) * self.width + x) * 3
            image[row * width * 3:(row + 1) * width * 3] = self.base[source:source + width * 3]
        if ball is not None:
            paste_ball_into(image, rect, self.ball, ball[0], ball[1])
        send(
            conn,
            STILL,
            struct.pack(">QHHHHB", pts, x, y, width, height, STILL_FORMAT_PNG) +
            png_bytes(width, height, image),
        )
        self.stills_sent += 1



def serve_client(conn, args, cache, ffmpeg):
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    conn.settimeout(10)
    inbox = [b""]
    kind, length = struct.unpack(">BI", recv_exact(conn, 5, inbox))
    hello = json.loads(recv_exact(conn, length, inbox).decode())
    if kind != HELLO:
        raise ValueError("first message was not HELLO (0x%02x)" % kind)
    print("HELLO", hello, flush=True)

    if args.size:
        width, height, fps, tiles_x, tiles_y = parse_size(args.size, args.fps, hello)
    else:
        width, height, fps, tiles_x, tiles_y = choose_stream(hello, args.prefer, args.fps)
    if args.tiles:
        tiles_x, tiles_y = parse_tiles(args.tiles)
    tiled = tiles_x * tiles_y > 1
    if tiled and args.file:
        raise SystemExit("--file does not work with tiles")
    print(
        "stream %dx%d @ %d fps tiles %dx%d (prefer=%s desired=%d)"
        % (width, height, fps, tiles_x, tiles_y, args.prefer, args.fps),
        flush=True,
    )

    sender = None
    if args.stills:
        directory, base, ball, positions, frames, still_streams = ensure_stills_source(
            ffmpeg, width, height, fps, tiles_x, tiles_y
        )
        sender = StillsSender(
            width, height, frames, base, ball, positions, still_streams, tiled
        )
        print("stills source %s" % directory, flush=True)
        streams = still_streams[0]
    else:
        streams = load_stream(args, cache, ffmpeg, width, height, fps, tiles_x, tiles_y)
    if not streams or not streams[0]:
        raise ValueError("no access units for %dx%d" % (width, height))
    if tiled:
        lengths = {len(stream) for stream in streams}
        if len(lengths) != 1:
            raise ValueError("tiles have different lengths: %s" % sorted(lengths))
        print("tile %dx%d" % tile_grid(width, height, tiles_x, tiles_y), flush=True)
    count = len(streams[0])
    mask = (1 << len(streams)) - 1
    if args.delay_config > 0:
        # A slow engine start: nothing goes out between HELLO and CONFIG until this elapses.
        print("delaying CONFIG by %.1fs" % args.delay_config, flush=True)
        time.sleep(args.delay_config)

    config = {
        "protocol": 1,
        "codec": "h264",
        "widthPx": width,
        "heightPx": height,
        "fps": fps,
        "host": "fakehost",
    }
    if tiled:
        config["tilesX"] = tiles_x
        config["tilesY"] = tiles_y
    send(conn, CONFIG, json.dumps(config).encode())
    print("CONFIG", config, flush=True)

    conn.settimeout(None)
    index, start, sent, keyframes, last_report = 0, time.time(), 0, 0, time.time()
    pace_start, pace_sent = start, 0
    last_ping, rtts = 0.0, []
    dead = None
    deadline = start + args.seconds if args.seconds > 0 else None
    received = 0
    moves = 0
    switched = False

    while deadline is None or time.time() < deadline:
        now = time.time()
        if args.then_size and not switched and now - start >= args.then_after:
            switched = True
            width, height, fps, tiles_x, tiles_y = parse_size(args.then_size, args.fps, hello)
            if args.then_tiles:
                tiles_x, tiles_y = parse_tiles(args.then_tiles)
            tiled = tiles_x * tiles_y > 1
            streams = load_stream(args, cache, ffmpeg, width, height, fps, tiles_x, tiles_y)
            count = len(streams[0])
            mask = (1 << len(streams)) - 1
            config = {
                "protocol": 1,
                "codec": "h264",
                "widthPx": width,
                "heightPx": height,
                "fps": fps,
                "host": "fakehost",
            }
            if tiled:
                config["tilesX"] = tiles_x
                config["tilesY"] = tiles_y
            send(conn, CONFIG, json.dumps(config).encode())
            print("CONFIG again", config, flush=True)
            index, pace_sent, pace_start = 0, 0, time.time()
        due = pace_start + pace_sent / fps
        if time.time() < due:
            wait = min(due - time.time(), 0.005)
            if wait > 0:
                time.sleep(wait)
        if time.time() >= due:
            pts = int(pace_sent * 1_000_000 / fps)
            if sender is not None:
                sender.tick(conn, time.time(), pts)
                keyframes = sender.keyframes
            else:
                keyframe = streams[0][index][1]
                if tiled:
                    for tile, stream in enumerate(streams):
                        payload, keyframe = stream[index]
                        header = struct.pack(">QBBB", pts, 1 if keyframe else 0, tile, mask)
                        send(conn, TILE, header + payload)
                    if index == 0:
                        print("first TILE set: tiles=%d bytes=%d"
                              % (len(streams), sum(len(s[index][0]) for s in streams)), flush=True)
                else:
                    payload, keyframe = streams[0][index]
                    send(conn, FRAME, struct.pack(">QB", pts, 1 if keyframe else 0) + payload)
                    if index == 0:
                        print("first FRAME: keyframe=%s bytes=%d" % (keyframe, len(payload)), flush=True)
                index = (index + 1) % count
                if keyframe:
                    keyframes += 1
            sent += 1
            pace_sent += 1

        if now - last_ping >= 1.0:
            last_ping = now
            ping_at = time.time()
            send(conn, HOST_PING, struct.pack(">Q", int(ping_at * 1e6)))

        readable, _, _ = select.select([conn], [], [], 0)
        if not readable:
            continue
        try:
            kind, length = struct.unpack(">BI", recv_exact(conn, 5, inbox))
            payload = recv_exact(conn, length, inbox)
        except (socket.timeout, BlockingIOError):
            continue
        except EOFError:
            dead = "tablet closed the connection"
            break
        received += 1
        if kind == PING:
            send(conn, HOST_PONG, payload)
        elif kind == PONG:
            echoed = struct.unpack(">Q", payload[:8])[0]
            rtts.append(time.time() * 1e6 - echoed)
        elif kind == KEYFRAME_REQUEST:
            print("KEYFRAME_REQUEST at %.2fs" % (time.time() - start), flush=True)
            if sender is not None:
                sender.request_keyframe()
        elif kind == POINTER:
            phase, x, y = struct.unpack(">Bff", payload)
            if phase == 0:
                print("POINTER down %.3f,%.3f" % (x, y), flush=True)
            elif phase == 1:
                moves += 1
            elif phase == 2:
                print("POINTER up %.3f,%.3f" % (x, y), flush=True)
        elif kind == SCROLL:
            print("SCROLL %.1f,%.1f" % struct.unpack(">ff", payload), flush=True)
        elif kind == RIGHT_CLICK:
            print("RIGHT_CLICK %.3f,%.3f" % struct.unpack(">ff", payload), flush=True)

        if time.time() - last_report >= 1.0:
            last_report = time.time()
            elapsed = last_report - start
            # The ping timestamp precedes any blocking write, so the minimum is the honest RTT.
            rtt = ("%.1f ms" % (min(rtts[-10:]) / 1000.0)) if rtts else "n/a"
            line = ("sent=%d keyframes=%d fps=%.1f received=%d moves=%d rtt=%s"
                    % (sent, keyframes, sent / elapsed, received, moves, rtt))
            if sender is not None:
                line += " stills=%d dirty=%d" % (sender.stills_sent, sender.dirty_sent)
            print(line, flush=True)

    send(conn, BYE, json.dumps({"reason": "fake host done"}).encode())
    print("done: %s" % (dead or "timed out"), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7880)
    parser.add_argument("--size", default=None, help="force the stream size, for example 1280x800")
    parser.add_argument("--tiles", default=None, help="split the stream into a grid, for example 2x2")
    parser.add_argument("--prefer", choices=("sharpness", "smoothness"), default="sharpness")
    parser.add_argument("--fps", type=int, default=60, help="desired fps, capped by the mode")
    parser.add_argument("--file", default=None, help="use this H.264 file instead of ffmpeg testsrc")
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg") or "ffmpeg")
    parser.add_argument("--seconds", type=float, default=0, help="0 loops until stopped")
    parser.add_argument("--then-size", default=None, help="send a second CONFIG of this size after --then-after seconds")
    parser.add_argument("--then-after", type=float, default=5.0, help="seconds before --then-size")
    parser.add_argument("--then-tiles", default=None, help="grid for the second CONFIG, for example 2x2")
    parser.add_argument("--stills", action="store_true",
                        help="test lossless stills: a pixel-exact pattern, STILL and DIRTY messages")
    parser.add_argument("--delay-config", type=float, default=0.0,
                        help="wait this many seconds between HELLO and CONFIG")
    parser.add_argument("--once", action="store_true", help="exit after the first client")
    args = parser.parse_args()

    if args.stills and (args.file or args.then_size):
        parser.error("--stills does not combine with --file or --then-size")

    cache = {}

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind((args.host, args.port))
    listener.listen(1)
    print("listening on %s:%d" % (args.host, args.port), flush=True)

    try:
        while True:
            conn, peer = listener.accept()
            print("client %s:%d" % peer, flush=True)
            try:
                serve_client(conn, args, cache, args.ffmpeg)
            except Exception as error:
                print("client error: %s" % error, flush=True)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
            if args.once:
                break
    except KeyboardInterrupt:
        pass
    finally:
        listener.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
