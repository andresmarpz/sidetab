#!/usr/bin/env python3
"""Run a fake-source engine, pair tools/probe.py against it, stream, and check it quits cleanly.

Usage:
    python3 tools/stream_check.py --engine PATH --port 7940 --label classic -- --seconds 5

The engine is started with --control-stdio --fake-source. Pairing requests are accepted over
the control channel. Probe arguments after `--` are passed to tools/probe.py unchanged.
Exits non-zero and prints the probe and engine logs when the engine crashes, hangs on quit,
or the probe fails.
"""
import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
PROBE = os.path.join(HERE, "probe.py")

READY_TIMEOUT = 15.0
QUIT_TIMEOUT = 6.0
PROBE_TIMEOUT = 120.0


class CheckFailure(Exception):
    pass


def process_stats(pid):
    if os.name == "nt" or not shutil.which("ps"):
        return ""
    result = subprocess.run(
        ["ps", "-o", "rss=,time=", "-p", str(pid)],
        capture_output=True, text=True)
    return result.stdout.strip()


def process_wakes(pid):
    """Cumulative wakeups (macOS) or context switches (Linux/Windows) for one process."""
    if sys.platform == "darwin":
        import ctypes
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        libproc.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        libproc.proc_pid_rusage.restype = ctypes.c_int
        buffer = ctypes.create_string_buffer(4096)
        if libproc.proc_pid_rusage(pid, 4, buffer) != 0:
            return None
        # rusage_info_v4: uuid[16], user time, system time, package idle wakeups, interrupt wakeups.
        _, _, package_idle, interrupt = struct.unpack_from("<QQQQ", buffer.raw, 16)
        return int(package_idle + interrupt)
    if os.name == "nt":
        import ctypes
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtQuerySystemInformation.argtypes = [
            ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
        ntdll.NtQuerySystemInformation.restype = ctypes.c_uint32
        status_info_length_mismatch = 0xC0000004
        size = 1 << 20
        for _ in range(8):
            buffer = ctypes.create_string_buffer(size)
            needed = ctypes.c_ulong(0)
            status = ntdll.NtQuerySystemInformation(
                5, ctypes.cast(buffer, ctypes.c_void_p), size, ctypes.byref(needed))
            if status == status_info_length_mismatch:
                size = max(size * 2, needed.value + 65536)
                continue
            if status != 0:
                return None
            raw = buffer.raw
            offset = 0
            total = 0
            found = False
            # 64-bit layouts: SYSTEM_PROCESS_INFORMATION is 256 bytes; the thread array follows,
            # 80 bytes per SYSTEM_THREAD_INFORMATION, with UniqueProcessId at +80 and
            # ContextSwitches at +64.
            entry_size = 256
            thread_size = 80
            while True:
                next_offset = struct.unpack_from("<I", raw, offset)[0]
                thread_count = struct.unpack_from("<I", raw, offset + 4)[0]
                process_id = struct.unpack_from("<Q", raw, offset + 80)[0]
                if process_id == pid & 0xFFFFFFFFFFFFFFFF:
                    found = True
                    thread_base = offset + entry_size
                    for index in range(thread_count):
                        total += struct.unpack_from("<I", raw, thread_base + index * thread_size + 64)[0]
                    break
                if next_offset == 0:
                    break
                offset += next_offset
            return int(total) if found else None
        return None
    try:
        with open("/proc/%d/status" % pid, "r", encoding="utf-8") as handle:
            total = 0
            for line in handle:
                if line.startswith(("voluntary_ctxt_switches:", "nonvoluntary_ctxt_switches:")):
                    total += int(line.split()[1])
            return total
    except OSError:
        return None


def set_windows_affinity(proc, mask):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    kernel32.SetProcessAffinityMask.restype = wintypes.BOOL
    kernel32.GetProcessAffinityMask.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
    kernel32.GetProcessAffinityMask.restype = wintypes.BOOL
    handle = wintypes.HANDLE(int(proc._handle))
    if not kernel32.SetProcessAffinityMask(handle, mask):
        raise CheckFailure("SetProcessAffinityMask(0x%x) failed: %s" % (
            mask, ctypes.WinError(ctypes.get_last_error())))
    process_mask = ctypes.c_size_t()
    system_mask = ctypes.c_size_t()
    if not kernel32.GetProcessAffinityMask(
            handle, ctypes.byref(process_mask), ctypes.byref(system_mask)):
        raise CheckFailure("GetProcessAffinityMask failed: %s" % ctypes.WinError(ctypes.get_last_error()))
    return process_mask.value


class EngineProcess:
    def __init__(self, argv, out_dir, affinity=None, high_priority=False, env=None):
        self.out_dir = out_dir
        self.events_path = os.path.join(out_dir, "events.log")
        self.stderr_path = os.path.join(out_dir, "engine.log")
        self.events_file = open(self.events_path, "w", encoding="utf-8")
        self.stderr_file = open(self.stderr_path, "w", encoding="utf-8")
        self.affinity = None
        try:
            popen_extra = {}
            if env is not None:
                popen_extra["env"] = env
            if os.name == "nt" and high_priority:
                popen_extra["creationflags"] = subprocess.HIGH_PRIORITY_CLASS
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **popen_extra,
            )
        except OSError as error:
            self.close_files()
            raise CheckFailure("could not start engine %s: %s" % (argv[0], error))
        if affinity is not None:
            try:
                if os.name != "nt":
                    raise CheckFailure("--affinity is only supported on Windows")
                self.affinity = set_windows_affinity(self.proc, affinity)
            except CheckFailure:
                self.proc.kill()
                self.proc.wait(timeout=5)
                self.close_files()
                raise
        self.stdin_lock = threading.Lock()
        self.ready = threading.Event()
        self.events = []
        self.pump_thread = threading.Thread(target=self._pump, daemon=True)
        self.pump_thread.start()

    def _send(self, command):
        line = json.dumps(command, separators=(",", ":")) + "\n"
        with self.stdin_lock:
            if self.proc.stdin is None or self.proc.poll() is not None:
                raise BrokenPipeError("engine stdin is closed")
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.events_file.write(line)
                self.events_file.flush()
                self.events.append(line.rstrip("\n"))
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

    def wait_ready(self):
        deadline = time.perf_counter() + READY_TIMEOUT
        while time.perf_counter() < deadline:
            if self.ready.wait(0.05):
                return
            if self.proc.poll() is not None:
                raise CheckFailure(
                    "engine exited with code %s before the ready event" % self.proc.returncode)
        raise CheckFailure("engine did not emit ready within %.0fs" % READY_TIMEOUT)

    def send_command(self, command):
        try:
            self._send(command)
        except (BrokenPipeError, OSError, ValueError):
            self.ensure_running("before sending a command")
            raise CheckFailure("could not write to the engine's control channel")

    def wait_log_contains(self, text, timeout):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if text in self.log_text():
                return True
            if self.proc.poll() is not None:
                raise CheckFailure(
                    "engine exited with code %s while waiting for %r in the log" % (
                        self.proc.returncode, text))
            time.sleep(0.05)
        return False

    def ensure_running(self, when):
        code = self.proc.poll()
        if code is not None:
            raise CheckFailure("engine exited with code %s %s" % (code, when))

    def quit(self):
        started = time.perf_counter()
        try:
            self._send({"cmd": "quit"})
        except (BrokenPipeError, OSError, ValueError):
            self.ensure_running("before quit")
            raise CheckFailure("could not send quit to the engine")
        try:
            code = self.proc.wait(timeout=QUIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
            raise CheckFailure("engine hung on quit for more than %.0fs" % QUIT_TIMEOUT)
        elapsed = time.perf_counter() - started
        if code != 0:
            raise CheckFailure("engine exited with code %s on quit" % code)
        return elapsed

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self.pump_thread.join(timeout=2)

    def stats(self):
        return process_stats(self.proc.pid)

    def close_files(self):
        try:
            self.events_file.close()
        except OSError:
            pass
        try:
            self.stderr_file.close()
        except OSError:
            pass

    def stop_and_close(self):
        self.stop()
        self.close_files()

    def log_text(self):
        try:
            with open(self.stderr_path, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError as error:
            return "<could not read engine log: %s>" % error


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError as error:
        return "<could not read %s: %s>" % (path, error)


def start_probe(args, out_dir, python, high_priority=False, extra_args=()):
    log_path = os.path.join(out_dir, "probe.log")
    argv = [
        python, PROBE,
        "--host", "127.0.0.1",
        "--port", str(args.port),
        "--data-dir", os.path.join(out_dir, "probe"),
        "--pair", "auto",
        "--png", os.path.join(out_dir, "out.png"),
    ] + list(extra_args) + args.probe_args
    popen_extra = {}
    if os.name == "nt" and high_priority:
        popen_extra["creationflags"] = subprocess.HIGH_PRIORITY_CLASS
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        argv,
        stdout=log,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **popen_extra,
    )
    return proc, log_path, log


def finish_probe(proc, log, log_path, timeout=PROBE_TIMEOUT):
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        code = None
    try:
        log.close()
    except OSError:
        pass
    if code is None:
        return None, log_path, "probe timed out after %.0fs" % timeout
    return code, log_path, None


def run_probe(args, out_dir, python, high_priority=False, extra_args=()):
    proc, log_path, log = start_probe(args, out_dir, python, high_priority, extra_args)
    return finish_probe(proc, log, log_path)


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Start a fake-source engine, run tools/probe.py against it, and check quit.")
    parser.add_argument("--engine", required=True, help="path to the engine executable")
    parser.add_argument("--port", type=int, default=7940, help="TCP port (7940-7949 for local runs)")
    parser.add_argument("--label", default="stream", help="name for this run and its output folder")
    parser.add_argument("--out-dir", default=None,
                        help="folder for logs and PNGs (default: a new temporary folder)")
    parser.add_argument("--python", default=sys.executable, help="Python with probe.py dependencies")
    parser.add_argument("--affinity", default=None, metavar="MASK",
                        help="Windows CPU affinity mask for the engine, e.g. 3 for two cores")
    parser.add_argument("--enable-regions", action="store_true",
                        help="send configure regions=true over the control channel before the probe")
    parser.add_argument("--engine-arg", action="append", default=[],
                        help="extra argument passed to the engine (repeatable)")
    parser.add_argument("--require-perf", action="store_true",
                        help="fail when the engine log has no [perf] line")
    parser.add_argument("--idle-seconds", type=float, default=0.0,
                        help="measure engine wakeups for this long before starting the probe")
    parser.add_argument("--max-wakes-per-second", type=float, default=0.0,
                        help="fail when the idle engine exceeds this many wakeups per second")
    parser.add_argument("probe_args", nargs=argparse.REMAINDER,
                        help="arguments for tools/probe.py, after --")
    args = parser.parse_args(argv)
    if args.probe_args and args.probe_args[0] == "--":
        args.probe_args = args.probe_args[1:]
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.idle_seconds > 0 and args.max_wakes_per_second <= 0:
        parser.error("--idle-seconds needs --max-wakes-per-second")
    if args.idle_seconds < 0:
        parser.error("--idle-seconds must not be negative")
    if args.affinity is not None:
        try:
            args.affinity = int(args.affinity, 0)
        except ValueError:
            parser.error("--affinity must be an integer mask")
    return args


def main(argv):
    args = parse_args(argv)
    engine = os.path.abspath(args.engine)
    if not os.path.isfile(engine):
        print("FAIL %s: engine not found at %s" % (args.label, engine), file=sys.stderr)
        return 1
    root = args.out_dir or tempfile.mkdtemp(prefix="sidetab-stream-")
    out_dir = os.path.join(root, args.label)
    shutil.rmtree(out_dir, ignore_errors=True)
    os.makedirs(out_dir, exist_ok=True)
    engine_argv = [
        engine,
        "--control-stdio",
        "--fake-source",
        "--no-bonjour",
        "--port", str(args.port),
        "--data-dir", os.path.join(out_dir, "engine"),
    ] + args.engine_arg
    engine_proc = None
    probe_log = None
    failure = None
    exit_time = None
    stats = ""
    affinity_text = ""
    try:
        engine_proc = EngineProcess(engine_argv, out_dir, affinity=args.affinity)
        engine_proc.wait_ready()
        engine_proc.ensure_running("after ready")
        idle_rate = None
        if args.idle_seconds > 0:
            first = process_wakes(engine_proc.proc.pid)
            if first is None:
                raise CheckFailure("could not read the engine's wake count")
            started = time.monotonic()
            time.sleep(args.idle_seconds)
            second = process_wakes(engine_proc.proc.pid)
            engine_proc.ensure_running("during the idle check")
            if second is None:
                raise CheckFailure("could not read the engine's wake count")
            elapsed = max(time.monotonic() - started, 0.001)
            idle_rate = (second - first) / elapsed
            limit_text = "%.2f" % args.max_wakes_per_second
            print("  idle %.2fs: %.2f wakes/s (limit %s)" % (elapsed, idle_rate, limit_text))
            if idle_rate > args.max_wakes_per_second:
                raise CheckFailure(
                    "idle engine woke %.2f times per second (limit %s)" % (
                        idle_rate, limit_text))
        if args.enable_regions:
            engine_proc.send_command({"cmd": "configure", "regions": True})
            if not engine_proc.wait_log_contains("regions true", 2.0):
                time.sleep(0.2)
        code, probe_log, error = run_probe(args, out_dir, args.python)
        engine_exit = engine_proc.proc.poll()
        if error:
            raise CheckFailure(error)
        if engine_exit is not None:
            raise CheckFailure("engine exited with code %s during the probe" % engine_exit)
        if code != 0:
            raise CheckFailure("probe exited with code %s" % code)
        stats = engine_proc.stats()
        if engine_proc.affinity is not None:
            affinity_text = ", affinity=0x%x" % engine_proc.affinity
        exit_time = engine_proc.quit()
        if args.require_perf and "[perf] fps=" not in engine_proc.log_text():
            raise CheckFailure("engine log has no [perf] line")
    except CheckFailure as error:
        failure = str(error)
    except Exception as error:
        failure = "unexpected error: %s: %s" % (type(error).__name__, error)
    finally:
        if engine_proc is not None:
            engine_proc.stop()
            engine_proc.close_files()

    probe_text = read_text(probe_log) if probe_log else ""
    if failure is not None:
        print("FAIL %s: %s" % (args.label, failure), file=sys.stderr)
        print("--- probe log (%s) ---" % probe_log, file=sys.stderr)
        print(probe_text.rstrip("\n"), file=sys.stderr)
        if engine_proc is not None:
            print("--- engine log (%s) ---" % engine_proc.stderr_path, file=sys.stderr)
            print(engine_proc.log_text().rstrip("\n"), file=sys.stderr)
            print("--- engine events (%s) ---" % engine_proc.events_path, file=sys.stderr)
            print("\n".join(engine_proc.events[-40:]), file=sys.stderr)
        print("--- output folder: %s ---" % out_dir, file=sys.stderr)
        return 1

    for line in probe_text.splitlines():
        print("  %s" % line)
    suffix = (", rss/cpu %s" % stats) if stats else ""
    idle_text = (" idle %.2f/s" % idle_rate) if idle_rate is not None else ""
    print("%s: PASS probe exit 0, engine exit 0 in %.2fs%s%s%s, logs %s" % (
        args.label, exit_time, affinity_text, suffix, idle_text, out_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
