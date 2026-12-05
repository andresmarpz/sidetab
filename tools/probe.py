#!/usr/bin/env python3
"""Headless Sidetab wire-protocol client: tests the engine without a tablet.

Usage: python3 tools/probe.py [--host 127.0.0.1] [--port 7878] [--seconds 5]
                              [--size 1920x1200] [--out /tmp/probe.h264] [--png /tmp/probe.png]
                              [--tap 0.5,0.5] [--modes '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]']

Connects, sends HELLO, prints CONFIG, collects FRAMEs to an Annex-B file (or one file per tile
for a tiled stream), answers host PINGs, sends its own PINGs, checks the frame rules from
docs/protocol.md, and (if ffmpeg is installed) decodes the last frame to a PNG. For a tiled
stream the tiles are stitched back into one PNG. Exit code 0 means the stream was valid.
"""
import argparse, json, os, shutil, socket, struct, subprocess, sys, time

FRAME, TILE = 0x82, 0x83


def recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise EOFError("connection closed")
        buf += chunk
    return buf


def send(s, t, payload=b""):
    s.sendall(struct.pack(">BI", t, len(payload)) + payload)


def nal_types(data):
    types, i = [], 0
    while True:
        i = data.find(b"\x00\x00\x01", i)
        if i < 0 or i + 3 >= len(data):
            return types
        types.append(data[i + 3] & 0x1F)
        i += 3


def popcount(value):
    return bin(value).count("1")


def tile_path(base, index):
    stem, ext = os.path.splitext(base)
    return "%s.tile%d%s" % (stem, index, ext or ".h264")


def decode_tile(annexb, png):
    r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", annexb,
                        "-update", "1", "-frames:v", "100000", png],
                       capture_output=True, text=True)
    return r


def stitch(tile_pngs, tiles_x, tiles_y, out):
    inputs = []
    for path in tile_pngs:
        inputs += ["-i", path]
    if len(tile_pngs) == 1:
        return subprocess.run(["ffmpeg", "-loglevel", "error", "-y"] + inputs + [out],
                              capture_output=True, text=True)
    parts, labels = [], []
    for row in range(tiles_y):
        ids = [str(row * tiles_x + column) for column in range(tiles_x)]
        if tiles_x == 1:
            labels.append(ids[0])
            continue
        parts.append("".join("[%s]" % i for i in ids) + "hstack=inputs=%d[r%d]" % (tiles_x, row))
        labels.append("r%d" % row)
    if tiles_y == 1:
        final = labels[0]
    else:
        parts.append("".join("[%s]" % label for label in labels) + "vstack=inputs=%d[out]" % tiles_y)
        final = "out"
    command = ["ffmpeg", "-loglevel", "error", "-y"] + inputs + [
        "-filter_complex", ";".join(parts), "-map", "[%s]" % final, out]
    return subprocess.run(command, capture_output=True, text=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7878)
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--size", default="1920x1200")
    ap.add_argument("--out", default="/tmp/sidetab-probe.h264")
    ap.add_argument("--png", default="/tmp/sidetab-probe.png")
    ap.add_argument("--tap", default=None, help="x,y normalized: send a tap after 1s")
    ap.add_argument("--modes", default=None, help="JSON array used as HELLO modes")
    a = ap.parse_args()
    w, h = map(int, a.size.split("x"))

    s = socket.create_connection((a.host, a.port), timeout=5)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    hello = {"protocol": 1, "device": "probe", "widthPx": w, "heightPx": h,
             "densityDpi": 240, "maxFps": 60}
    if a.modes:
        hello["modes"] = json.loads(a.modes)
    send(s, 0x01, json.dumps(hello).encode())

    frames, keyframes, total, ok = 0, 0, 0, True

    def fail(message):
        nonlocal ok
        print("ERROR:", message)
        ok = False

    first_checked, rtts = False, []
    config = None
    tiles_x, tiles_y = 1, 1
    start = time.time()
    last_ping = 0.0
    tapped = False
    handles = {}
    tile_info = {}
    sets = 0
    full_sets = 0
    partial_sets = 0
    set_pts = None
    set_mask = None
    set_indices = []
    last_set_incomplete = None

    def close_handles():
        for handle in handles.values():
            handle.close()
        handles.clear()

    def close_set(final=False):
        nonlocal sets, full_sets, partial_sets, last_set_incomplete
        if set_pts is None:
            return
        sets += 1
        if set_mask == (1 << (tiles_x * tiles_y)) - 1:
            full_sets += 1
        else:
            partial_sets += 1
        # A set still in flight when the probe stops is expected to be short.
        if not final and len(set_indices) != popcount(set_mask):
            last_set_incomplete = (set_pts, set_mask, len(set_indices))

    frames_write = None

    while time.time() - start < a.seconds:
        now = time.time()
        if now - last_ping > 1:
            send(s, 0x06, struct.pack(">Q", int(now * 1e6)))
            last_ping = now
        if a.tap and not tapped and now - start > 1:
            x, y = map(float, a.tap.split(","))
            send(s, 0x02, struct.pack(">Bff", 0, x, y))
            send(s, 0x02, struct.pack(">Bff", 2, x, y))
            tapped = True
        try:
            s.settimeout(0.5)
            t, n = struct.unpack(">BI", recv_exact(s, 5))
            s.settimeout(5)
            p = recv_exact(s, n)
        except socket.timeout:
            continue
        if t == 0x81:
            config = json.loads(p)
            tiles_x = int(config.get("tilesX", 1))
            tiles_y = int(config.get("tilesY", 1))
            print("CONFIG", config)
            if a.modes and (tiles_x * tiles_y) > 1:
                print("tiled stream: %dx%d, %dx%d total" % (
                    tiles_x, tiles_y, config.get("widthPx"), config.get("heightPx")))
                if frames_write:
                    frames_write.close()
                    frames_write = None
        elif t == FRAME:
            if tiles_x * tiles_y > 1:
                fail("FRAME 0x82 in a tiled stream")
                continue
            pts, flags = struct.unpack(">QB", p[:9])
            data = p[9:]
            frames += 1
            total += len(data)
            if flags & 1:
                keyframes += 1
            if not first_checked:
                first_checked = True
                types = nal_types(data)
                print("first frame: keyframe=%s nal_types=%s bytes=%d" % (bool(flags & 1), types[:6], len(data)))
                if not (flags & 1) or types[:2] != [7, 8] or not data.startswith(b"\x00\x00\x00\x01"):
                    fail("first frame must be a keyframe starting with 00000001 SPS PPS")
            if frames_write is None:
                frames_write = open(a.out, "wb")
            frames_write.write(data)
        elif t == TILE:
            if tiles_x * tiles_y == 1:
                fail("TILE 0x83 in an untiled stream")
                continue
            if len(p) < 11:
                fail("TILE payload too short")
                continue
            pts, flags, index, mask = struct.unpack(">QBBB", p[:11])
            data = p[11:]
            count = tiles_x * tiles_y
            if index >= count:
                fail("tile index %d out of range for %dx%d" % (index, tiles_x, tiles_y))
                continue
            if not (mask & (1 << index)):
                fail("tile %d is missing from its own mask 0x%02x" % (index, mask))
            info = tile_info.setdefault(index, {"frames": 0, "keys": 0, "checked": False})
            info["frames"] += 1
            total += len(data)
            if flags & 1:
                info["keys"] += 1
            if not info["checked"]:
                info["checked"] = True
                types = nal_types(data)
                if not (flags & 1) or types[:2] != [7, 8] or not data.startswith(b"\x00\x00\x00\x01"):
                    fail("tile %d: first message must be a keyframe starting with 00000001 SPS PPS (got keyframe=%s types=%s)"
                         % (index, bool(flags & 1), types[:4]))
            if pts != set_pts:
                close_set()
                set_pts, set_mask, set_indices = pts, mask, []
            elif mask != set_mask:
                fail("tile %d changed the mask for pts %d (0x%02x != 0x%02x)" % (index, pts, mask, set_mask))
            if set_indices and index <= set_indices[-1]:
                fail("tile %d arrived after %d for pts %d (must ascend)" % (index, set_indices[-1], pts))
            if index in set_indices:
                fail("tile %d sent twice for pts %d" % (index, pts))
            set_indices.append(index)
            if len(set_indices) == popcount(mask):
                close_set()
                set_pts, set_mask, set_indices = None, None, []
            handle = handles.get(index)
            if handle is None:
                handle = open(tile_path(a.out, index), "wb")
                handles[index] = handle
            handle.write(data)
        elif t == 0x86:
            (sent,) = struct.unpack(">Q", p)
            rtts.append((time.time() * 1e6 - sent) / 1000)
        elif t == 0x88:
            send(s, 0x07, p)
        elif t == 0x87:
            print("BYE", p.decode())
            break
        else:
            print("unknown type 0x%02x len %d" % (t, n))
    s.close()
    if frames_write:
        frames_write.close()
    close_handles()
    el = time.time() - start

    tiled = tiles_x * tiles_y > 1
    if tiled:
        close_set(final=True)
        print("tiles: " + " ".join(
            "#%d %d frames %d keys" % (i, tile_info.get(i, {}).get("frames", 0), tile_info.get(i, {}).get("keys", 0))
            for i in range(tiles_x * tiles_y)))
        print("sets=%d full=%d partial=%d" % (sets, full_sets, partial_sets))
        if last_set_incomplete:
            fail("incomplete set pts=%d mask=0x%02x (%d of %d tiles)"
                 % (last_set_incomplete[0], last_set_incomplete[1],
                    last_set_incomplete[2], popcount(last_set_incomplete[1])))
        if sets < 2:
            fail("expected several sets, got %d" % sets)
        if total == 0:
            fail("no TILE payloads")
        if not all(tile_info.get(i, {}).get("keys", 0) for i in range(tiles_x * tiles_y)):
            fail("some tile never got a keyframe")
    else:
        print("frames=%d keyframes=%d avg_fps=%.1f mbps=%.2f rtt_ms=%s" % (
            frames, keyframes, frames / el, total * 8 / el / 1e6,
            ("%.1f" % (sum(rtts) / len(rtts))) if rtts else "n/a"))
        if config is None or frames == 0:
            fail("no CONFIG or no frames")

    if config is None:
        fail("no CONFIG")
    if ok and shutil.which("ffmpeg"):
        if tiled:
            pngs = []
            for index in range(tiles_x * tiles_y):
                path = tile_path(a.out, index)
                png = tile_path(a.png, index)
                if not os.path.exists(path) or os.path.getsize(path) == 0:
                    fail("tile %d has no data" % index)
                    break
                r = decode_tile(path, png)
                if r.returncode != 0:
                    fail("ffmpeg could not decode tile %d: %s" % (index, r.stderr[-300:]))
                    break
                pngs.append(png)
            if ok and len(pngs) == tiles_x * tiles_y:
                r = stitch(pngs, tiles_x, tiles_y, a.png)
                if r.returncode != 0:
                    fail("ffmpeg could not stitch tiles: %s" % r.stderr[-300:])
                else:
                    print("stitched %dx%d tiles ->" % (tiles_x, tiles_y), a.png)
        else:
            r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", a.out,
                                "-update", "1", "-frames:v", "100000", a.png],
                               capture_output=True, text=True)
            if r.returncode != 0:
                fail("ffmpeg could not decode: %s" % r.stderr[-500:])
            else:
                print("decoded last frame ->", a.png)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
