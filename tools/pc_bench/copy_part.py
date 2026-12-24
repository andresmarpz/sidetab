#!/usr/bin/env python3
"""Tiles (the Windows default), lossless regions and regions with copy on moving scenes.

The engine gets its scripted frames as GPU textures, as capture delivers them. The latency lab's
tablet decodes and checks every picture. When a stream shows nothing from textures (the software
renderer cannot scale them), it runs again from CPU frames and is marked so. Part of the PC
benchmark; also runs alone:
    python tools/pc_bench/copy_part.py --engine build/sidetab-engine.exe
"""
import argparse
import os
import shutil
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for extra in (str(HERE), str(HERE.parent)):
    if extra not in sys.path:
        sys.path.insert(0, extra)

import latency_lab  # noqa: E402

# name, regions setting, copy offered
CONFIGS = (("tiles", False, False), ("regions", True, False), ("copy", True, True))
SCENES = ("page_scroll", "window_drag")
# A slow PC still gets every configuration once; the next round is skipped.
ROUND_BUDGET_S = 100.0


def set_env(name, value):
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def engine_complaints(out_dir):
    try:
        lines = (Path(out_dir) / "engine.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "no engine log"
    bad = [line for line in lines if any(word in line.lower() for word in ("fail", "error", "unsupported"))]
    return " | ".join(dict.fromkeys(bad or lines[-5:]))[:900]


def run_one(engine, scene, config, seed, on_spawn=None, out_root=None, frames="gpu"):
    name, regions, copy = config
    record = {"config": name, "scene": scene, "round": seed, "frames": frames, "ok": False, "error": None}
    saved = {key: os.environ.get(key) for key in ("SIDETAB_FAKE_GPU_FRAMES", "SIDETAB_REGION_COPY")}
    out_dir = None
    try:
        set_env("SIDETAB_FAKE_GPU_FRAMES", "1" if frames == "gpu" else None)
        set_env("SIDETAB_REGION_COPY", "1" if copy else None)
        sim = latency_lab.SimTablet(str(engine), scene, "usb", seed, regions=regions,
                                    on_spawn=on_spawn, out_root=out_root)
        result = sim.run()
        out_dir = result["out_dir"]
        scored = latency_lab.score_run(result)
        offered = (result["config"] or {}).get("regions")
        latency = scored["latency_ms"] or {}
        record["fps"] = scored["fps"]
        record["bytes"] = scored["bytes"]
        record["cpu_ms_per_frame"] = scored["engine_cpu_ms_per_frame"]
        record["latency_p50_ms"] = latency.get("p50")
        record["latency_p95_ms"] = latency.get("p95")
        record["copy_ops"] = scored["copy_ops"]
        record["picture_errors"] = sum(scored["errors"].values())
        record["error_examples"] = scored["error_examples"][:3]
        # A path that fell back would measure the wrong thing.
        if isinstance(offered, dict) != regions:
            record["error"] = "lossless regions were %s" % ("not on" if regions else "on")
        elif not scored["shown_changes"]:
            record["error"] = "no picture arrived: %s" % engine_complaints(out_dir)
            record["no_picture"] = True
        elif copy and not scored["copy_ops"]:
            record["error"] = "no COPY op was sent"
        elif record["picture_errors"]:
            record["error"] = "%d picture errors: %s" % (record["picture_errors"], record["error_examples"])
        else:
            record["ok"] = True
    except Exception as error:
        record["error"] = "%s: %s" % (type(error).__name__, error)
    finally:
        for key, value in saved.items():
            set_env(key, value)
        if out_dir:
            shutil.rmtree(out_dir, ignore_errors=True)
    return record


def summarize(runs):
    """One row per configuration and scene: medians over the rounds that gave numbers."""
    rows = []
    for scene in SCENES:
        for name, _, _ in CONFIGS:
            mine = [r for r in runs if r["config"] == name and r["scene"] == scene]
            row = {"config": name, "scene": scene, "runs": len(mine), "failed": sum(not r["ok"] for r in mine),
                   "frames": "cpu" if any(r["frames"] == "cpu" for r in mine) else "gpu"}
            for key in ("fps", "bytes", "cpu_ms_per_frame", "latency_p50_ms", "latency_p95_ms", "copy_ops"):
                values = [r[key] for r in mine if r.get(key) is not None]
                row[key] = statistics.median(values) if values else None
            rows.append(row)
    return rows


def run(engine, rounds=2, on_spawn=None, out_root=None, report=None):
    runs = []
    started = time.perf_counter()
    for round_number in range(1, rounds + 1):
        if round_number > 1 and time.perf_counter() - started > ROUND_BUDGET_S:
            break
        # Each round starts with another configuration, so none always runs on a cold or a hot GPU.
        order = CONFIGS[round_number - 1:] + CONFIGS[:round_number - 1]
        for scene in SCENES:
            for config in order:
                record = run_one(engine, scene, config, round_number, on_spawn, out_root)
                if record.get("no_picture"):
                    reason = record["error"]
                    record = run_one(engine, scene, config, round_number, on_spawn, out_root, frames="cpu")
                    record["texture_error"] = reason
                runs.append(record)
                print("  %s %s round %d, %s frames: %s" % (
                    scene, config[0], round_number, record["frames"],
                    "ok" if record["ok"] else "FAILED " + str(record["error"])), flush=True)
                if report:
                    report(data(runs))
    return data(runs)


def data(runs):
    errors = ["%s %s round %d: %s" % (r["scene"], r["config"], r["round"], r["error"]) for r in runs if not r["ok"]]
    return {"ok": bool(runs) and not errors, "error": errors[0] if errors else None,
            "runs": runs, "rows": summarize(runs), "errors": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    out = run(Path(args.engine).resolve(), rounds=args.rounds)
    for row in out["rows"]:
        print(row)
    for error in out["errors"]:
        print("ERROR: " + error)
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
