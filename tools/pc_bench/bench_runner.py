#!/usr/bin/env python3
"""Sidetab PC benchmark runner. Runs on Windows from the unzipped package folder."""
import argparse
import argparse as _argparse
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
import traceback
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = HERE.parent
for extra in (str(HERE), str(HERE.parent)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import win_support  # noqa: E402
import decode_check  # noqa: E402

try:
    import read_windows_bench  # noqa: E402
except Exception as _import_error:
    read_windows_bench = None
    _READ_ERROR = _import_error


def probe_path():
    for candidate in (HERE / "probe.py", HERE.parent / "probe.py"):
        if candidate.is_file():
            return candidate
    raise RuntimeError("probe.py is missing from the package")


NATIVE = BASE / "native" / "sidetab-bench-native.exe"
NEW_ENGINE = BASE / "engines" / "sidetab-engine-new.exe"
OLD_ENGINE = BASE / "engines" / "sidetab-engine-old.exe"
WORK = BASE / "sidetab-bench-work"
RESULT_DIR = BASE / "sidetab-bench-result"
RESULT_JSON = RESULT_DIR / "result.json"
SUMMARY_TXT = RESULT_DIR / "summary.txt"
RESULT_ZIP = BASE / "sidetab-benchmark-result.zip"

READY_TIMEOUT = 15.0
QUIT_TIMEOUT = 8.0
PROBE_TIMEOUT = 120.0

PERF_RE = re.compile(r"\[perf\] fps=(\d+) skipped=(\d+) inflight=(\d+) (.*)$")
STAGE_RE = re.compile(r"(\S+)=([\d.]+)/([\d.]+)/([\d.]+)\(n(\d+)\)")
NVAPI_SKIP_LINE = "[nvapi] skipped: SIDETAB_NO_GPU_PROFILE=1"
ROLE_LOG_LINES = {"mmcss": "[role] using MMCSS task", "priority": "[role] using thread priorities"}

SECONDS = float(os.environ.get("SIDETAB_BENCH_SECONDS", "4.0"))
ROUNDS = int(os.environ.get("SIDETAB_BENCH_ROUNDS", "2"))
FAST = os.environ.get("SIDETAB_BENCH_FAST", "") == "1"
ROLE_SCENARIOS = ("hybrid",)  # what the tablet app asks for
ROLE_SECONDS = 4.0
ROLE_ROUNDS = int(os.environ.get("SIDETAB_BENCH_ROLE_ROUNDS", "4"))
if FAST:
    SECONDS = min(SECONDS, 2.0)
    ROUNDS = min(ROUNDS, 1)
    ROLE_SECONDS = 2.0
    ROLE_ROUNDS = 1


def shared_monotonic_ns():
    if hasattr(time, "clock_gettime_ns"):
        try:
            return time.clock_gettime_ns(time.CLOCK_MONOTONIC)
        except (AttributeError, OSError):
            pass
    return time.perf_counter_ns()


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    index = min(len(sorted_values) - 1, max(0, int(math.ceil(p * len(sorted_values))) - 1))
    return sorted_values[index]


def sanitize(text, replacements):
    out = str(text)
    for needle, label in replacements:
        if needle:
            out = out.replace(str(needle), label)
            out = out.replace(str(needle).replace("\\", "/"), label)
    return out


class CheckFailure(Exception):
    pass


class EngineProcess:
    def __init__(self, argv, out_dir, high_priority=True, job=None, env=None):
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        self.out_dir = out_dir
        self.events_path = out_dir / "events.log"
        self.stderr_path = out_dir / "engine.log"
        self.events_file = open(self.events_path, "w", encoding="utf-8", errors="replace")
        self.stderr_file = open(self.stderr_path, "w", encoding="utf-8", errors="replace")
        self.proc = None
        try:
            flags = 0
            if os.name == "nt":
                flags |= 0x08000000  # CREATE_NO_WINDOW
                if high_priority:
                    flags |= 0x00000080  # HIGH_PRIORITY_CLASS
                else:
                    flags |= 0x00000020  # NORMAL_PRIORITY_CLASS
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.stderr_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=flags,
            )
            if job is not None:
                job.assign(self.proc)
        except OSError as error:
            self.close_files()
            raise CheckFailure("could not start engine: %s" % error)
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
                raise CheckFailure("engine exited with code %s before ready" % self.proc.returncode)
        raise CheckFailure("engine did not emit ready within %.0fs" % READY_TIMEOUT)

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
            raise CheckFailure("could not send quit")
        try:
            code = self.proc.wait(timeout=QUIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
            raise CheckFailure("engine hung on quit")
        elapsed = time.perf_counter() - started
        if code != 0:
            raise CheckFailure("engine exited with code %s on quit" % code)
        return elapsed

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.kill()
                self.proc.wait(timeout=5)
            except Exception:
                pass
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.stdout.close()
            except Exception:
                pass
        self.pump_thread.join(timeout=2)

    def log_text(self):
        try:
            return self.stderr_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def close_files(self):
        for handle in (self.events_file, self.stderr_file):
            try:
                handle.close()
            except OSError:
                pass


def start_probe(port, out_dir, probe_args, high_priority=True, job=None, extra_args=(), env=None):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "probe.log"
    argv = [
        sys.executable,
        str(probe_path()),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--data-dir", str(out_dir / "probe"),
        "--pair", "auto",
        "--png", str(out_dir / "out.png"),
    ] + list(extra_args) + list(probe_args)
    flags = 0
    if os.name == "nt":
        flags |= 0x08000000  # CREATE_NO_WINDOW
        if high_priority:
            flags |= 0x00000080  # HIGH_PRIORITY_CLASS
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        argv,
        stdout=log,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=flags,
    )
    if job is not None:
        job.assign(proc)
    return proc, log, log_path


def finish_probe(proc, log, timeout=PROBE_TIMEOUT):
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
        return None, "probe timed out after %.0fs" % timeout
    return code, None


def parse_perf(text, skip=0):
    stages = {}
    lines = 0
    for line in text.splitlines():
        match = PERF_RE.search(line)
        if not match:
            continue
        if skip > 0:
            skip -= 1
            continue
        lines += 1
        for name, p50, p95, worst, count in STAGE_RE.findall(match.group(4)):
            entry = stages.setdefault(name, {"p50": [], "p95": [], "max": [], "n": 0})
            entry["p50"].append(float(p50))
            entry["p95"].append(float(p95))
            entry["max"].append(float(worst))
            entry["n"] += int(count)
    out = {}
    for name, entry in stages.items():
        out[name] = {
            "p50": round(statistics.median(entry["p50"]), 4),
            "p95": round(statistics.median(entry["p95"]), 4),
            "max": round(statistics.median(entry["max"]), 4),
            "n": entry["n"],
            "lines": len(entry["p50"]),
        }
    return out, lines


def copy_dir_files(source, target):
    source = Path(source)
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    if not source.is_dir():
        return
    for item in source.iterdir():
        if item.is_file():
            shutil.copy2(item, target / item.name)


def probe_args_for(scenario, seconds, out_dir, no_cursor=True):
    out_dir = Path(out_dir)
    if scenario == "classic":
        args = ["--size", "2400x1600", "--seconds", str(seconds)]
    elif scenario == "tiled":
        args = [
            "--size", "2400x1600",
            "--modes",
            '[{"widthPx":2400,"heightPx":1600,"maxFps":60,"tilesX":2,"tilesY":2}]',
            "--seconds", str(seconds),
        ]
    elif scenario == "hybrid":
        args = ["--size", "2400x1600", "--hybrid", "--seconds", str(seconds)]
    elif scenario == "stills":
        args = ["--size", "2400x1600", "--stills", "--seconds", str(seconds)]
    else:
        raise ValueError("unknown scenario %s" % scenario)
    if no_cursor:
        args.append("--no-cursor")
    return args + [
        "--out", str(out_dir / "out.h264"),
        "--timings", str(out_dir / "timings.json"),
    ]


class SamplerThread:
    def __init__(self, proc, interval=0.1):
        self.proc = proc
        self.interval = interval
        self.samples = []
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stop_event.is_set():
            sample = win_support.sample_process(self.proc)
            if sample is not None:
                self.samples.append(sample)
            self.stop_event.wait(self.interval)

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)


def start_cpu_load(job):
    """One busy process per logical processor at normal priority, as a game or a build does."""
    flags = 0x08000000 | 0x00000020 if os.name == "nt" else 0  # CREATE_NO_WINDOW | NORMAL_PRIORITY_CLASS
    processes = []
    for _ in range(os.cpu_count() or 1):
        process = subprocess.Popen([sys.executable, "-c", "while True: pass"], creationflags=flags)
        if job is not None:
            job.assign(process)
        processes.append(process)
    return processes


def stop_cpu_load(processes):
    for process in processes:
        process.kill()
    for process in processes:
        process.wait(timeout=10)


def wait_for_file(path, proc=None, timeout=20.0):
    deadline = time.perf_counter() + timeout
    while not os.path.exists(path):
        if proc is not None and proc.poll() is not None:
            raise CheckFailure("probe exited with code %s before ready" % proc.returncode)
        if time.perf_counter() >= deadline:
            raise CheckFailure("probe did not become ready within %.0fs" % timeout)
        time.sleep(0.0005)


def run_engine_once(run_dir, engine_path, engine_name, scenario, round_number, port,
                    seconds, template_engine_dir=None, template_probe_dir=None, job=None,
                    env=None, keep_run_dir=False, engine_high_priority=True, cpu_load=False):
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "engine": engine_name,
        "round": round_number,
        "scenario": scenario,
        "port": port,
        "ok": False,
        "error": None,
    }
    engine_proc = None
    probe_proc = None
    probe_log = None
    sampler_thread = None
    gpu_thread = None
    load = []
    load_timer = None
    try:
        engine_data = run_dir / "engine"
        probe_data = run_dir / "probe"
        if template_engine_dir:
            copy_dir_files(template_engine_dir, engine_data)
        if template_probe_dir:
            copy_dir_files(template_probe_dir, probe_data)
        ready_file = run_dir / "probe.ready"
        start_file = run_dir / "engine.start"
        probe_args = probe_args_for(scenario, seconds, run_dir)
        probe_proc, probe_log, probe_log_path = start_probe(
            port, run_dir, probe_args, high_priority=True, job=job,
            extra_args=("--ready-file", str(ready_file), "--start-file", str(start_file)),
            env=env,
        )
        wait_for_file(ready_file, probe_proc, 20.0)
        argv = [
            str(engine_path),
            "--control-stdio",
            "--fake-source",
            "--no-bonjour",
            "--port", str(port),
            "--data-dir", str(engine_data),
            "--no-idle-refresh",
        ]
        started = shared_monotonic_ns()
        temp_start = str(start_file) + ".tmp"
        with open(temp_start, "w", encoding="utf-8") as handle:
            handle.write(str(started))
        os.replace(temp_start, start_file)
        engine_proc = EngineProcess(argv, run_dir, high_priority=engine_high_priority, job=job, env=env)
        engine_proc.wait_ready()
        engine_proc.ensure_running("after ready")
        if cpu_load:
            # Busy cores from the start can stop the probe from connecting; the stream is what counts.
            load_timer = threading.Timer(1.0, lambda: load.extend(start_cpu_load(job)))
            load_timer.start()
        before = win_support.sample_process(engine_proc.proc)
        if before is None:
            raise CheckFailure("could not read engine CPU/memory")
        sampler = SamplerThread(engine_proc.proc)
        sampler.start()
        gpu_thread = win_support.GpuSamplerThread(pid=engine_proc.proc.pid)
        gpu_thread.start()
        code, probe_error = finish_probe(probe_proc, probe_log)
        probe_proc = None
        probe_log = None
        sampler.stop()
        gpu_thread.stop()
        after = win_support.sample_process(engine_proc.proc)
        probe_text = probe_log_path.read_text(encoding="utf-8", errors="replace") if probe_log_path.exists() else ""
        timings = None
        timings_path = run_dir / "timings.json"
        if timings_path.is_file():
            try:
                timings = json.loads(timings_path.read_text(encoding="utf-8"))
            except Exception:
                timings = None
        if probe_error:
            raise CheckFailure(probe_error)
        if code != 0:
            raise CheckFailure("probe exited with code %s; %s" % (code, probe_text[-400:]))
        engine_proc.ensure_running("during the probe")
        if timings is None:
            raise CheckFailure("probe did not write timings")
        if after is None:
            raise CheckFailure("could not read engine CPU/memory after probe")
        stream_seconds = float(timings.get("stream_seconds") or 0.0)
        frame_count = int(timings.get("frame_count") or 0)
        intervals = sorted(float(x) for x in (timings.get("frame_intervals_ms") or []))
        cpu_delta = max(0.0, after["cpu_s"] - before["cpu_s"])
        record["stream_seconds"] = stream_seconds
        record["frame_count"] = frame_count
        record["still_count"] = int(timings.get("still_count") or 0)
        record["protocol_reply_ms"] = timings.get("protocol_reply_ms")
        record["listen_ms"] = timings.get("listen_ms")
        record["connect_first_frame_ms"] = timings.get("first_frame_ms")
        record["connect_first_still_ms"] = timings.get("first_still_ms")
        record["cpu_per_stream_s"] = cpu_delta / stream_seconds if stream_seconds > 0 else None
        record["cpu_per_frame_ms"] = (cpu_delta * 1000.0 / frame_count) if frame_count > 0 else None
        record["cpu_seconds"] = cpu_delta
        if sampler.samples:
            steady = statistics.median(s["rss_bytes"] for s in sampler.samples)
            peak = max(max(s["peak_bytes"] for s in sampler.samples), after["peak_bytes"])
        else:
            steady = after["rss_bytes"]
            peak = after["peak_bytes"]
        record["steady_mem_mb"] = steady / (1024.0 * 1024.0)
        record["peak_mem_mb"] = peak / (1024.0 * 1024.0)
        record["fps"] = frame_count / stream_seconds if stream_seconds > 0 else None
        record["frame_interval_p50_ms"] = percentile(intervals, 0.5)
        record["frame_interval_p95_ms"] = percentile(intervals, 0.95)
        record["frame_interval_p99_ms"] = percentile(intervals, 0.99)
        record["frame_intervals_ms"] = intervals
        record["exe_size_bytes"] = os.path.getsize(engine_path)
        gpu_sample = gpu_thread.stop()
        if gpu_sample is None:
            record["gpu"] = {"error": gpu_thread.error() or "no GPU counter samples"}
        else:
            if gpu_thread.error() and not gpu_sample.get("note"):
                gpu_sample["note"] = gpu_thread.error()
            record["gpu"] = gpu_sample
        # With a late CPU load the first window is from before it.
        perf, perf_lines = parse_perf(engine_proc.log_text(), skip=1 if cpu_load else 0)
        record["perf"] = perf
        record["perf_lines"] = perf_lines
        record["nvapi_guard_observed"] = NVAPI_SKIP_LINE in engine_proc.log_text()
        for role, line in ROLE_LOG_LINES.items():
            if line in engine_proc.log_text():
                record["thread_role_seen"] = role
        quit_elapsed = engine_proc.quit()
        record["quit_ms"] = quit_elapsed * 1000.0
        record["ok"] = True
    except Exception as error:
        record["error"] = "%s: %s" % (type(error).__name__, error)
    finally:
        if load_timer is not None:
            load_timer.cancel()
            load_timer.join()
        stop_cpu_load(load)
        if probe_proc is not None:
            try:
                probe_proc.kill()
                probe_proc.wait(timeout=5)
            except Exception:
                pass
        if probe_log is not None:
            try:
                probe_log.close()
            except OSError:
                pass
        if engine_proc is not None:
            engine_proc.stop()
            engine_proc.close_files()
        if sampler_thread is not None:
            sampler_thread.stop()
        if gpu_thread is not None:
            try:
                gpu_thread.stop()
            except Exception:
                pass
        if not keep_run_dir:
            shutil.rmtree(run_dir, ignore_errors=True)
    return record


class Bench:
    def __init__(self, args):
        self.args = args
        self.result = {
            "schema": 1,
            "tool": "sidetab-pc-bench",
            "created_utc": now_iso(),
            "status": "running",
            "package": {
                "entry": "Run-Sidetab-Bench.cmd",
                "result_file": "sidetab-benchmark-result.zip",
                "readme": "README.txt",
            },
            "parts": {},
        }
        self.replacements = []
        self.job = None
        self.before_clean = None
        self.before_machine = None
        self.nvapi_guard_observed = False
        self.capture_warning_done = False

    def sanitize(self, text):
        return sanitize(text, self.replacements)

    def write_result(self):
        RESULT_DIR.mkdir(parents=True, exist_ok=True)
        temp = RESULT_DIR / "result.json.tmp"
        data = json.dumps(self.result, indent=1, sort_keys=False)
        temp.write_text(data, encoding="utf-8")
        os.replace(temp, RESULT_JSON)
        summary = ""
        if read_windows_bench is not None:
            try:
                summary = read_windows_bench.render_report(self.result)
            except Exception as error:
                summary = "Summary could not be rendered: %s\n" % self.sanitize(error)
        else:
            summary = "Summary renderer unavailable: %s\n" % getattr(sys.modules[__name__], "_READ_ERROR", "")
        try:
            SUMMARY_TXT.write_text(summary, encoding="utf-8")
        except OSError:
            pass

    def run_part(self, name, fn, label):
        part = {"ok": False, "error": None, "seconds": 0.0, "data": None}
        started = time.perf_counter()
        print("[%s] %s ..." % (time.strftime("%H:%M:%S"), label), flush=True)
        try:
            forced = [x.strip() for x in os.environ.get("SIDETAB_BENCH_FORCE_FAIL", "").split(",") if x.strip()]
            if name in forced:
                raise RuntimeError("forced failure for test")
            data = fn()
            part["data"] = data
            part["ok"] = True
            if isinstance(data, dict) and data.get("ok") is False:
                part["ok"] = False
                part["error"] = self.sanitize(data.get("error") or "part reported failure")
        except Exception as error:
            part["error"] = self.sanitize("%s: %s" % (type(error).__name__, error))
            print("  part failed: %s" % part["error"], flush=True)
        part["seconds"] = round(time.perf_counter() - started, 2)
        self.result["parts"][name] = part
        self.write_result()
        return part

    def run_native(self, mode, out_json, extra_args=(), timeout=300):
        if not NATIVE.is_file():
            raise RuntimeError("native helper is missing")
        out_json = Path(out_json)
        log_path = WORK / ("native_%s.log" % mode)
        cmd = [str(NATIVE), mode, "--out", str(out_json)] + [str(x) for x in extra_args]
        flags = 0x08000000 if os.name == "nt" else 0
        with open(log_path, "w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
            self.job.assign(proc)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                raise RuntimeError("native %s timed out after %ss" % (mode, timeout))
        if code != 0:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-400:] if log_path.exists() else ""
            raise RuntimeError("native %s exited with code %s: %s" % (mode, code, tail.strip()))
        if not out_json.is_file():
            raise RuntimeError("native %s wrote no JSON" % mode)
        return json.loads(out_json.read_text(encoding="utf-8"))

    def part_system(self):
        print("  Collecting machine info and checking the folder ...", flush=True)
        # before snapshot (outside the package folder and registry keys)
        win_env = os.environ
        temp_dir = win_env.get("TEMP") or win_env.get("TMP") or ""
        appdata = win_env.get("APPDATA") or ""
        localappdata = win_env.get("LOCALAPPDATA") or ""
        startup = os.path.join(appdata, r"Microsoft\Windows\Start Menu\Programs\Startup")
        programdata = win_env.get("ProgramData") or r"C:\ProgramData"
        labels = {
            "appdata_sidetab": os.path.join(appdata, "Sidetab") if appdata else "",
            "localappdata_sidetab": os.path.join(localappdata, "Sidetab") if localappdata else "",
            "startup_folder": startup,
        }
        named_specs = [
            ("drivers_drs0", os.path.join(programdata, "NVIDIA Corporation", "Drs", "nvdrsdb0.bin")),
            ("drivers_drs1", os.path.join(programdata, "NVIDIA Corporation", "Drs", "nvdrsdb1.bin")),
        ]
        self.before_clean = win_support.snapshot_cleanliness(str(BASE), labels)
        self.before_clean["named"] = win_support.snapshot_named_files(named_specs)
        # temp snapshot restricted to names containing sidetab
        if temp_dir:
            self.before_clean["files"]["temp_sidetab_named"] = win_support.snapshot_file_tree(
                temp_dir, max_files=500, name_contains="sidetab")

        # Ask the user to quit a running Sidetab; never kill it.
        sidetab_waited = 0.0
        running = win_support.detect_sidetab()
        if running:
            names = ", ".join(sorted({x["name"] for x in running}))
            print("")
            print("Sidetab is running (%s)." % names)
            print("Please quit Sidetab from its tray icon now. This benchmark will never kill it.")
            print("Waiting up to 120 seconds for Sidetab to close ...", flush=True)
            deadline = time.perf_counter() + 120.0
            while running and time.perf_counter() < deadline:
                time.sleep(2.0)
                running = win_support.detect_sidetab()
                sidetab_waited += 2.0
            if running:
                print("  Still running; continuing anyway (later parts may report errors).", flush=True)
            else:
                print("  Sidetab closed; continuing.", flush=True)
        machine = self.run_native("info", WORK / "system.json", timeout=30)
        self.before_machine = machine
        self.native_info = machine
        return {
            "ok": True,
            "machine": machine,
            "sidetab_running_before": bool(running),
            "sidetab_waited_seconds": sidetab_waited,
            "nvapi_guard_env": os.environ.get("SIDETAB_NO_GPU_PROFILE"),
            "network": "loopback only (SIDETAB_BIND_LOOPBACK=1; old engine built with loopback bind)",
            "python_version": sys.version.split()[0],
            "package_engines": {
                "new": {"size_bytes": NEW_ENGINE.stat().st_size if NEW_ENGINE.is_file() else None,
                        "sha256": win_support.sha256_file(NEW_ENGINE) if NEW_ENGINE.is_file() else None},
                "old": {"size_bytes": OLD_ENGINE.stat().st_size if OLD_ENGINE.is_file() else None,
                        "sha256": win_support.sha256_file(OLD_ENGINE) if OLD_ENGINE.is_file() else None},
            },
            "native_helper_sha256": win_support.sha256_file(NATIVE) if NATIVE.is_file() else None,
        }

    def make_templates(self, env):
        templates = {}
        for side, engine in (("old", OLD_ENGINE), ("new", NEW_ENGINE)):
            engine_tpl = WORK / "templates" / side / "engine"
            probe_tpl = WORK / "templates" / side / "probe"
            if not engine.is_file():
                templates[side] = (None, None)
                continue
            run_dir = WORK / "templates" / side / "warmup_run"
            rec = run_engine_once(
                run_dir, engine, side, "classic", 0, 7970 if side == "old" else 7971,
                min(1.0, SECONDS), template_engine_dir=None, template_probe_dir=None,
                job=self.job, env=env, keep_run_dir=True)
            if rec.get("ok"):
                copy_dir_files(run_dir / "engine", engine_tpl)
                copy_dir_files(run_dir / "probe", probe_tpl)
            else:
                print("  warmup %s failed: %s" % (side, self.sanitize(rec.get("error"))), flush=True)
            shutil.rmtree(run_dir, ignore_errors=True)
            templates[side] = (engine_tpl if engine_tpl.is_dir() else None,
                               probe_tpl if probe_tpl.is_dir() else None)
        return templates

    def part_engines(self):
        env = os.environ.copy()
        if not NEW_ENGINE.is_file():
            raise RuntimeError("new engine is missing")
        if not OLD_ENGINE.is_file():
            raise RuntimeError("old engine is missing")
        templates = self.make_templates(env)
        self.templates = templates
        modes = ["classic", "tiled", "hybrid", "stills"]
        runs = []
        errors = []
        port = 7980
        round_count = max(1, ROUNDS)
        for scenario in modes:
            for r in range(1, round_count + 1):
                order = [("old", OLD_ENGINE), ("new", NEW_ENGINE)]
                if r % 2 == 0:
                    order.reverse()
                for side, engine in order:
                    port = 7980 + ((port - 7980 + 1) % 12)
                    out_dir = WORK / "engines" / ("%s_%s_r%d" % (scenario, side, r))
                    etpl, ptpl = templates.get(side, (None, None))
                    rec = run_engine_once(
                        out_dir, engine, side, scenario, r, port, SECONDS,
                        template_engine_dir=etpl, template_probe_dir=ptpl,
                        job=self.job, env=env)
                    rec["order"] = "first" if side == order[0][0] else "second"
                    if rec.get("error"):
                        rec["error"] = self.sanitize(rec["error"])
                    if rec.get("ok"):
                        if side == "new" and rec.get("nvapi_guard_observed"):
                            self.nvapi_guard_observed = True
                    else:
                        errors.append("%s round %d %s: %s" % (scenario, r, side, rec.get("error")))
                    print("  %s round %d %s: %s" % (
                        scenario, r, side, "ok" if rec.get("ok") else "FAILED"), flush=True)
                    runs.append(rec)
                    self.result["parts"]["engines"] = {
                        "ok": False, "error": None, "seconds": 0.0,
                        "data": {
                            "ok": not errors,
                            "seconds": SECONDS,
                            "rounds": round_count,
                            "runs": runs,
                            "errors": errors,
                        },
                    }
                    self.write_result()
        ok = bool(runs) and not errors
        data = {
            "ok": ok,
            "seconds": SECONDS,
            "rounds": round_count,
            "modes": modes,
            "runs": runs,
            "errors": errors,
            "nvapi_guard_observed": self.nvapi_guard_observed,
            "old_engine_note": "old Rust engine at a7f1934 has no NVAPI code",
        }
        if errors:
            print("  engine errors: %d" % len(errors), flush=True)
        return data

    def part_roles(self):
        """New engine only: thread priorities against MMCSS, idle and with every core busy."""
        if not NEW_ENGINE.is_file():
            raise RuntimeError("new engine is missing")
        etpl, ptpl = self.templates.get("new", (None, None))
        print("  Half of these runs keep all CPU cores busy for a few seconds each.", flush=True)
        runs = []
        errors = []
        port = 7960
        for scenario in ROLE_SCENARIOS:
            for load_name in ("idle", "loaded"):
                for r in range(1, ROLE_ROUNDS + 1):
                    order = ["priority", "mmcss"]
                    if r % 2 == 0:
                        order.reverse()
                    for variant in order:
                        port = 7960 + ((port - 7960 + 1) % 8)
                        env = os.environ.copy()
                        env["SIDETAB_THREAD_ROLE"] = variant
                        rec = run_engine_once(
                            WORK / "roles" / ("%s_%s_%s_r%d" % (load_name, scenario, variant, r)),
                            NEW_ENGINE, variant, scenario, r, port, ROLE_SECONDS,
                            template_engine_dir=etpl, template_probe_dir=ptpl,
                            job=self.job, env=env, engine_high_priority=False,
                            cpu_load=load_name == "loaded")
                        rec["load"] = load_name
                        rec.pop("frame_intervals_ms", None)
                        rec.pop("gpu", None)
                        if rec.get("error"):
                            rec["error"] = self.sanitize(rec["error"])
                        if not rec.get("ok"):
                            errors.append("%s %s round %d %s: %s" % (
                                load_name, scenario, r, variant, rec.get("error")))
                        elif rec.get("thread_role_seen") != variant:
                            errors.append("%s %s round %d %s: the engine did not report this thread role" % (
                                load_name, scenario, r, variant))
                        print("  %s %s round %d %s: %s" % (
                            load_name, scenario, r, variant,
                            "ok" if rec.get("ok") else "FAILED"), flush=True)
                        runs.append(rec)
        return {
            "ok": not errors,
            "error": errors[0] if errors else None,
            "seconds": ROLE_SECONDS,
            "rounds": ROLE_ROUNDS,
            "cpus": os.cpu_count(),
            "scenarios": list(ROLE_SCENARIOS),
            "runs": runs,
            "errors": errors,
        }

    def part_capture(self):
        if not NATIVE.is_file():
            raise RuntimeError("native helper is missing")
        capture_seconds = 0.6 if FAST else 1.1
        passes = 1 if FAST else 2
        role_rounds = 1 if FAST else 4
        est_seconds = (4 * 4 * passes + 2 * 2 * 2 * role_rounds) * (capture_seconds + 0.45)
        print("")
        print("Capture test: a borderless test window will cover the main display for about %d seconds." % int(est_seconds + 8))
        print("It closes itself at the end. No screen images are stored; only timings and numbers.")
        print("Its second half keeps all CPU cores busy for under half a minute.")
        print("Please do not touch the mouse or keyboard until it finishes.", flush=True)
        for left in (4, 3, 2, 1):
            print("  capture test starts in %d ..." % left, flush=True)
            time.sleep(1.0)
        data = self.run_native(
            "capture", WORK / "capture.json",
            extra_args=("--seconds", str(capture_seconds), "--passes", str(passes),
                        "--role-rounds", str(role_rounds)),
            timeout=300,
        )
        if not data.get("window_closed"):
            data["warning"] = "test window did not confirm closing"
        first_error = None
        any_samples = False
        for scenario_variants in (data.get("scenarios") or {}).values():
            for passes_list in (scenario_variants or {}).values():
                for p in passes_list or []:
                    if isinstance(p, dict):
                        if p.get("error") and not first_error:
                            first_error = p.get("error")
                        if ((p.get("capture_ms") or {}).get("samples") or []):
                            any_samples = True
        for load in ((data.get("roles") or {}).get(name) for name in ("idle", "loaded")):
            for variant in (load or {}).values():
                for p in (x for passes_list in variant.values() for x in passes_list):
                    if p.get("error") and not first_error:
                        first_error = p.get("error")
        if first_error:
            data["error"] = first_error
        if not any_samples and first_error:
            data["ok"] = False
        return data

    def part_regions(self):
        data = self.run_native("regions", WORK / "regions.json", timeout=180)
        return data

    def part_copy(self):
        """Tiles, lossless regions and regions with copy on the real GPU."""
        if not NEW_ENGINE.is_file():
            raise RuntimeError("new engine is missing")
        import copy_part

        def report(data):
            self.result["parts"]["copy"] = {"ok": False, "error": None, "seconds": 0.0, "data": data}
            self.write_result()

        data = copy_part.run(NEW_ENGINE, rounds=1 if FAST else 2, on_spawn=self.job.assign,
                             out_root=str(WORK), report=report)
        for record in data["runs"]:
            for key in ("error", "texture_error"):
                if record.get(key):
                    record[key] = self.sanitize(record[key])
            record["error_examples"] = [self.sanitize(x) for x in record.get("error_examples", [])]
        data["errors"] = [self.sanitize(x) for x in data["errors"]]
        data["error"] = data["errors"][0] if data["errors"] else None
        return data

    def part_encoders(self):
        enc_dir = WORK / "encoders"
        if enc_dir.exists():
            shutil.rmtree(enc_dir, ignore_errors=True)
        enc_dir.mkdir(parents=True, exist_ok=True)
        data = self.run_native(
            "encoders", WORK / "encoders.json",
            extra_args=("--work", str(enc_dir)),
            timeout=900 if not FAST else 300,
        )
        decode_errors = []
        for backend in data.get("backends", []):
            tests = backend.get("tests", {})
            for name, test in tests.items():
                if not isinstance(test, dict) or not test.get("file") or not test.get("ref"):
                    continue
                path = enc_dir / test["file"]
                ref = enc_dir / test["ref"]
                expected = None
                if name.startswith("size_") or name.startswith("fps_"):
                    expected = test.get("frames")
                elif name == "keyframe":
                    expected = test.get("frames")
                elif name == "concurrent_4":
                    expected = test.get("frames_per_encoder")
                verify = decode_check.verify_encoder_file(
                    str(path), str(ref), int(test.get("ref_width", 0)),
                    int(test.get("ref_height", 0)), expected)
                if verify.get("error"):
                    verify["error"] = self.sanitize(verify["error"])
                test["decode"] = verify
                if not verify.get("ok"):
                    decode_errors.append("%s/%s: %s" % (
                        backend.get("key"), name, verify.get("error")))
        shutil.rmtree(enc_dir, ignore_errors=True)
        data["decode_errors"] = decode_errors
        data["decode_dependencies"] = "PyAV + Pillow wheels bundled in the package"
        return data

    def part_timers(self):
        return self.run_native("timers", WORK / "timers.json", timeout=180)

    def part_cleanliness(self):
        win_env = os.environ
        temp_dir = win_env.get("TEMP") or win_env.get("TMP") or ""
        appdata = win_env.get("APPDATA") or ""
        localappdata = win_env.get("LOCALAPPDATA") or ""
        startup = os.path.join(appdata, r"Microsoft\Windows\Start Menu\Programs\Startup")
        programdata = win_env.get("ProgramData") or r"C:\ProgramData"
        labels = {
            "appdata_sidetab": os.path.join(appdata, "Sidetab") if appdata else "",
            "localappdata_sidetab": os.path.join(localappdata, "Sidetab") if localappdata else "",
            "startup_folder": startup,
        }
        after_clean = win_support.snapshot_cleanliness(str(BASE), labels)
        named_specs = [
            ("drivers_drs0", os.path.join(programdata, "NVIDIA Corporation", "Drs", "nvdrsdb0.bin")),
            ("drivers_drs1", os.path.join(programdata, "NVIDIA Corporation", "Drs", "nvdrsdb1.bin")),
        ]
        after_clean["named"] = win_support.snapshot_named_files(named_specs)
        if temp_dir:
            after_clean["files"]["temp_sidetab_named"] = win_support.snapshot_file_tree(
                temp_dir, max_files=500, name_contains="sidetab")
        diffs = []
        other_hkcu_run = 0
        for section in ("registry", "files", "named"):
            before_map = (self.before_clean or {}).get(section, {})
            after_map = after_clean.get(section, {})
            for key in sorted(set(before_map) | set(after_map)):
                if before_map.get(key) == after_map.get(key):
                    continue
                if section == "registry" and key == "hkcu_run":
                    related, unrelated = win_support.registry_changes(
                        before_map.get(key), after_map.get(key))
                    other_hkcu_run += len(unrelated)
                    if not related:
                        continue
                diffs.append("%s/%s" % (section, key))
        leftover = win_support.processes_under(str(BASE))
        leftover_public = [{"name": p["name"], "pid": p["pid"]} for p in leftover
                           if p["pid"] != os.getpid()]
        after_machine = {}
        try:
            after_machine = self.run_native("info", WORK / "system_after.json", timeout=30)
        except Exception:
            after_machine = {}
        displays_unchanged = None
        if self.before_machine and after_machine:
            displays_unchanged = self.before_machine.get("displays") == after_machine.get("displays")
        guard = {
            "env": "SIDETAB_NO_GPU_PROFILE=1",
            "new_engine_skipped_log": bool(self.nvapi_guard_observed),
            "old_engine_has_nvapi": False,
            "old_engine_note": "old Rust engine at a7f1934 has no NVAPI code",
            "drs_files_unchanged": before_clean_named_equal(self, after_clean),
        }
        return {
            "ok": not diffs and not leftover_public and displays_unchanged is not False,
            "outside_differences": diffs,
            "other_hkcu_run_changes": other_hkcu_run,
            "leftover_processes": leftover_public,
            "displays_unchanged": displays_unchanged,
            "nvapi_guard": guard,
            "registry_checked": ["HKCU Run", "HKCU Software\\Sidetab", "HKLM NVIDIA Global\\NvDRS"],
            "folders_checked": ["TEMP names matching sidetab", "APPDATA Sidetab",
                                "LOCALAPPDATA Sidetab", "Startup folder",
                                "ProgramData NVIDIA Drm files"],
            "note": "Diffs only mean a Sidetab-related change happened while the benchmark ran; "
                    "other HKCU Run changes are counted, but no paths, names or values are stored.",
        }


def before_clean_named_equal(bench, after_clean):
    before = (bench.before_clean or {}).get("named", {})
    after = after_clean.get("named", {})
    return before == after


def write_zip():
    if RESULT_ZIP.exists():
        try:
            RESULT_ZIP.unlink()
        except OSError:
            pass
    tmp = BASE / "sidetab-benchmark-result.zip.tmp"
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError:
            pass
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
        if RESULT_JSON.is_file():
            archive.write(RESULT_JSON, "result.json")
        if SUMMARY_TXT.is_file():
            archive.write(SUMMARY_TXT, "summary.txt")
    os.replace(tmp, RESULT_ZIP)


def main(argv=None):
    paragraph = argparse.ArgumentParser(description="Sidetab PC benchmark")
    paragraph.add_argument("--no-pause", action="store_true", help="accepted by the .cmd entry")
    args = paragraph.parse_args(argv)
    os.environ.setdefault("SIDETAB_NO_GPU_PROFILE", "1")
    os.environ["SIDETAB_BIND_LOOPBACK"] = "1"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PYTHONNOUSERSITE"] = "1"
    if WORK.exists():
        shutil.rmtree(WORK, ignore_errors=True)
    if RESULT_DIR.exists():
        shutil.rmtree(RESULT_DIR, ignore_errors=True)
    if RESULT_ZIP.exists():
        try:
            RESULT_ZIP.unlink()
        except OSError:
            pass
    WORK.mkdir(parents=True, exist_ok=True)
    RESULT_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["TMP"] = str(WORK)
    os.environ["TEMP"] = str(WORK)
    os.environ["TMPDIR"] = str(WORK)
    import tempfile
    tempfile.tempdir = str(WORK)

    bench = Bench(args)
    bench.replacements = [
        (str(BASE), "<package>"),
        (str(WORK), "<work>"),
        (str(Path.home()), "<home>"),
        (os.environ.get("USERNAME", ""), "<user>"),
        (os.environ.get("USERPROFILE", ""), "<user>"),
        (os.environ.get("COMPUTERNAME", ""), "<host>"),
    ]
    bench.job = win_support.Job()
    roles_est = 2 * len(ROLE_SCENARIOS) * ROLE_ROUNDS * 2 * (ROLE_SECONDS + 2.5)
    total_est = 8 + (ROUNDS * 4 * 2 * (SECONDS + 2.2)) + roles_est + 115 + 8 + 130 + 35 + 8 + 5
    if FAST:
        total_est = 90
    started = time.perf_counter()
    print("Sidetab PC benchmark")
    print("====================")
    print("About %d minute(s). Nothing is installed. No admin rights are needed." % max(1, int(round(total_est / 60.0))))
    print("No registry changes. No display mode changes. No NVIDIA profile changes (SIDETAB_NO_GPU_PROFILE=1).")
    print("The screen is kept awake while it runs and restored at the end. One borderless test window opens")
    print("briefly for capture tests. Results stay inside this folder. Only numbers and hashes are saved.")
    print("", flush=True)

    part_plan = [
        ("system", "Machine info and folder check", 8),
        ("engines", "Old Rust engine vs new Blood engine (interleaved)", max(30, int(ROUNDS * 4 * 2 * (SECONDS + 2.2)))),
        ("roles", "Thread priorities vs MMCSS, idle and with a busy CPU", max(20, int(roles_est))),
        ("capture", "Capture variants using a test window", 115),
        ("regions", "Lossless regions on the GPU", 10),
        ("copy", "Tiles vs lossless regions vs regions with copy, checked pictures", 130),
        ("encoders", "Hardware encoders (NVENC and Media Foundation)", 35),
        ("timers", "Timers and queue wake-ups", 8),
        ("cleanliness", "Before/after check", 5),
    ]
    with win_support.KeepAwake():
        try:
            for index, (name, label, estimate) in enumerate(part_plan, start=1):
                elapsed = time.perf_counter() - started
                left = max(0, total_est - elapsed)
                print("[%d/%d] %s (elapsed %d:%02d, ~%d:%02d left)" % (
                    index, len(part_plan), label, int(elapsed // 60), int(elapsed % 60),
                    int(left // 60), int(left % 60)), flush=True)
                fn = getattr(bench, "part_" + name)
                bench.run_part(name, fn, label)
            bench.result["status"] = "complete"
            bench.result["elapsed_seconds"] = round(time.perf_counter() - started, 2)
            bench.result["finished_utc"] = now_iso()
            bench.write_result()
            write_zip()
            summary = SUMMARY_TXT.read_text(encoding="utf-8", errors="replace") if SUMMARY_TXT.is_file() else ""
            print("")
            print(summary)
            print("")
            print("Result file saved next to Run-Sidetab-Bench.cmd: sidetab-benchmark-result.zip (%d bytes)" % (
                RESULT_ZIP.stat().st_size if RESULT_ZIP.is_file() else 0))
            print("Send that one file back. Elapsed: %d:%02d." % (
                int((time.perf_counter() - started) // 60), int((time.perf_counter() - started) % 60)))
        finally:
            bench.job.close()
            shutil.rmtree(WORK, ignore_errors=True)
    return 0 if RESULT_ZIP.is_file() else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nCancelled.", flush=True)
        sys.exit(130)
