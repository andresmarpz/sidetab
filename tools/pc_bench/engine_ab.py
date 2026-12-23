#!/usr/bin/env python3
"""Engine-only interleaved runner for Windows loss measurements.

Runs from inside the extracted Sidetab-PC-Bench package so every run uses the same
bench_runner.run_engine_once path, probe flags and warmup templates as the package.
"""
import argparse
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


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", default="classic")
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--seconds", type=float, default=4.0)
    parser.add_argument("--pair", choices=("old-new", "old-old", "new-only"), default="old-new")
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    env = os.environ.copy()
    env["SIDETAB_NO_GPU_PROFILE"] = "1"
    env["SIDETAB_BIND_LOOPBACK"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for item in args.env:
        key, sep, value = item.partition("=")
        if not sep:
            parser.error("--env expects KEY=VALUE")
        env[key] = value

    old_path = bench_runner.OLD_ENGINE
    new_path = bench_runner.NEW_ENGINE
    if not old_path.is_file() or not new_path.is_file():
        raise SystemExit("package engines are missing")

    work = bench_runner.WORK
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    os.environ["TMP"] = str(work)
    os.environ["TEMP"] = str(work)
    os.environ["TMPDIR"] = str(work)

    sides = [("old", old_path), ("new", new_path)]
    if args.pair == "old-old":
        sides = [("old", old_path), ("new", old_path)]
    elif args.pair == "new-only":
        sides = [("new", new_path)]

    templates = {}
    for side, engine in sides:
        tpl_root = work / "templates" / side
        engine_tpl = tpl_root / "engine"
        probe_tpl = tpl_root / "probe"
        warm = tpl_root / "warmup"
        rec = bench_runner.run_engine_once(
            warm, engine, side, "classic", 0, 7970 if side == "old" else 7971,
            min(1.0, args.seconds), template_engine_dir=None, template_probe_dir=None,
            job=None, env=env, keep_run_dir=True)
        if rec.get("ok"):
            bench_runner.copy_dir_files(warm / "engine", engine_tpl)
            bench_runner.copy_dir_files(warm / "probe", probe_tpl)
        else:
            print("warmup %s failed: %s" % (side, rec.get("error")), flush=True)
        shutil.rmtree(warm, ignore_errors=True)
        templates[side] = (engine_tpl if engine_tpl.is_dir() else None,
                           probe_tpl if probe_tpl.is_dir() else None)

    runs = []
    errors = []
    port = 7980
    scenario = args.scenario
    for round_number in range(1, args.rounds + 1):
        order = list(sides)
        if round_number % 2 == 0 and len(order) > 1:
            order.reverse()
        for index, (side, engine) in enumerate(order):
            port = 7980 + ((port - 7980 + 1) % 12)
            out_dir = work / "engines" / ("%s_%s_r%d" % (scenario, side, round_number))
            etpl, ptpl = templates.get(side, (None, None))
            rec = bench_runner.run_engine_once(
                out_dir, engine, side, scenario, round_number, port, args.seconds,
                template_engine_dir=etpl, template_probe_dir=ptpl,
                job=None, env=env)
            rec["order"] = "first" if index == 0 else "second"
            if rec.get("error"):
                rec["error"] = bench_runner.sanitize(rec["error"], [])
            if not rec.get("ok"):
                errors.append("%s round %d %s: %s" % (
                    scenario, round_number, side, rec.get("error")))
            runs.append(rec)
            print("%s round %d %s: %s fps=%s p95=%s mem=%s/%s" % (
                scenario, round_number, side, "ok" if rec.get("ok") else "FAILED",
                round(float(rec.get("fps") or 0.0), 2),
                round(float(rec.get("frame_interval_p95_ms") or 0.0), 2),
                round(float(rec.get("steady_mem_mb") or 0.0), 1),
                round(float(rec.get("peak_mem_mb") or 0.0), 1)), flush=True)
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = out_path.with_suffix(out_path.suffix + ".tmp")
            payload = {
                "pair": args.pair,
                "scenario": scenario,
                "rounds": args.rounds,
                "seconds": args.seconds,
                "env": args.env,
                "runs": runs,
                "errors": errors,
                "finished": False,
                "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
            os.replace(tmp, out_path)
    payload["finished"] = True
    out_path = Path(args.out)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    os.replace(tmp, out_path)
    print("wrote %s (%d runs, %d errors)" % (out_path, len(runs), len(errors)), flush=True)
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
