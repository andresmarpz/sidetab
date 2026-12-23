#!/usr/bin/env python3
"""Offline checks for tools/read_windows_bench.py recommendations."""
import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLS))
import read_windows_bench as reader


def make_capture(variant_samples):
    scenarios = {}
    for variant, samples in variant_samples.items():
        scenarios[variant] = [{
            "ok": True, "frames": len(samples), "timeouts": 0,
            "capture_ms": {"p50": sorted(samples)[len(samples) // 2], "samples": samples},
            "thread_cpu_ms_per_frame": 0.1, "thread_cpu_ms_per_second": 1.0,
        }]
    return {"small": scenarios, "full": {}, "cursor": {}, "static": {}}


def base_result():
    return {"schema": 1, "status": "complete", "parts": {}}


def test_capture_noise():
    result = base_result()
    def variant_samples(v):
        base = 2.005 if v == "stale-cpu" else 2.01
        return [base + (i % 3) * 0.0001 for i in range(40)]
    result["parts"]["capture"] = {"ok": True, "data": {
        "ok": True,
        "scenarios": {
            "small": {v: [{"ok": True, "frames": 40, "timeouts": 0,
                           "capture_ms": {"p50": 2.01, "samples": variant_samples(v)},
                           "thread_cpu_ms_per_frame": 0.1,
                           "thread_cpu_ms_per_second": 1.0}]
                      for v in ("stale-gpu", "stale-cpu", "full-gpu", "full-cpu")},
            "full": {}, "cursor": {}, "static": {},
        },
    }}
    _, rec = reader.capture_section(result)
    assert rec["recommendation"] == "Noise too high", rec


def test_capture_switch():
    result = base_result()
    fast = [1.0] * 40
    slow = [2.0] * 40
    result["parts"]["capture"] = {"ok": True, "data": {
        "ok": True,
        "scenarios": {
            "small": {
                "stale-gpu": [{"ok": True, "frames": 40, "capture_ms": {"p50": 2.0, "samples": slow},
                               "thread_cpu_ms_per_frame": 0.1, "thread_cpu_ms_per_second": 1.0}],
                "stale-cpu": [{"ok": True, "frames": 40, "capture_ms": {"p50": 1.0, "samples": fast},
                               "thread_cpu_ms_per_frame": 0.1, "thread_cpu_ms_per_second": 1.0}],
            },
            "full": {}, "cursor": {}, "static": {},
        },
    }}
    _, rec = reader.capture_section(result)
    assert rec["recommendation"] == "Use stale-cpu", rec
    result["parts"]["capture"]["data"]["hardware"] = False
    _, rec = reader.capture_section(result)
    assert rec["recommendation"] == "Noise too high", rec


def test_regions_noise_and_clear():
    engine_runs = []
    for engine, reply in (("old", 4.0), ("new", 4.0)):
        engine_runs.append({
            "engine": engine, "ok": True,
            "perf": {
                "still.read": {"p50": reply - 0.5}, "still.png": {"p50": 0.5},
                "set.encode": {"p50": 3.0},
            },
        })
    result = base_result()
    result["parts"]["engines"] = {"data": {"runs": engine_runs}}
    result["parts"]["regions"] = {"ok": True, "data": {
        "ok": True, "ops": {},
        "full_canvas": {"total_ms": {"p50": 4.0, "p95": 4.1,
                                     "samples": [4.0 + (i % 2) * 0.01 for i in range(20)]}},
        "pack_split": {}, "small": {},
    }}
    _, rec = reader.regions_section(result)
    assert rec["recommendation"].startswith("Noise too high"), rec
    result["parts"]["regions"]["data"]["full_canvas"]["total_ms"]["samples"] = [1.0] * 20
    result["parts"]["regions"]["data"]["full_canvas"]["total_ms"]["p50"] = 1.0
    _, rec = reader.regions_section(result)
    assert rec["recommendation"].startswith("REGIONS_DEFAULT = true"), rec
    result["parts"]["regions"]["data"]["full_canvas"]["total_ms"]["samples"] = [9.0] * 20
    result["parts"]["regions"]["data"]["full_canvas"]["total_ms"]["p50"] = 9.0
    _, rec = reader.regions_section(result)
    assert rec["recommendation"].startswith("REGIONS_DEFAULT = false"), rec
    result["parts"]["regions"]["data"]["hardware"] = False
    _, rec = reader.regions_section(result)
    assert rec["recommendation"].startswith("Noise too high (software WARP"), rec


def test_engine_losses_first():
    runs = []
    for rnd in (1, 2, 3):
        runs.append({"engine": "old", "scenario": "classic", "round": rnd, "ok": True,
                     "protocol_reply_ms": 100.0, "connect_first_frame_ms": 10.0,
                     "cpu_per_frame_ms": 5.0, "fps": 60.0, "peak_mem_mb": 100.0,
                     "steady_mem_mb": 90.0, "frame_intervals_ms": [16.6] * 30})
        runs.append({"engine": "new", "scenario": "classic", "round": rnd, "ok": True,
                     "protocol_reply_ms": 120.0, "connect_first_frame_ms": 8.0,
                     "cpu_per_frame_ms": 3.0, "fps": 60.0, "peak_mem_mb": 110.0,
                     "steady_mem_mb": 80.0, "frame_intervals_ms": [16.6] * 30})
    result = base_result()
    result["parts"]["engines"] = {"data": {"ok": True, "runs": runs}}
    lines = reader.engine_table(result)
    text = "\n".join(lines)
    loss_index = text.find("| classic | start to first protocol reply")
    win_index = text.find("| classic | connect to first frame")
    assert loss_index != -1 and win_index != -1
    assert loss_index < win_index, "losses are not listed first"


def test_gpu_like_with_like():
    result = base_result()
    runs = [
        {"engine": "old", "scenario": "classic", "round": 1, "ok": True,
         "gpu": {"source": "pdh", "samples": 10, "total_samples": 10,
                 "total_util_avg_pct": 10.0, "total_util_max_pct": 30.0,
                 "process_visible": False, "process_samples": 0,
                 "process_util_avg_pct": None, "process_util_max_pct": None,
                 "note": "process not visible to the counter"}},
        {"engine": "new", "scenario": "classic", "round": 1, "ok": True,
         "gpu": {"source": "pdh", "samples": 10, "total_samples": 10,
                 "total_util_avg_pct": 9.0, "total_util_max_pct": 25.0,
                 "process_visible": True, "process_samples": 10,
                 "process_util_avg_pct": 0.0, "process_util_max_pct": 0.0}},
    ]
    result["parts"]["engines"] = {"data": {"runs": runs}}
    text = "\n".join(reader.engine_table(result))
    assert "| Mode | Old process | New process | Old whole machine | New whole machine |" in text, text
    row = next(line for line in text.splitlines() if line.startswith("| classic |"))
    assert "| classic | n/a (process not visible to the counter) | 0.0 / 0.0 | 10.0 / 30.0 | 9.0 / 25.0 |" == row, row


def role_result(loaded_mmcss_ms):
    runs = []
    for load in ("idle", "loaded"):
        for rnd in range(1, 6):
            for role in ("priority", "mmcss"):
                value = loaded_mmcss_ms if load == "loaded" and role == "mmcss" else 10.0
                runs.append({"engine": role, "thread_role_seen": role, "load": load, "scenario": "classic",
                             "round": rnd, "ok": True, "perf": {"cap.sent": {"p50": value, "p95": value}}})
    capture_pass = {"ok": True, "frames": 30, "capture_ms": {"p50": 2.0, "p95": 3.0, "p99": 4.0}}
    both = {role: {"small": [capture_pass] * 4} for role in ("priority", "mmcss")}
    result = base_result()
    result["parts"]["roles"] = {"data": {"runs": runs}}
    result["parts"]["capture"] = {"data": {"roles": {"mmcss_joined": True, "idle": both, "loaded": both}}}
    return result


def test_thread_role_verdict():
    for loaded_mmcss_ms, want in ((6.0, "Use MMCSS"), (10.1, "Keep thread priorities"),
                                  (14.0, "Keep thread priorities")):
        _, rec = reader.roles_section(role_result(loaded_mmcss_ms))
        assert rec["recommendation"] == want, (loaded_mmcss_ms, rec)


if __name__ == "__main__":
    for fn in (test_capture_noise, test_capture_switch, test_regions_noise_and_clear,
               test_engine_losses_first, test_gpu_like_with_like, test_thread_role_verdict):
        fn()
        print(fn.__name__, "ok")
