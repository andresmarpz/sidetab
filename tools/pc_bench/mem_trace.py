#!/usr/bin/env python3
"""Working-set / private-bytes / thread timeline for one package engine pair."""
import argparse
import ctypes
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import bench_runner  # noqa: E402
import win_support  # noqa: E402

if os.name == "nt":
    from ctypes import wintypes

    class PMC_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.Thread32First.restype = wintypes.BOOL
    k32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.Thread32Next.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    def thread_count(pid):
        snap = k32.CreateToolhelp32Snapshot(0x00000004, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return None
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        found = 0
        if k32.Thread32First(snap, ctypes.byref(entry)):
            while True:
                if entry.th32OwnerProcessID == pid:
                    found += 1
                if not k32.Thread32Next(snap, ctypes.byref(entry)):
                    break
        k32.CloseHandle(snap)
        return found

    original_sample = win_support.sample_process

    def sample_with_memory(proc):
        base = original_sample(proc)
        if base is None:
            return None
        handle = wintypes.HANDLE(int(proc._handle))
        ex = PMC_EX()
        ex.cb = ctypes.sizeof(ex)
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(ex), ex.cb):
            base["private_bytes"] = int(ex.PrivateUsage)
            base["pagefile_bytes"] = int(ex.PagefileUsage)
        base["threads"] = thread_count(proc.pid)
        base["sample_time"] = time.perf_counter()
        return base

    win_support.sample_process = sample_with_memory


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", default="hybrid")
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--seconds", type=float, default=4.0)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    captured = []

    class CapturingSampler(bench_runner.SamplerThread):
        def __init__(self, proc, interval=0.05):
            super().__init__(proc, interval)
            captured.append(self)

    bench_runner.SamplerThread = CapturingSampler

    env = os.environ.copy()
    env["SIDETAB_NO_GPU_PROFILE"] = "1"
    env["SIDETAB_BIND_LOOPBACK"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    old_path = bench_runner.OLD_ENGINE
    new_path = bench_runner.NEW_ENGINE
    work = bench_runner.WORK
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    os.environ["TMP"] = str(work)
    os.environ["TEMP"] = str(work)
    os.environ["TMPDIR"] = str(work)

    templates = {}
    for side, engine in (("old", old_path), ("new", new_path)):
        tpl_root = work / "templates" / side
        engine_tpl = tpl_root / "engine"
        probe_tpl = tpl_root / "probe"
        warm = tpl_root / "warmup"
        rec = bench_runner.run_engine_once(
            warm, engine, side, "classic", 0, 7970 if side == "old" else 7971,
            1.0, template_engine_dir=None, template_probe_dir=None,
            job=None, env=env, keep_run_dir=True)
        if rec.get("ok"):
            bench_runner.copy_dir_files(warm / "engine", engine_tpl)
            bench_runner.copy_dir_files(warm / "probe", probe_tpl)
        shutil.rmtree(warm, ignore_errors=True)
        templates[side] = (engine_tpl if engine_tpl.is_dir() else None,
                           probe_tpl if probe_tpl.is_dir() else None)

    runs = []
    for round_number in range(1, args.rounds + 1):
        order = [("old", old_path), ("new", new_path)]
        if round_number % 2 == 0:
            order.reverse()
        for side, engine in order:
            port = 7980 + ((round_number * 2 + (0 if side == "old" else 1)) % 12)
            out_dir = work / "engines" / ("%s_%s_r%d" % (args.scenario, side, round_number))
            captured.clear()
            etpl, ptpl = templates.get(side, (None, None))
            rec = bench_runner.run_engine_once(
                out_dir, engine, side, args.scenario, round_number, port, args.seconds,
                template_engine_dir=etpl, template_probe_dir=ptpl,
                job=None, env=env)
            samples = []
            if captured:
                for s in captured[0].samples:
                    samples.append({
                        "t": round(s.get("sample_time", 0.0) - captured[0].samples[0].get("sample_time", 0.0), 4),
                        "rss_mb": round(s["rss_bytes"] / (1024.0 * 1024.0), 3),
                        "peak_mb": round(s["peak_bytes"] / (1024.0 * 1024.0), 3),
                        "private_mb": round(s.get("private_bytes", 0) / (1024.0 * 1024.0), 3),
                        "pagefile_mb": round(s.get("pagefile_bytes", 0) / (1024.0 * 1024.0), 3),
                        "threads": s.get("threads"),
                    })
            rec["mem_samples"] = samples
            runs.append(rec)
            print("%s r%d %s ok=%s steady=%.2f peak=%.2f threads=%s samples=%d" % (
                args.scenario, round_number, side, rec.get("ok"),
                rec.get("steady_mem_mb") or 0.0, rec.get("peak_mem_mb") or 0.0,
                max((x["threads"] or 0) for x in samples) if samples else 0, len(samples)), flush=True)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({
        "scenario": args.scenario,
        "rounds": args.rounds,
        "seconds": args.seconds,
        "runs": runs,
    }, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
