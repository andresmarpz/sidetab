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
    adb reverse tcp:7878 tcp:7880
"""
import argparse
import json
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

HELLO, POINTER, SCROLL, RIGHT_CLICK, KEYFRAME_REQUEST, PING, PONG = 1, 2, 3, 4, 5, 6, 7
CONFIG, FRAME, TILE, HOST_PONG, BYE, HOST_PING = 0x81, 0x82, 0x83, 0x86, 0x87, 0x88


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
            sent += 1
            pace_sent += 1
            if keyframe:
                keyframes += 1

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
            print("sent=%d keyframes=%d fps=%.1f received=%d moves=%d rtt=%s"
                  % (sent, keyframes, sent / elapsed, received, moves, rtt), flush=True)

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
    parser.add_argument("--delay-config", type=float, default=0.0,
                        help="wait this many seconds between HELLO and CONFIG")
    parser.add_argument("--once", action="store_true", help="exit after the first client")
    args = parser.parse_args()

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
