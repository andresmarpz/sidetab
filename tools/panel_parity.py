#!/usr/bin/env python3
"""Compare Windows and macOS panel snapshots region by region.

The two platforms use different text rasterizers (DirectWrite/WARP vs CoreText/Metal),
so text edges are expected to differ at pixel level. Everything else — fills, borders,
device art meshes, icons, selected segments and spacing — should agree.

Checks:
  * whole-image MAE below `--whole-limit`;
  * every `--tile` square region below `--region-limit` (catches pale backdrops, missing
    fills, shifted borders and mesh seams);
  * long one-pixel straight defects (`--line-run` contiguous pixels on one row or column
    with mean channel difference above `--line-diff`) to catch crack/seam lines that a
    tile average could hide.

Usage:
    python tools/panel_parity.py --windows WIN_DIR --macos MAC_DIR [--json out.json]
"""
import argparse
import json
import os
import sys

from panel_snapshots import manifest, snap_size

DEFAULT_TILE = 16
DEFAULT_REGION_LIMIT = 12.0
DEFAULT_WHOLE_LIMIT = 2.0
DEFAULT_LINE_RUN = 24
DEFAULT_LINE_DIFF = 20.0


def load_rgb(path):
    from PIL import Image

    with Image.open(path) as image:
        return image.convert("RGB")


def compare_pair(win_path, mac_path, tile, region_limit, whole_limit, line_run, line_diff):
    import numpy as np

    a = np.asarray(load_rgb(win_path), dtype=np.float32)
    b = np.asarray(load_rgb(mac_path), dtype=np.float32)
    if a.shape != b.shape:
        return {
            "error": "size mismatch windows=%s macos=%s" % (a.shape[1::-1], b.shape[1::-1]),
            "failed": True,
        }
    diff = np.abs(a - b)
    per_pixel = diff.mean(axis=2)
    whole = float(per_pixel.mean())

    height, width = per_pixel.shape
    rows = height // tile
    cols = width // tile
    trimmed = per_pixel[: rows * tile, : cols * tile]
    if rows and cols:
        regions = trimmed.reshape(rows, tile, cols, tile).mean(axis=(1, 3))
        index = int(np.argmax(regions))
        ry, rx = divmod(index, cols)
        worst = {
            "mae": float(regions[ry, rx]),
            "x": rx * tile,
            "y": ry * tile,
            "w": tile,
            "h": tile,
        }
        over = int((regions > region_limit).sum())
    else:
        worst = {"mae": 0.0, "x": 0, "y": 0, "w": 0, "h": 0}
        over = 0

    # Straight 1px defects: a run of strongly differing pixels along one row or column.
    strong = per_pixel > line_diff
    lines = []
    if line_run > 0:
        for y in range(height):
            xs = np.flatnonzero(strong[y])
            if xs.size >= line_run:
                gaps = np.where(np.diff(xs) > 1)[0]
                for run in np.split(xs, gaps + 1):
                    if run.size >= line_run:
                        lines.append({"axis": "row", "at": y, "start": int(run[0]), "length": int(run.size)})
                        break
        for x in range(width):
            ys = np.flatnonzero(strong[:, x])
            if ys.size >= line_run:
                gaps = np.where(np.diff(ys) > 1)[0]
                for run in np.split(ys, gaps + 1):
                    if run.size >= line_run:
                        lines.append({"axis": "col", "at": x, "start": int(run[0]), "length": int(run.size)})
                        break
    failed = whole > whole_limit or over > 0 or bool(lines)
    return {
        "failed": failed,
        "whole_mae": whole,
        "region_limit": region_limit,
        "regions_over": over,
        "worst_region": worst,
        "line_defects": lines[:8],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows", required=True, help="Windows snapshot directory")
    parser.add_argument("--macos", required=True, help="macOS snapshot directory")
    parser.add_argument("--json", default=None, help="write the full report JSON here")
    parser.add_argument("--tile", type=int, default=DEFAULT_TILE)
    parser.add_argument("--region-limit", type=float, default=DEFAULT_REGION_LIMIT)
    parser.add_argument("--whole-limit", type=float, default=DEFAULT_WHOLE_LIMIT)
    parser.add_argument("--line-run", type=int, default=DEFAULT_LINE_RUN)
    parser.add_argument("--line-diff", type=float, default=DEFAULT_LINE_DIFF)
    args = parser.parse_args(argv)
    try:
        from PIL import Image  # noqa: F401
    except Exception:
        print("panel_parity: Pillow is required (pip install pillow)", file=sys.stderr)
        return 1

    entries = manifest()
    report = {"entries": {}, "failed": []}
    missing = []
    for name, scene, theme in entries:
        win_path = os.path.join(args.windows, name + ".png")
        mac_path = os.path.join(args.macos, name + ".png")
        if not os.path.isfile(win_path) or not os.path.isfile(mac_path):
            missing.append(name)
            report["entries"][name] = {"failed": True, "error": "missing snapshot"}
            report["failed"].append(name)
            continue
        result = compare_pair(
            win_path, mac_path, args.tile, args.region_limit, args.whole_limit,
            args.line_run, args.line_diff,
        )
        report["entries"][name] = result
        if result.get("failed"):
            report["failed"].append(name)
        print(
            "%-34s whole %.3f  worst-region %.2f at (%d,%d)  over %d  lines %d%s"
            % (
                name,
                result.get("whole_mae", 0.0),
                result.get("worst_region", {}).get("mae", 0.0),
                result.get("worst_region", {}).get("x", 0),
                result.get("worst_region", {}).get("y", 0),
                result.get("regions_over", 0),
                len(result.get("line_defects", [])),
                "  FAIL" if result.get("failed") else "",
            ),
            flush=True,
        )
    if missing:
        print("missing snapshots: %s" % ", ".join(missing), file=sys.stderr)
    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2)
    failed = report["failed"]
    if failed:
        print("panel_parity: FAIL (%d of %d pairs): %s" % (len(failed), len(entries), ", ".join(failed)))
        return 1
    print("panel_parity: PASS (%d pairs, tile %d px, region limit %.1f, whole limit %.1f)"
          % (len(entries), args.tile, args.region_limit, args.whole_limit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
