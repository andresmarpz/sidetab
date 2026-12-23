#!/usr/bin/env python3
"""End-to-end client-side cursor check against a fake-source engine.

Verifies that a client offering HELLO cursor:["png"] receives CURSOR_POS for its injected
pointer motion (and a valid CURSOR_SHAPE PNG when a system cursor is visible), and that the
engine shuts down cleanly. Used on windows-latest and locally.
"""
import argparse
import contextlib
import io
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import probe  # noqa: E402
from stream_check import EngineProcess  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True)
    ap.add_argument("--port", type=int, default=7963)
    args = ap.parse_args()
    out_dir = tempfile.mkdtemp(prefix="cursor-check-")
    engine = None
    try:
        data_dir = os.path.join(out_dir, "engine")
        os.makedirs(data_dir)
        argv = [
            os.path.abspath(args.engine), "--control-stdio", "--fake-source", "--no-bonjour",
            "--port", str(args.port), "--data-dir", data_dir,
        ]
        engine = EngineProcess(argv, out_dir)
        engine.wait_ready()
        store = probe.ClientIdentityStore(os.path.join(out_dir, "client"))
        conn, trusted = probe.connect_and_handshake("127.0.0.1", args.port, store, "cursor-check")
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                probe.ensure_paired(conn, store, "127.0.0.1", args.port, trusted, "accept", pair_method="code")
        except SystemExit:
            raise RuntimeError("pairing failed: " + buf.getvalue())
        conn.sock.settimeout(5.0)
        hello = probe.make_hello("cursor-check", 2400, 1600, None, False, active=True)
        conn.send(probe.HELLO, hello)

        configs = 0
        shapes = []
        positions = []
        deadline = time.time() + 8.0
        sent_at = None
        step = 0
        while time.time() < deadline and (configs == 0 or (len(positions) < 3 and time.time() < deadline)):
            if configs > 0 and sent_at is None:
                conn.send(probe.POINTER, struct.pack(">Bff", 0, 0.5, 0.5))
                conn.send(probe.POINTER, struct.pack(">Bff", 1, 0.5, 0.5))
                conn.send(probe.POINTER, struct.pack(">Bff", 2, 0.5, 0.5))
                sent_at = time.time()
                step = 0
            if sent_at is not None and len(positions) < 3 and time.time() - sent_at > 0.15:
                step += 1
                nx = 0.2 + 0.1 * step
                conn.send(probe.POINTER, struct.pack(">Bff", 1, nx, 0.5))
                sent_at = time.time()
                if step >= 6:
                    break
            try:
                kind, payload = conn.recv(timeout=0.2)
            except socket.timeout:
                continue
            if kind == probe.CONFIG:
                configs += 1
            elif kind == probe.CURSOR_SHAPE:
                if len(payload) < 5:
                    raise RuntimeError("short CURSOR_SHAPE")
                hot_x, hot_y = struct.unpack(">HH", payload[:4])
                png = payload[4:]
                if not png.startswith(probe.PNG_SIG):
                    raise RuntimeError("CURSOR_SHAPE is not a PNG")
                dims = probe.parse_png_dimensions(png)
                if dims is None or not (1 <= dims[0] <= 512 and 1 <= dims[1] <= 512):
                    raise RuntimeError("CURSOR_SHAPE has bad PNG dimensions %r" % (dims,))
                if hot_x >= dims[0] or hot_y >= dims[1]:
                    raise RuntimeError("CURSOR_SHAPE hotspot (%d,%d) outside %r" % (hot_x, hot_y, dims))
                shapes.append((dims[0], dims[1], hot_x, hot_y))
            elif kind == probe.CURSOR_POS:
                if len(payload) < 17:
                    raise RuntimeError("short CURSOR_POS")
                flags, x, y, host_us = struct.unpack(">BffQ", payload[:17])
                if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                    raise RuntimeError("CURSOR_POS out of range: %r %r" % (x, y))
                if host_us == 0:
                    raise RuntimeError("CURSOR_POS has zero host time")
                positions.append((flags, x, y, host_us))
            elif kind == probe.HOST_PING and len(payload) == 8:
                conn.send(probe.PONG, payload)
            elif kind == probe.BYE:
                raise RuntimeError("BYE before pointer test finished")
        if configs == 0:
            raise RuntimeError("no CONFIG")
        if len(positions) < 3:
            raise RuntimeError("expected at least 3 CURSOR_POS, got %d" % len(positions))
        if not any(flags & 1 for flags, _, _, _ in positions):
            raise RuntimeError("no visible CURSOR_POS: %r" % (positions,))
        print("cursor_check: positions=%d shapes=%d %s" % (
            len(positions), len(shapes), "shape=%r" % (shapes[0],) if shapes else "shape=unavailable (hidden cursor)"))
        conn.close()
        engine.quit()
        engine.close_files()
        print("cursor_check: PASS")
        return 0
    finally:
        if engine is not None:
            engine.stop_and_close()
        shutil.rmtree(out_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
