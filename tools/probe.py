#!/usr/bin/env python3
"""Headless Sidetab wire-protocol client: tests the engine without a tablet.

Usage: python3 tools/probe.py [--host 127.0.0.1] [--port 7878] [--seconds 5]
                              [--size 1920x1200] [--out /tmp/probe.h264] [--png /tmp/probe.png]
                              [--tap 0.5,0.5]

Connects, sends HELLO, prints CONFIG, collects FRAMEs to an Annex-B file, answers host PINGs,
sends its own PINGs, checks that the first frame is a keyframe that starts with SPS+PPS, and
(if ffmpeg is installed) decodes the last frame to a PNG. Exit code 0 means the stream was valid.
"""
import argparse, json, shutil, socket, struct, subprocess, sys, time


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7878)
    ap.add_argument("--seconds", type=float, default=5)
    ap.add_argument("--size", default="1920x1200")
    ap.add_argument("--out", default="/tmp/sidetab-probe.h264")
    ap.add_argument("--png", default="/tmp/sidetab-probe.png")
    ap.add_argument("--tap", default=None, help="x,y normalized: send a tap after 1s")
    a = ap.parse_args()
    w, h = map(int, a.size.split("x"))

    s = socket.create_connection((a.host, a.port), timeout=5)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    hello = {"protocol": 1, "device": "probe", "widthPx": w, "heightPx": h, "densityDpi": 240, "maxFps": 60}
    send(s, 0x01, json.dumps(hello).encode())

    frames, keyframes, total, ok = 0, 0, 0, True
    first_checked, rtts = False, []
    config = None
    start = time.time()
    last_ping = 0.0
    tapped = False
    with open(a.out, "wb") as f:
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
                print("CONFIG", config)
            elif t == 0x82:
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
                        print("ERROR: first frame must be a keyframe starting with 00000001 SPS PPS")
                        ok = False
                f.write(data)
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
    el = time.time() - start
    print("frames=%d keyframes=%d avg_fps=%.1f mbps=%.2f rtt_ms=%s" % (
        frames, keyframes, frames / el, total * 8 / el / 1e6,
        ("%.1f" % (sum(rtts) / len(rtts))) if rtts else "n/a"))
    if config is None or frames == 0:
        print("ERROR: no CONFIG or no frames")
        ok = False
    if ok and shutil.which("ffmpeg"):
        r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", a.out, "-update", "1", "-frames:v", "100000", a.png],
                           capture_output=True, text=True)
        if r.returncode != 0:
            print("ERROR: ffmpeg could not decode:", r.stderr[-500:])
            ok = False
        else:
            print("decoded last frame ->", a.png)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
