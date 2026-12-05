#!/usr/bin/env python3
"""Headless Sidetab wire-protocol client: tests the engine without a tablet.

Usage: python3 tools/probe.py [--host 127.0.0.1] [--port 7878] [--seconds 5]
                              [--size 1920x1200] [--out /tmp/probe.h264] [--png /tmp/probe.png]
                              [--stills] [--tap 0.5,0.5]
                              [--modes '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]']

Connects, sends HELLO, prints CONFIG, collects FRAMEs to an Annex-B file (or one file per tile
for a tiled stream), answers host PINGs, sends its own PINGs, checks the frame rules from
docs/protocol.md, validates STILL/DIRTY when --stills is enabled, and (if ffmpeg is installed)
decodes the last frame to a PNG (composited with the stills overlay when --stills is used).
Exit code 0 means the stream was valid.
"""
import argparse, io, json, os, shutil, socket, struct, subprocess, sys, time

try:
    from PIL import Image
except ImportError:
    Image = None

FRAME, TILE, STILL, DIRTY = 0x82, 0x83, 0x84, 0x85
BLOCK_SIZE = 64
PNG_SIG = b"\x89PNG\r\n\x1a\n"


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


def validate_block_rect(x, y, w, h, stream_w, stream_h, label):
    if x % BLOCK_SIZE != 0 or y % BLOCK_SIZE != 0:
        return "%s rect (%d,%d,%d,%d) origin is not 64px aligned" % (label, x, y, w, h)
    if w <= 0 or h <= 0:
        return "%s rect (%d,%d,%d,%d) has non-positive size" % (label, x, y, w, h)
    if x + w > stream_w or y + h > stream_h:
        return "%s rect (%d,%d,%d,%d) exceeds stream %dx%d" % (label, x, y, w, h, stream_w, stream_h)
    if (w % BLOCK_SIZE != 0 and x + w != stream_w) or (h % BLOCK_SIZE != 0 and y + h != stream_h):
        return "%s rect (%d,%d,%d,%d) edge is not 64px aligned or clamped to %dx%d" % (
            label, x, y, w, h, stream_w, stream_h)
    return None


def parse_png_dimensions(data):
    if len(data) < 33 or not data.startswith(PNG_SIG):
        return None
    chunk_len, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_len != 13 or chunk_type != b"IHDR":
        return None
    w, h = struct.unpack(">II", data[16:24])
    return (w, h)


def decode_tile(annexb, png):
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", annexb,
                           "-update", "1", "-frames:v", "100000", png],
                          capture_output=True, text=True)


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


def decode_png_rgb_ffmpeg(png_bytes, expected_w, expected_h):
    r = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "png_pipe", "-i", "pipe:0",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        input=png_bytes,
        capture_output=True,
    )
    if r.returncode != 0:
        return None, r.stderr.decode("utf-8", errors="replace")[-300:]
    expected = expected_w * expected_h * 3
    if len(r.stdout) != expected:
        return None, "decoded %d bytes != expected %d (%dx%dx3)" % (
            len(r.stdout), expected, expected_w, expected_h)
    return r.stdout, None


def composite_overlay(base_png, out_png, stream_w, stream_h, block_owner, still_store):
    active_ids = set()
    for row in block_owner:
        for cell in row:
            if cell is not None:
                active_ids.add(cell[1])
    if not active_ids:
        return None

    if Image is not None:
        base = Image.open(base_png).convert("RGB")
        if base.size != (stream_w, stream_h):
            return "base video PNG size %s != stream %dx%d" % (base.size, stream_w, stream_h)
        decoded = {}
        for sid in active_ids:
            sx, sy, sw, sh, png_bytes = still_store[sid]
            img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
            if img.size != (sw, sh):
                return "STILL PNG decoded size %s != %dx%d" % (img.size, sw, sh)
            decoded[sid] = img
        for row_idx, row in enumerate(block_owner):
            by = row_idx * BLOCK_SIZE
            bh = min(BLOCK_SIZE, stream_h - by)
            for col_idx, cell in enumerate(row):
                if cell is None:
                    continue
                _, sid = cell
                sx, sy, _, _, _ = still_store[sid]
                bx = col_idx * BLOCK_SIZE
                bw = min(BLOCK_SIZE, stream_w - bx)
                crop = decoded[sid].crop((bx - sx, by - sy, bx - sx + bw, by - sy + bh))
                base.paste(crop, (bx, by))
        base.save(out_png, "PNG")
        return None

    r = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", base_png,
         "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True,
    )
    if r.returncode != 0:
        return "ffmpeg base decode failed: %s" % r.stderr.decode("utf-8", errors="replace")[-300:]
    if len(r.stdout) != stream_w * stream_h * 3:
        return "base video RGB size %d != %dx%dx3" % (len(r.stdout), stream_w, stream_h)
    canvas = bytearray(r.stdout)

    decoded = {}
    for sid in active_ids:
        sx, sy, sw, sh, png_bytes = still_store[sid]
        raw, err = decode_png_rgb_ffmpeg(png_bytes, sw, sh)
        if err:
            return "STILL PNG decode failed: %s" % err
        decoded[sid] = raw

    stride = stream_w * 3
    for row_idx, row in enumerate(block_owner):
        by = row_idx * BLOCK_SIZE
        bh = min(BLOCK_SIZE, stream_h - by)
        for col_idx, cell in enumerate(row):
            if cell is None:
                continue
            _, sid = cell
            sx, sy, sw, _, _ = still_store[sid]
            src = decoded[sid]
            src_stride = sw * 3
            bx = col_idx * BLOCK_SIZE
            bw = min(BLOCK_SIZE, stream_w - bx)
            row_bytes = bw * 3
            src_x_off = (bx - sx) * 3
            dst_x_off = bx * 3
            for dy in range(bh):
                s_off = (by - sy + dy) * src_stride + src_x_off
                d_off = (by + dy) * stride + dst_x_off
                canvas[d_off:d_off + row_bytes] = src[s_off:s_off + row_bytes]

    enc = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", "%dx%d" % (stream_w, stream_h), "-i", "pipe:0", "-frames:v", "1", out_png],
        input=bytes(canvas),
        capture_output=True,
    )
    if enc.returncode != 0:
        return "ffmpeg composite PNG encode failed: %s" % enc.stderr.decode("utf-8", errors="replace")[-300:]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7878)
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--size", default="1920x1200")
    ap.add_argument("--out", default="/tmp/sidetab-probe.h264")
    ap.add_argument("--png", default="/tmp/sidetab-probe.png")
    ap.add_argument("--video-png", default=None, help="optional path to save un-composited video PNG")
    ap.add_argument("--stills", action="store_true", help='send "stills":["png"] in HELLO and validate/composite stills')
    ap.add_argument("--tap", default=None, help="x,y normalized: send a tap after 1s")
    ap.add_argument("--modes", default=None, help="JSON array used as HELLO modes")
    ap.add_argument("--keyframe-request-at", type=float, default=None,
                    help="send KEYFRAME_REQUEST (0x05) at N seconds and assert a full keyframe arrives within 500 ms")
    ap.add_argument("--expect-configs", type=int, default=1,
                    help="minimum number of CONFIG messages expected")
    a = ap.parse_args()
    w, h = map(int, a.size.split("x"))

    s = socket.create_connection((a.host, a.port), timeout=5)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    hello = {"protocol": 1, "device": "probe", "widthPx": w, "heightPx": h,
             "densityDpi": 240, "maxFps": 60}
    if a.modes:
        hello["modes"] = json.loads(a.modes)
    if a.stills:
        hello["stills"] = ["png"]
    send(s, 0x01, json.dumps(hello).encode())

    frames, keyframes, total, ok = 0, 0, 0, True

    def fail(message):
        nonlocal ok
        print("ERROR:", message)
        ok = False

    first_checked, rtts = False, []
    config = None
    configs_seen = 0
    stream_w, stream_h = 0, 0
    tiles_x, tiles_y = 1, 1
    start = time.time()
    last_ping = 0.0
    tapped = False
    kr_sent_at = None
    kr_satisfied_ms = None
    handles = {}
    tile_info = {}
    sets = 0
    full_sets = 0
    partial_sets = 0
    set_pts = None
    set_mask = None
    set_indices = []
    set_all_keyframes = True
    set_all_sps_pps = True
    set_dirty = None
    prev_set_pts = None
    prev_frame_pts = None
    last_set_incomplete = None
    config_first_set_checked = True
    bye_reason = None

    grid_cols, grid_rows = 0, 0
    block_owner = []
    still_store = {}
    still_refs = {}
    next_still_id = 1
    pending_dirty = None
    still_msgs = 0
    still_bytes = 0
    dirty_msgs = 0
    dirty_rects_total = 0
    still_timestamps = []
    dirty_log = []
    last_video_before_first_still = None
    first_still_at = None
    first_still_latency_ms = None

    def reset_overlay(width, height):
        nonlocal grid_cols, grid_rows, block_owner, still_store, still_refs, pending_dirty, set_dirty
        grid_cols = (width + BLOCK_SIZE - 1) // BLOCK_SIZE
        grid_rows = (height + BLOCK_SIZE - 1) // BLOCK_SIZE
        block_owner = [[None] * grid_cols for _ in range(grid_rows)]
        still_store = {}
        still_refs = {}
        pending_dirty = None
        set_dirty = None

    def clear_cell(row, col):
        cell = block_owner[row][col]
        if cell is None:
            return
        _, sid = cell
        block_owner[row][col] = None
        remaining = still_refs.get(sid, 0) - 1
        if remaining <= 0:
            still_refs.pop(sid, None)
            still_store.pop(sid, None)
        else:
            still_refs[sid] = remaining

    def apply_still(s_pts, x, y, rw, rh, png_bytes):
        nonlocal next_still_id
        sid = next_still_id
        next_still_id += 1
        still_store[sid] = (x, y, rw, rh, png_bytes)
        c0 = x // BLOCK_SIZE
        r0 = y // BLOCK_SIZE
        c1 = (x + rw + BLOCK_SIZE - 1) // BLOCK_SIZE
        r1 = (y + rh + BLOCK_SIZE - 1) // BLOCK_SIZE
        refs = 0
        for row in range(r0, r1):
            for col in range(c0, c1):
                clear_cell(row, col)
                block_owner[row][col] = (s_pts, sid)
                refs += 1
        still_refs[sid] = refs

    def apply_dirty(d_pts, rects):
        cleared = 0
        for x, y, rw, rh in rects:
            c0 = x // BLOCK_SIZE
            r0 = y // BLOCK_SIZE
            c1 = (x + rw + BLOCK_SIZE - 1) // BLOCK_SIZE
            r1 = (y + rh + BLOCK_SIZE - 1) // BLOCK_SIZE
            for row in range(r0, r1):
                for col in range(c0, c1):
                    cell = block_owner[row][col]
                    if cell is not None and cell[0] < d_pts:
                        clear_cell(row, col)
                        cleared += 1
        return cleared

    def close_handles():
        for handle in handles.values():
            handle.close()
        handles.clear()

    def close_set(final=False):
        nonlocal sets, full_sets, partial_sets, last_set_incomplete, prev_set_pts
        nonlocal config_first_set_checked, kr_satisfied_ms, set_dirty
        if set_pts is None:
            return
        full_mask = (1 << (tiles_x * tiles_y)) - 1
        complete = len(set_indices) == popcount(set_mask)
        sets += 1
        if set_mask == full_mask:
            full_sets += 1
        else:
            partial_sets += 1
        if prev_set_pts is not None and set_pts <= prev_set_pts:
            fail("tile set PTS did not ascend (%d <= %d)" % (set_pts, prev_set_pts))
        prev_set_pts = set_pts
        if not config_first_set_checked and complete:
            config_first_set_checked = True
            if set_mask != full_mask or not set_all_keyframes or not set_all_sps_pps:
                fail("first tile set after CONFIG must be a full keyframe set with SPS+PPS (mask=0x%02x keys=%s sps_pps=%s)"
                     % (set_mask, set_all_keyframes, set_all_sps_pps))
        if kr_sent_at is not None and kr_satisfied_ms is None and complete:
            if set_mask == full_mask and set_all_keyframes and set_all_sps_pps:
                kr_satisfied_ms = (time.time() - kr_sent_at) * 1000.0
        if complete and set_dirty is not None:
            apply_dirty(set_dirty[0], set_dirty[1])
            set_dirty = None
        if not final and not complete:
            last_set_incomplete = (set_pts, set_mask, len(set_indices))
        if final:
            set_dirty = None

    frames_write = None

    while True:
        now = time.time()
        elapsed = now - start
        if elapsed >= a.seconds:
            if (pending_dirty is None and set_pts is None) or elapsed >= a.seconds + 0.25:
                break
        if now - last_ping > 1:
            send(s, 0x06, struct.pack(">Q", int(now * 1e6)))
            last_ping = now
        if a.tap and not tapped and elapsed > 1:
            x, y = map(float, a.tap.split(","))
            send(s, 0x02, struct.pack(">Bff", 0, x, y))
            send(s, 0x02, struct.pack(">Bff", 2, x, y))
            tapped = True
        if a.keyframe_request_at is not None and kr_sent_at is None and elapsed >= a.keyframe_request_at:
            send(s, 0x05, b"")
            kr_sent_at = time.time()
            print("sent KEYFRAME_REQUEST at %.2fs" % (kr_sent_at - start))
        try:
            s.settimeout(0.05 if (a.keyframe_request_at is not None or elapsed >= a.seconds) else 0.25)
            t, n = struct.unpack(">BI", recv_exact(s, 5))
            s.settimeout(5)
            p = recv_exact(s, n)
        except socket.timeout:
            continue
        except EOFError:
            break

        recv_time = time.time()
        if pending_dirty is not None and t not in (FRAME, TILE):
            fail("DIRTY (pts=%d) was not immediately followed by FRAME or first TILE (got 0x%02x)"
                 % (pending_dirty[0], t))
            pending_dirty = None

        if t == 0x81:
            close_set(final=True)
            set_pts, set_mask, set_indices = None, None, []
            config = json.loads(p)
            configs_seen += 1
            stream_w = int(config.get("widthPx", 0))
            stream_h = int(config.get("heightPx", 0))
            tiles_x = int(config.get("tilesX", 1))
            tiles_y = int(config.get("tilesY", 1))
            reset_overlay(stream_w, stream_h)
            first_checked = False
            config_first_set_checked = False
            for info in tile_info.values():
                info["checked"] = False
            close_handles()
            if frames_write:
                frames_write.close()
                frames_write = None
            print("CONFIG #%d" % configs_seen, config)
            if a.modes and (tiles_x * tiles_y) > 1:
                print("tiled stream: %dx%d, %dx%d total" % (
                    tiles_x, tiles_y, stream_w, stream_h))
        elif t == DIRTY:
            if not a.stills:
                fail("received DIRTY 0x85 without --stills in HELLO")
                continue
            if config is None:
                fail("received DIRTY before CONFIG")
                continue
            if set_pts is not None:
                fail("DIRTY interleaved inside TILE set pts=%d" % set_pts)
                continue
            if len(p) < 10:
                fail("DIRTY payload too short (%d bytes)" % len(p))
                continue
            d_pts, count = struct.unpack(">QH", p[:10])
            if count == 0 or len(p) != 10 + count * 8:
                fail("DIRTY bad count=%d for payload len=%d" % (count, len(p)))
                continue
            rects = []
            rect_ok = True
            for i in range(count):
                rx, ry, rw, rh = struct.unpack(">HHHH", p[10 + i * 8:18 + i * 8])
                err = validate_block_rect(rx, ry, rw, rh, stream_w, stream_h, "DIRTY")
                if err:
                    fail(err)
                    rect_ok = False
                rects.append((rx, ry, rw, rh))
            if rect_ok:
                pending_dirty = (d_pts, rects)
            dirty_msgs += 1
            dirty_rects_total += count
            dirty_log.append((recv_time - start, d_pts, rects))
        elif t == STILL:
            if not a.stills:
                fail("received STILL 0x84 without --stills in HELLO")
                continue
            if config is None:
                fail("received STILL before CONFIG")
                continue
            if set_pts is not None:
                fail("STILL interleaved inside TILE set pts=%d" % set_pts)
                continue
            if len(p) < 17:
                fail("STILL payload too short (%d bytes)" % len(p))
                continue
            s_pts, sx, sy, sw, sh, fmt = struct.unpack(">QHHHHB", p[:17])
            img_bytes = p[17:]
            if fmt != 1:
                fail("STILL unsupported format %d" % fmt)
                continue
            err = validate_block_rect(sx, sy, sw, sh, stream_w, stream_h, "STILL")
            if err:
                fail(err)
                continue
            dims = parse_png_dimensions(img_bytes)
            if dims is None:
                fail("STILL (%d,%d,%d,%d) payload is not a valid PNG" % (sx, sy, sw, sh))
                continue
            if dims != (sw, sh):
                fail("STILL PNG size %dx%d != rect %dx%d" % (dims[0], dims[1], sw, sh))
                continue
            apply_still(s_pts, sx, sy, sw, sh, img_bytes)
            still_msgs += 1
            wire_bytes = len(p) + 5
            still_bytes += wire_bytes
            still_timestamps.append((recv_time, wire_bytes))
            if first_still_at is None:
                first_still_at = recv_time
                if last_video_before_first_still is not None:
                    first_still_latency_ms = (first_still_at - last_video_before_first_still) * 1000.0
        elif t == FRAME:
            if tiles_x * tiles_y > 1:
                fail("FRAME 0x82 in a tiled stream")
                continue
            pts, flags = struct.unpack(">QB", p[:9])
            data = p[9:]
            if pending_dirty is not None:
                d_pts, d_rects = pending_dirty
                pending_dirty = None
                if d_pts != pts:
                    fail("DIRTY pts %d != following FRAME pts %d" % (d_pts, pts))
                else:
                    apply_dirty(d_pts, d_rects)
            if prev_frame_pts is not None and pts <= prev_frame_pts:
                fail("frame PTS did not ascend (%d <= %d)" % (pts, prev_frame_pts))
            prev_frame_pts = pts
            frames += 1
            total += len(data)
            is_key = bool(flags & 1)
            if is_key:
                keyframes += 1
            if first_still_at is None:
                last_video_before_first_still = recv_time
            if not first_checked:
                first_checked = True
                types = nal_types(data)
                print("first frame after CONFIG #%d: keyframe=%s nal_types=%s bytes=%d" % (
                    configs_seen, is_key, types[:6], len(data)))
                if not is_key or types[:2] != [7, 8] or not data.startswith(b"\x00\x00\x00\x01"):
                    fail("first frame after CONFIG #%d must be a keyframe starting with 00000001 SPS PPS" % configs_seen)
            if kr_sent_at is not None and kr_satisfied_ms is None and is_key:
                types = nal_types(data)
                if types[:2] == [7, 8] and data.startswith(b"\x00\x00\x00\x01"):
                    kr_satisfied_ms = (time.time() - kr_sent_at) * 1000.0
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
            is_key = bool(flags & 1)
            if is_key:
                info["keys"] += 1
            types = nal_types(data) if (is_key or not info["checked"]) else []
            has_sps_pps = is_key and types[:2] == [7, 8] and data.startswith(b"\x00\x00\x00\x01")
            if not info["checked"]:
                info["checked"] = True
                if not has_sps_pps:
                    fail("tile %d: first message after CONFIG #%d must be a keyframe starting with 00000001 SPS PPS (got keyframe=%s types=%s)"
                         % (index, configs_seen, is_key, types[:4]))
            if pts != set_pts:
                close_set()
                set_pts, set_mask, set_indices = pts, mask, []
                set_all_keyframes = True
                set_all_sps_pps = True
                if pending_dirty is not None:
                    d_pts, d_rects = pending_dirty
                    pending_dirty = None
                    if d_pts != pts:
                        fail("DIRTY pts %d != following first TILE pts %d" % (d_pts, pts))
                    else:
                        set_dirty = (d_pts, d_rects)
                else:
                    set_dirty = None
            else:
                if pending_dirty is not None:
                    fail("DIRTY (pts=%d) interleaved inside TILE set pts=%d" % (pending_dirty[0], pts))
                    pending_dirty = None
                if mask != set_mask:
                    fail("tile %d changed the mask for pts %d (0x%02x != 0x%02x)" % (index, pts, mask, set_mask))
            if set_indices and index <= set_indices[-1]:
                fail("tile %d arrived after %d for pts %d (must ascend)" % (index, set_indices[-1], pts))
            if index in set_indices:
                fail("tile %d sent twice for pts %d" % (index, pts))
            set_all_keyframes = set_all_keyframes and is_key
            set_all_sps_pps = set_all_sps_pps and has_sps_pps
            set_indices.append(index)
            if len(set_indices) == popcount(mask):
                if first_still_at is None:
                    last_video_before_first_still = recv_time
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
            bye_reason = p.decode()
            print("BYE", bye_reason)
            break
        else:
            print("unknown type 0x%02x len %d" % (t, n))
    s.close()
    if frames_write:
        frames_write.close()
    close_handles()
    el = time.time() - start

    if pending_dirty is not None:
        fail("dangling DIRTY (pts=%d) with no following FRAME or TILE" % pending_dirty[0])

    if a.keyframe_request_at is not None:
        if kr_sent_at is None:
            fail("never reached --keyframe-request-at %.2fs" % a.keyframe_request_at)
        elif kr_satisfied_ms is None:
            fail("no full keyframe arrived after KEYFRAME_REQUEST")
        elif kr_satisfied_ms > 500.0:
            fail("keyframe after KEYFRAME_REQUEST took %.1f ms (> 500 ms)" % kr_satisfied_ms)
        else:
            print("KEYFRAME_REQUEST satisfied in %.1f ms" % kr_satisfied_ms)

    if configs_seen < a.expect_configs:
        fail("expected at least %d CONFIG(s), got %d" % (a.expect_configs, configs_seen))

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
        if not config_first_set_checked:
            fail("no complete tile set arrived after CONFIG #%d" % configs_seen)
        if sets < 2 and bye_reason is None:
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
        if not first_checked:
            fail("no frame arrived after CONFIG #%d" % configs_seen)

    if a.stills or still_msgs > 0 or dirty_msgs > 0:
        total_blocks = grid_cols * grid_rows
        settled_blocks = sum(1 for row in block_owner for cell in row if cell is not None)
        max_1s_bytes = 0
        j = 0
        running = 0
        for i, (ts, b) in enumerate(still_timestamps):
            running += b
            while ts - still_timestamps[j][0] > 1.0:
                running -= still_timestamps[j][1]
                j += 1
            if running > max_1s_bytes:
                max_1s_bytes = running
        lat_text = ("%.0fms" % first_still_latency_ms) if first_still_latency_ms is not None else "n/a"
        print("stills=%d dirty=%d dirty_rects=%d still_bytes=%d max_1s_still_mb=%.2f settled=%d/%d first_still_after_video=%s" % (
            still_msgs, dirty_msgs, dirty_rects_total, still_bytes,
            max_1s_bytes / 1e6, settled_blocks, total_blocks, lat_text))

    if config is None:
        fail("no CONFIG")
    if ok and shutil.which("ffmpeg"):
        video_png_path = a.video_png or a.png
        video_ok = False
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
                r = stitch(pngs, tiles_x, tiles_y, video_png_path)
                if r.returncode != 0:
                    fail("ffmpeg could not stitch tiles: %s" % r.stderr[-300:])
                else:
                    print("stitched %dx%d tiles ->" % (tiles_x, tiles_y), video_png_path)
                    video_ok = True
        else:
            r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", a.out,
                                "-update", "1", "-frames:v", "100000", video_png_path],
                               capture_output=True, text=True)
            if r.returncode != 0:
                fail("ffmpeg could not decode: %s" % r.stderr[-500:])
            else:
                print("decoded last frame ->", video_png_path)
                video_ok = True
        if video_ok and a.stills:
            settled_blocks = sum(1 for row in block_owner for cell in row if cell is not None)
            if settled_blocks > 0:
                err = composite_overlay(video_png_path, a.png, stream_w, stream_h, block_owner, still_store)
                if err:
                    fail("stills composite failed: %s" % err)
                else:
                    print("composited %d settled blocks -> %s" % (settled_blocks, a.png))
            elif video_png_path != a.png:
                shutil.copyfile(video_png_path, a.png)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
