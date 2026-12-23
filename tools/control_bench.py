#!/usr/bin/env python3
"""Measure the Sidetab control path on a real engine process.

Starts the engine with --fake-source and the input trace enabled, pairs a wire client,
drives scripted pointer/scroll samples and reports latency percentiles and message
accounting from the engine's input trace and cursor messages.

Usage:
    .venv/bin/python tools/control_bench.py --engine build/sidetab-engine --mode input --rates 60,120,240

The engine gets SIDETAB_INPUT_TRACE=1, so every applied input action emits a telemetry
line: rx (frame bytes read from the socket), ap (just before the OS/fake call) and done
(after it). CURSOR_POS payloads carry their host sample time for the other direction.
"""
import argparse
import contextlib
import io
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import probe  # noqa: E402

CLOCK_UPTIME_RAW = getattr(time, "CLOCK_UPTIME_RAW", 16)


def uptime_us():
    return time.clock_gettime_ns(CLOCK_UPTIME_RAW) // 1000


class Engine:
    def __init__(self, argv, out_dir, env):
        self.out_dir = out_dir
        self.events_path = os.path.join(out_dir, "events.log")
        self.stderr_path = os.path.join(out_dir, "engine.log")
        self.stderr_file = open(self.stderr_path, "w", encoding="utf-8")
        full_env = os.environ.copy()
        full_env.update(env)
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr_file,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=full_env,
        )
        self.events_file = open(self.events_path, "w", encoding="utf-8")
        self.ready = threading.Event()
        self.stdin_lock = threading.Lock()
        self.pump = threading.Thread(target=self._pump, daemon=True)
        self.pump.start()

    def _send(self, obj):
        line = json.dumps(obj, separators=(",", ":")) + "\n"
        with self.stdin_lock:
            if self.proc.stdin is None or self.proc.poll() is not None:
                raise BrokenPipeError("engine stdin closed")
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.events_file.write(line)
                self.events_file.flush()
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                name = event.get("event")
                if name == "ready":
                    self.ready.set()
                elif name in ("pairRequest", "usbPairRequest") and "id" in event:
                    try:
                        self._send({"cmd": "pair", "id": event["id"], "accept": True})
                    except (BrokenPipeError, OSError, ValueError):
                        pass
        except (ValueError, OSError):
            pass

    def wait_ready(self, timeout=15.0):
        if not self.ready.wait(timeout):
            raise RuntimeError("engine did not become ready")
        if self.proc.poll() is not None:
            raise RuntimeError("engine exited before ready: %s" % self.proc.returncode)

    def send_command(self, obj):
        self._send(obj)

    def quit(self):
        try:
            self._send({"cmd": "quit"})
        except (BrokenPipeError, OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=6.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5.0)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5.0)
        try:
            self.events_file.close()
        except OSError:
            pass
        try:
            self.stderr_file.close()
        except OSError:
            pass


class TelemetryReader(threading.Thread):
    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = path
        self.stop_flag = False
        self.lines = []
        self.inputs = []
        self.lock = threading.Lock()
        self.sock = None
        deadline = time.monotonic() + 5.0
        last_error = None
        while time.monotonic() < deadline and not self.stop_flag:
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(path)
                s.settimeout(0.1)
                self.sock = s
                break
            except OSError as exc:
                last_error = exc
                time.sleep(0.02)
        if self.sock is None:
            raise RuntimeError("could not connect telemetry socket %s: %s" % (path, last_error))

    def run(self):
        buf = b""
        while not self.stop_flag:
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            buf += data
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                with self.lock:
                    self.lines.append(obj)
                    if obj.get("t") == "in":
                        self.inputs.append(obj)

    def take_inputs(self):
        with self.lock:
            out = self.inputs
            self.inputs = []
            self.lines = []
        return out

    def close(self):
        self.stop_flag = True
        try:
            self.sock.close()
        except OSError:
            pass
        self.join(timeout=3.0)


class WireClient:
    def __init__(self, conn):
        self.conn = conn
        self.send_lock = threading.Lock()
        self.stop_flag = False
        self.cursor_positions = []
        self.cursor_shapes = 0
        self.frames = 0
        self.bytes_in = 0
        self.max_frame = 0
        self.frame_bytes = 0
        self.configs = 0
        self.events = []
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.conn.sock.settimeout(None)
        self.thread.start()

    def send(self, kind, payload=b""):
        with self.send_lock:
            self.conn.send(kind, payload)

    def _read(self):
        while not self.stop_flag:
            try:
                kind, payload = self.conn.recv()
            except (EOFError, OSError, probe.AuthFailed, ValueError):
                break
            now = uptime_us()
            with self.lock:
                self.bytes_in += len(payload) + 21
                if kind == probe.CONFIG:
                    self.configs += 1
                elif kind == probe.CURSOR_SHAPE:
                    self.cursor_shapes += 1
                elif kind == probe.CURSOR_POS:
                    if len(payload) >= 17:
                        flags, x, y, sample_us = struct.unpack(">BffQ", payload[:17])
                        self.cursor_positions.append((now, flags, x, y, sample_us))
                elif kind == probe.HOST_PING:
                    if len(payload) == 8:
                        try:
                            with self.send_lock:
                                self.conn.send(probe.PONG, payload)
                        except OSError:
                            break
                elif kind in (probe.FRAME, probe.TILE, probe.SCALED_FRAME, probe.REGION):
                    self.frames += 1
                    self.max_frame = max(self.max_frame, len(payload))
                    self.frame_bytes += len(payload)
                    self.events.append((kind, now))

    def take_cursor_positions(self):
        with self.lock:
            out = self.cursor_positions
            self.cursor_positions = []
            return out

    def close(self):
        self.stop_flag = True
        try:
            self.conn.close()
        except Exception:
            pass
        self.thread.join(timeout=2.0)


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * p
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def dist_line(name, values_ms):
    if not values_ms:
        return "%-22s n=0" % name
    vals = sorted(values_ms)
    return "%-22s n=%d p50=%.3f p95=%.3f p99=%.3f max=%.3f ms" % (
        name, len(vals), percentile(vals, 0.5), percentile(vals, 0.95),
        percentile(vals, 0.99), max(vals))


def proc_cpu_seconds(pid):
    out = subprocess.run(["ps", "-p", str(pid), "-o", "cputime="], capture_output=True, text=True).stdout.strip()
    if not out:
        return 0.0
    parts = out.split(":")
    try:
        parts = [float(x) for x in parts]
    except ValueError:
        return 0.0
    total = 0.0
    for value in parts:
        total = total * 60.0 + value
    return total


def pick_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_session(engine_path, engine_args, out_dir, extra_env=None):
    port = pick_port()
    data_dir = os.path.join(out_dir, "engine-data")
    os.makedirs(data_dir, exist_ok=True)
    env = {"SIDETAB_INPUT_TRACE": "1"}
    if extra_env:
        env.update(extra_env)
    argv = [
        os.path.abspath(engine_path),
        "--control-stdio", "--fake-source", "--no-bonjour",
        "--port", str(port), "--data-dir", data_dir,
    ] + engine_args
    engine = Engine(argv, out_dir, env)
    engine.wait_ready()
    telemetry_path = os.path.join(data_dir, "telemetry.sock")
    tele = TelemetryReader(telemetry_path)
    tele.start()

    store = probe.ClientIdentityStore(os.path.join(out_dir, "client"))
    conn, locally_trusted = probe.connect_and_handshake("127.0.0.1", port, store, "control-bench")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            probe.ensure_paired(conn, store, "127.0.0.1", port, locally_trusted, "accept", pair_method="code")
    except SystemExit:
        raise RuntimeError("pairing failed: " + buf.getvalue())
    width, height = 2400, 1600
    hello = probe.make_hello("control-bench", width, height, None, False, active=True)
    client = WireClient(conn)
    client.send(probe.HELLO, hello)
    deadline = time.time() + 5.0
    while time.time() < deadline and client.configs == 0:
        time.sleep(0.01)
    if client.configs == 0:
        raise RuntimeError("no CONFIG after HELLO")
    # Let the session publish its input target and telemetry activate.
    time.sleep(0.4)
    tele.take_inputs()
    client.take_cursor_positions()
    return engine, tele, client, (width, height), port


def script_phase(client, rate_hz, seconds, kind, bounds):
    width_pt, height_pt = bounds
    interval_ns = int(1e9 / rate_hz)
    count = int(seconds * rate_hz)
    sent = []
    start = time.perf_counter_ns()
    next_t = start
    for seq in range(count):
        while True:
            now = time.perf_counter_ns()
            if now >= next_t:
                break
            remain = next_t - now
            if remain > 1_500_000:
                time.sleep((remain - 500_000) / 1e9)
        if kind == "pointer":
            nx = 0.01 + (seq % 2000) * 0.0004
            ny = 0.5 + 0.05 * ((seq % 7) - 3)
            payload = struct.pack(">Bff", 1, nx, ny)
            sent_us = uptime_us()
            client.send(probe.POINTER, payload)
        else:
            dx = 4.0 + (seq % 2000) * 4.0
            dy = 4.0
            payload = struct.pack(">ff", dx, dy)
            sent_us = uptime_us()
            client.send(probe.SCROLL, payload)
        sent.append(sent_us)
        next_t += interval_ns
    return sent


def script_cursor(client, rate_hz, seconds):
    count = int(seconds * rate_hz)
    interval_ns = int(1e9 / rate_hz)
    sent = []
    start = time.perf_counter_ns()
    next_t = start
    for seq in range(count):
        while True:
            now = time.perf_counter_ns()
            if now >= next_t:
                break
            remain = next_t - now
            if remain > 1_500_000:
                time.sleep((remain - 500_000) / 1e9)
        nx = 0.05 + (seq % 2000) * 0.0004
        ny = 0.5
        sent_us = uptime_us()
        client.send(probe.POINTER, struct.pack(">Bff", 1, nx, ny))
        sent.append((sent_us, nx, ny))
        next_t += interval_ns
    return sent


def analyze_input(traces, kind, expected_count):
    applied = []
    for t in traces:
        a = t.get("a")
        if kind == "pointer":
            if a != "mouse" or t.get("m") != 0:
                continue
            # decode sequence from x: x = 1920 + nx * 1200
            x = float(t.get("x", 0.0))
            nx = (x - 1920.0) / 1200.0
            seq = round((nx - 0.01) / 0.0004)
        else:
            if a != "scroll":
                continue
            dx = int(t.get("dx", 0))
            # factor 0.5 (bounds 800 / video 1600), round(4 + seq*4 * 0.5) = 2 + seq*2
            seq = round((dx - 2) / 2)
        applied.append((seq, t))
    seqs = [s for s, _ in applied]
    seen = {}
    duplicates = 0
    out_of_order = 0
    last = -1
    for s in seqs:
        if s in seen:
            duplicates += 1
        seen[s] = seen.get(s, 0) + 1
        if s < last:
            out_of_order += 1
        last = max(last, s)
    missing = [i for i in range(expected_count) if i not in seen]
    lat = [(t["ap"] - t["rx"]) / 1000.0 for _, t in applied]
    dur = [(t["done"] - t["ap"]) / 1000.0 for _, t in applied]
    return {
        "sent": expected_count,
        "applied": len(applied),
        "missing": len(missing),
        "duplicates": duplicates,
        "out_of_order": out_of_order,
        "lat_ms": lat,
        "call_ms": dur,
    }


def run(args):
    out_dir = tempfile.mkdtemp(prefix="control-bench-")
    engine = None
    tele = None
    client = None
    loader_stop = threading.Event()
    loader = None
    raw = {"input": [], "cursor": []}
    try:
        extra_env = {"SIDETAB_FAKE_FULL_MOTION": "1"} if args.motion else None
        if args.static:
            extra_env = dict(extra_env or {})
            extra_env["SIDETAB_FAKE_STATIC"] = "1"
        engine, tele, client, size, port = start_session(
            args.engine, args.engine_arg or [], out_dir, extra_env=extra_env)
        print("engine: %s port=%d size=%dx%d load=%s" % (
            args.engine, port, size[0], size[1], "motion+keyframes" if args.motion else "alone"))
        if args.motion:
            def load_keys():
                while not loader_stop.is_set():
                    try:
                        client.send(probe.KEYFRAME_REQUEST, b"")
                    except OSError:
                        break
                    loader_stop.wait(0.25)
            loader = threading.Thread(target=load_keys, daemon=True)
            loader.start()
        if args.idle:
            cpu0 = proc_cpu_seconds(engine.proc.pid)
            wall0 = time.monotonic()
            time.sleep(args.seconds)
            wall = time.monotonic() - wall0
            cpu_pct = (proc_cpu_seconds(engine.proc.pid) - cpu0) / wall * 100.0 if wall > 0 else 0.0
            print("idle engine cpu=%.2f%% over %.1fs" % (cpu_pct, wall))
            return
        rates = [int(x) for x in args.rates.split(",")]
        kinds = [] if args.kinds in ("", "none") else args.kinds.split(",")
        results = []
        for rate in rates:
            for kind in kinds:
                cpu0 = proc_cpu_seconds(engine.proc.pid)
                wall0 = time.monotonic()
                sent = script_phase(client, rate, args.seconds, kind, (size[0] / 2, size[1] / 2))
                time.sleep(0.35)
                traces = tele.take_inputs()
                wall = time.monotonic() - wall0
                cpu_pct = (proc_cpu_seconds(engine.proc.pid) - cpu0) / wall * 100.0 if wall > 0 else 0.0
                stats = analyze_input(traces, kind, len(sent))
                stats["cpu_pct"] = cpu_pct
                results.append((rate, kind, stats))
                raw["input"].append({
                    "rate": rate, "kind": kind, "lat_ms": stats["lat_ms"],
                    "call_ms": stats["call_ms"], "cpu_pct": cpu_pct,
                })
        print("input trace (socket bytes -> OS call):")
        for rate, kind, stats in results:
            lats = stats["lat_ms"]
            print("  %3d Hz %-7s sent=%d applied=%d missing=%d dup=%d ooo=%d cpu=%.1f%% | %s | call p50=%.3f p95=%.3f ms" % (
                rate, kind, stats["sent"], stats["applied"], stats["missing"],
                stats["duplicates"], stats["out_of_order"], stats["cpu_pct"],
                dist_line("rx->ap", lats).strip(),
                percentile(stats["call_ms"], 0.5) or 0.0,
                percentile(stats["call_ms"], 0.95) or 0.0))
        if args.cursor:
            client.take_cursor_positions()
            for rate in rates:
                client.take_cursor_positions()
                cpu0 = proc_cpu_seconds(engine.proc.pid)
                wall0 = time.monotonic()
                sent = script_cursor(client, rate, args.seconds)
                time.sleep(0.35)
                wall = time.monotonic() - wall0
                cpu_pct = (proc_cpu_seconds(engine.proc.pid) - cpu0) / wall * 100.0 if wall > 0 else 0.0
                tele.take_inputs()
                cps = client.take_cursor_positions()
                # hostTime is when CURSOR_POS was sampled/sent; wire arrival delta:
                wire = [(now - host) / 1000.0 for now, fl, x, y, host in cps if host > 0]
                # script time to first CURSOR_POS for that normalized x (or nearest delta):
                script_recv = []
                by_x = []
                for sent_us, nx, ny in sent:
                    by_x.append((nx, sent_us))
                for now, fl, x, y, host in cps:
                    best = None
                    for nx, sent_us in by_x:
                        d = abs(x - nx)
                        if d < 0.0002 and (best is None or d < best[0]):
                            best = (d, sent_us)
                    if best is not None:
                        script_recv.append((now - best[1]) / 1000.0)
                raw["cursor"].append({
                    "rate": rate, "sent": len(sent), "cpu_pct": cpu_pct,
                    "wire_ms": wire, "script_ms": script_recv,
                })
                print("  %3d Hz cursor positions=%d/%d sent shapes=%d cpu=%.1f%% | wire(host->recv) %s | script->recv %s" % (
                    rate, len(cps), len(sent), client.cursor_shapes, cpu_pct,
                    dist_line("", wire).strip(), dist_line("", script_recv).strip()))
        print("client bytes in: %d frames seen: %d avg frame %d max frame %d" % (
            client.bytes_in, client.frames,
            (client.frame_bytes // client.frames) if client.frames else 0, client.max_frame))
    finally:
        loader_stop.set()
        if loader is not None:
            loader.join(timeout=1.0)
        if client is not None:
            client.close()
        if tele is not None:
            tele.close()
        if engine is not None:
            engine.quit()
            engine.stop()
        if args.raw:
            with open(args.raw, "w", encoding="utf-8") as f:
                json.dump(raw, f)
        if args.keep:
            print("out: %s" % out_dir)
        else:
            shutil.rmtree(out_dir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--engine", required=True)
    ap.add_argument("--rates", default="60,120,240")
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--kinds", default="pointer,scroll")
    ap.add_argument("--cursor", action="store_true")
    ap.add_argument("--motion", action="store_true",
                    help="request keyframes at 4 Hz while measuring")
    ap.add_argument("--engine-arg", action="append", default=[])
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--raw", default=None, help="write raw latency samples as JSON")
    ap.add_argument("--static", action="store_true", help="keep the fake source static")
    ap.add_argument("--idle", action="store_true", help="only measure engine CPU with no input")
    args = ap.parse_args()
    run(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
