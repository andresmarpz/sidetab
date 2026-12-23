#!/usr/bin/env python3
"""Compare Windows and macOS panel snapshots region by region.

The two platforms use different text rasterizers and font-feature paths (DirectWrite/WARP vs
CoreText/Metal; tnum is applied on macOS only), so glyphs differ in width and subpixel position.
Text placement is checked directly by the element-box centring assertions in the macOS tests and
Windows panel check. This tool compares the rendered surfaces for everything else:

  * whole-image MAE below ``--whole-limit`` over visible (alpha 255) pixels;
  * every ``--tile`` region of the image averaged down by ``--downsample`` pixels below
    ``--region-limit`` (catches missing cards, fills, backdrops and shifted layout);
  * straight one-pixel defects (``--line-run`` contiguous pixels on one row or column with mean
    channel difference above ``--line-diff``) to catch mesh seams/lines that region averaging
    could hide.

Platform-specific content (macOS-only permission card, Windows recovery copy) is explicitly
masked and reported rather than silently skipped.
"""
import argparse
import json
import os
import sys

from panel_snapshots import manifest

DEFAULT_DOWNSAMPLE = 16
DEFAULT_TILE = 16
DEFAULT_REGION_LIMIT = 15.0
DEFAULT_WHOLE_LIMIT = 3.0
DEFAULT_LINE_RUN = 64
DEFAULT_LINE_DIFF = 25.0

# Rectangles (x, y, width, height) in Retina 2x snapshot pixels where platforms intentionally
# differ. Keep each entry tiny and documented; the remaining pixels still have to pass.
PLATFORM_DIFFS = {
    "permissions": {
        "note": "macOS shows the Screen Recording/Accessibility warning card; Windows has no such permissions",
        "ignore": [(0, 520, 1040, 920)],
    },
    "engine-missing": {
        "note": "Windows recovery copy says Reinstall Sidetab.; macOS says run scripts/build-mac.sh",
        "ignore": [(400, 180, 620, 170)],
    },
}


def load_rgba(path):
    from PIL import Image

    with Image.open(path) as image:
        return image.convert("RGBA")


def compare_pair(win_path, mac_path, scene, downsample, tile, region_limit, whole_limit, line_run, line_diff):
    import numpy as np

    a_img = load_rgba(win_path)
    b_img = load_rgba(mac_path)
    a = np.asarray(a_img, dtype=np.float32)
    b = np.asarray(b_img, dtype=np.float32)
    if a.shape != b.shape:
        return {
            "error": "size mismatch windows=%s macos=%s" % (a_img.size, b_img.size),
            "failed": True,
        }
    height, width, _ = a.shape
    valid = (a[:, :, 3] == 255.0) & (b[:, :, 3] == 255.0)
    ignored = []
    platform = PLATFORM_DIFFS.get(scene)
    if platform:
        for x, y, w, h in platform["ignore"]:
            valid[max(0, y):min(height, y + h), max(0, x):min(width, x + w)] = False
            ignored.append([x, y, w, h])
    if not valid.any():
        return {"error": "no visible pixels to compare", "failed": True}

    diff = np.abs(a[:, :, :3] - b[:, :, :3]).mean(axis=2)
    masked_diff = np.where(valid, diff, 0.0)
    whole = float(masked_diff[valid].mean())

    factor = max(1, int(downsample))
    tile = max(1, int(tile))
    block_h = height // factor
    block_w = width // factor
    worst = {"mae": 0.0, "x": 0, "y": 0, "w": block_w * factor, "h": block_h * factor}
    over = 0
    if block_h >= tile and block_w >= tile:
        dh = block_h * factor
        dw = block_w * factor
        sums = masked_diff[:dh, :dw].reshape(block_h, factor, block_w, factor).sum(axis=(1, 3))
        counts = valid[:dh, :dw].reshape(block_h, factor, block_w, factor).sum(axis=(1, 3))
        cells = np.where(counts > 0, sums / np.maximum(counts, 1), 0.0)
        rows = block_h // tile
        cols = block_w // tile
        regions = cells[: rows * tile, : cols * tile].reshape(rows, tile, cols, tile).mean(axis=(1, 3))
        index = int(np.argmax(regions))
        ry, rx = divmod(index, cols)
        worst = {
            "mae": float(regions[ry, rx]),
            "x": rx * tile * factor,
            "y": ry * tile * factor,
            "w": tile * factor,
            "h": tile * factor,
        }
        over = int((regions > region_limit).sum())

    # Straight 1px defects: a run of strongly differing visible pixels along one row or column.
    lines = []
    if line_run > 0:
        strong = (diff > line_diff) & valid
        run_min = int(line_run)
        for y in range(height):
            xs = np.flatnonzero(strong[y])
            if xs.size < run_min:
                continue
            gaps = np.where(np.diff(xs) > 1)[0]
            for run in np.split(xs, gaps + 1):
                if run.size >= run_min:
                    lines.append({"axis": "row", "at": y, "start": int(run[0]), "length": int(run.size)})
                    break
        for x in range(width):
            ys = np.flatnonzero(strong[:, x])
            if ys.size < run_min:
                continue
            gaps = np.where(np.diff(ys) > 1)[0]
            for run in np.split(ys, gaps + 1):
                if run.size >= run_min:
                    lines.append({"axis": "col", "at": x, "start": int(run[0]), "length": int(run.size)})
                    break

    failed = whole > whole_limit or over > 0 or bool(lines)
    result = {
        "failed": failed,
        "whole_mae": whole,
        "region_limit": region_limit,
        "downsample": factor,
        "tile_px": tile * factor,
        "regions_over": over,
        "worst_region": worst,
        "line_defects": lines[:8],
    }
    if platform:
        result["platform_diff"] = platform["note"]
        result["ignored_rects"] = ignored
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--windows", required=True, help="Windows snapshot directory")
    parser.add_argument("--macos", required=True, help="macOS snapshot directory")
    parser.add_argument("--json", default=None, help="write the full report JSON here")
    parser.add_argument("--downsample", type=int, default=DEFAULT_DOWNSAMPLE)
    parser.add_argument("--tile", type=int, default=DEFAULT_TILE)
    parser.add_argument("--region-limit", type=float, default=DEFAULT_REGION_LIMIT)
    parser.add_argument("--whole-limit", type=float, default=DEFAULT_WHOLE_LIMIT)
    parser.add_argument("--line-run", type=int, default=DEFAULT_LINE_RUN)
    parser.add_argument("--line-diff", type=float, default=DEFAULT_LINE_DIFF)
    args = parser.parse_args(argv)
    try:
        from PIL import Image  # noqa: F401
        import numpy  # noqa: F401
    except Exception:
        print("panel_parity: Pillow and numpy are required (pip install pillow numpy)", file=sys.stderr)
        return 1

    entries = manifest()
    report = {
        "parameters": {
            "downsample": args.downsample,
            "tile": args.tile,
            "region_limit": args.region_limit,
            "whole_limit": args.whole_limit,
            "line_run": args.line_run,
            "line_diff": args.line_diff,
        },
        "entries": {},
        "failed": [],
    }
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
            win_path, mac_path, scene, args.downsample, args.tile,
            args.region_limit, args.whole_limit, args.line_run, args.line_diff,
        )
        report["entries"][name] = result
        if result.get("failed"):
            report["failed"].append(name)
        worst = result.get("worst_region", {})
        print(
            "%-34s whole %.3f  worst-region %.2f at (%d,%d)  over %d  lines %d%s"
            % (
                name,
                result.get("whole_mae", 0.0),
                worst.get("mae", 0.0),
                worst.get("x", 0),
                worst.get("y", 0),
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
    print("panel_parity: PASS (%d pairs, downsample %d, region limit %.1f, whole limit %.1f, "
          "line run %d / diff %.1f)"
          % (len(entries), args.downsample, args.region_limit, args.whole_limit,
             args.line_run, args.line_diff))
    return 0


if __name__ == "__main__":
    sys.exit(main())
