#!/usr/bin/env python3
"""A tiny fake Sidetab host for testing the tablet app without the Mac engine.

Listens on a TCP port, reads HELLO, sends CONFIG, then loops an Annex-B H.264 file as
FRAMEs at the requested rate. Splits access units on AUD NALs (type 9), drops the AUDs,
starts every keyframe with SPS+PPS, and answers the tablet's PINGs. It also sends its own
PINGs and reports the RTT it measures from the tablet's PONGs (reported as the minimum,
because a blocking frame write can make a single sample look slow).

It logs taps, drags, long presses (RIGHT_CLICK) and scrolls, so touch can be checked without
a Mac.

Preparing a test pattern:

    ffmpeg -f lavfi -i testsrc=size=1920x1200:rate=30 -t 3 -c:v libx264 -profile:v high \\
        -bf 0 -g 30 -x264-params aud=1 -bsf:v h264_mp4toannexb -f h264 /tmp/test.h264

Usage:

    python3 tools/fakehost.py --port 7880 --file /tmp/test.h264
    adb reverse tcp:7878 tcp:7880
"""
import argparse
import json
import select
import socket
import struct
import sys
import time

HELLO, POINTER, SCROLL, RIGHT_CLICK, KEYFRAME_REQUEST, PING, PONG = 1, 2, 3, 4, 5, 6, 7
CONFIG, FRAME, HOST_PONG, BYE, HOST_PING = 0x81, 0x82, 0x86, 0x87, 0x88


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


def serve_client(conn, aus, width, height, fps, seconds):
    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    conn.settimeout(10)
    inbox = [b""]
    kind, length = struct.unpack(">BI", recv_exact(conn, 5, inbox))
    hello = json.loads(recv_exact(conn, length, inbox).decode())
    if kind != HELLO:
        raise ValueError("first message was not HELLO (0x%02x)" % kind)
    print("HELLO", hello, flush=True)

    config = {
        "protocol": 1,
        "codec": "h264",
        "widthPx": width,
        "heightPx": height,
        "fps": fps,
        "host": "fakehost",
    }
    send(conn, CONFIG, json.dumps(config).encode())
    print("CONFIG", config, flush=True)

    conn.settimeout(None)
    index, start, sent, keyframes, last_report = 0, time.time(), 0, 0, time.time()
    last_ping, rtts = 0.0, []
    dead = None
    deadline = start + seconds if seconds > 0 else None
    received = 0
    moves = 0

    while deadline is None or time.time() < deadline:
        now = time.time()
        due = start + sent / fps
        if time.time() < due:
            wait = min(due - time.time(), 0.005)
            if wait > 0:
                time.sleep(wait)
        if time.time() >= due:
            payload, keyframe = aus[index]
            pts = int(sent * 1_000_000 / fps)
            send(conn, FRAME, struct.pack(">QB", pts, 1 if keyframe else 0) + payload)
            if index == 0:
                print("first FRAME: keyframe=%s bytes=%d" % (keyframe, len(payload)), flush=True)
            index = (index + 1) % len(aus)
            sent += 1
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
    parser.add_argument("--file", default="/tmp/test.h264")
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1200)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--seconds", type=float, default=0, help="0 loops until stopped")
    parser.add_argument("--once", action="store_true", help="exit after the first client")
    args = parser.parse_args()

    aus = load_aus(args.file)
    if not aus:
        print("no access units in %s" % args.file, file=sys.stderr)
        return 1
    print("loaded %d access units (%d keyframes) from %s"
          % (len(aus), sum(1 for _, k in aus if k), args.file), flush=True)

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
                serve_client(conn, aus, args.width, args.height, args.fps, args.seconds)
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
