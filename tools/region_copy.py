"""Reference implementation of the region COPY helpers (docs/specs/04-region-copy.md §4, §5.3).

The Blood helpers in `core/region_copy.blood` and `core/region_codec.blood` and the tablet
parser must reproduce every result this module produces for the copy sections of
docs/test-vectors/regions-v1.json.

Segments: one pixel row of one 64 px block column. Index = y * blocksX + c. Masks are Python
sets of indices. Rects are (x, y, w, h) tuples. Copies are (sx, sy, dx, dy, w, h) tuples, where
(dx, dy) is the destination's top-left.
"""
import struct

BLOCK = 64
MAX_COPIES = 64
MAX_RECTS = 2048


def block_of(seg, blocks_x):
    y, c = divmod(seg, blocks_x)
    return (y // BLOCK) * blocks_x + c


def segments_to_blocks(segs, blocks_x):
    return {block_of(s, blocks_x) for s in segs}


def merged_rects(blocks, blocks_x, blocks_y, canvas_w, canvas_h):
    """BlockMask.mergedRects() in `core/block_mask.blood`: horizontal block runs per block row,
    extended downwards while the next row has a run with the same column span. Output order is
    the order runs finish: a run finishes when a row does not continue it (finished runs of a
    row are appended in their active order), and runs still active after the last row last."""
    finished = []
    active = []  # [colStart, colEnd, rowStart, rowEnd]
    for row in range(blocks_y):
        next_active = []
        col = 0
        while col < blocks_x:
            while col < blocks_x and (row * blocks_x + col) not in blocks:
                col += 1
            if col >= blocks_x:
                break
            start = col
            while col < blocks_x and (row * blocks_x + col) in blocks:
                col += 1
            end = col
            match = None
            for i, run in enumerate(active):
                if run[0] == start and run[1] == end and run[3] == row:
                    match = i
                    break
            if match is not None:
                run = active.pop(match)
                run[3] = row + 1
                next_active.append(run)
            else:
                next_active.append([start, end, row, row + 1])
        finished.extend(active)
        active = next_active
    finished.extend(active)
    out = []
    for c0, c1, r0, r1 in finished:
        x, y = c0 * BLOCK, r0 * BLOCK
        out.append((x, y, min(c1 * BLOCK, canvas_w) - x, min(r1 * BLOCK, canvas_h) - y))
    return out


def _column_runs(segs, blocks_x, canvas_h, eligible, gap_rows):
    """Per block column, runs of set rows. A gap of <= gap_rows unset rows is bridged only if
    every gap row is eligible. Returns {c: [(y0, y1_exclusive), ...]}."""
    runs = {}
    for c in range(blocks_x):
        rows = [y for y in range(canvas_h) if (y * blocks_x + c) in segs]
        out = []
        for y in rows:
            if out:
                y0, y1 = out[-1]
                gap = y - y1
                if gap == 0 or (0 < gap <= gap_rows
                                and all(eligible(g, c) for g in range(y1, y))):
                    out[-1] = (y0, y + 1)
                    continue
            out.append((y, y + 1))
        if out:
            runs[c] = out
    return runs


def _merge_columns(runs, blocks_x, canvas_w):
    """Merges horizontally adjacent column runs with identical (y0, y1). Output sorted by (y, x)."""
    rects = []
    open_ = {}  # (y0, y1) -> [x, w] whose right edge is the current column's x
    for c in range(blocks_x):
        x = c * BLOCK
        w = min(BLOCK, canvas_w - x)
        col_keys = set(runs.get(c, []))
        # close rects that do not continue into this column
        for key in list(open_):
            if key not in col_keys:
                rx, rw = open_.pop(key)
                rects.append((rx, key[0], rw, key[1] - key[0]))
        for key in runs.get(c, []):
            if key in open_:
                open_[key][1] += w
            else:
                open_[key] = [x, w]
    for key, (rx, rw) in open_.items():
        rects.append((rx, key[0], rw, key[1] - key[0]))
    rects.sort(key=lambda r: (r[1], r[0]))
    return rects


def fine_rects(segs, blocks, blocks_x, blocks_y, canvas_w, canvas_h, gap_rows=3, max_rects=MAX_RECTS):
    """Row-precise rects covering the segments of `segs` that lie in `blocks` (spec 04 §5.3)."""
    segs = {s for s in segs if block_of(s, blocks_x) in blocks}
    eligible = lambda y, c: ((y // BLOCK) * blocks_x + c) in blocks  # noqa: E731
    rects = _merge_columns(_column_runs(segs, blocks_x, canvas_h, eligible, gap_rows),
                           blocks_x, canvas_w)
    if len(rects) > max_rects:
        return merged_rects(blocks, blocks_x, blocks_y, canvas_w, canvas_h)
    return rects


def copy_rects(matched, shift, blocks_x, canvas_w, canvas_h, max_copies=MAX_COPIES):
    """Copies for matched segments under shift d: runs without bridging, merged across columns.
    None if more than max_copies."""
    dx, dy = shift
    rects = _merge_columns(_column_runs(set(matched), blocks_x, canvas_h, lambda y, c: False, 0),
                           blocks_x, canvas_w)
    if len(rects) > max_copies:
        return None
    return [(x - dx, y - dy, x, y, w, h) for (x, y, w, h) in rects]


def probe_positions(changed_blocks, blocks_x, canvas_w, canvas_h, limit=512):
    """For each changed block in row-major order: (bx*64, by*64+16) and (bx*64, by*64+48) when the
    64 px window fits. If more than `limit`, keep positions[floor(j * n / limit)] for j < limit."""
    pos = []
    for b in sorted(changed_blocks):
        by, bx = divmod(b, blocks_x)
        x = bx * BLOCK
        if x + BLOCK > canvas_w:
            continue
        for off in (16, 48):
            y = by * BLOCK + off
            if y < canvas_h:
                pos.append((x, y))
    n = len(pos)
    if n > limit:
        pos = [pos[(j * n) // limit] for j in range(limit)]
    return pos


def vote_shifts(probes, matches, max_matches=4, top=2):
    """probes: [(x, y, hash, uniform)]; matches: [(refX, refY, probeIndex)].
    Valid probes: not uniform and their hash occurs once among all probes. Each valid probe with
    1..max_matches matches votes once per match for d = probe - match, except d == (0, 0).
    Returns up to `top` shifts with votes >= max(8, valid // 10), most votes first; ties: smaller
    |dy|, smaller |dx|, smaller dy, smaller dx."""
    counts = {}
    for p in probes:
        counts[p[2]] = counts.get(p[2], 0) + 1
    valid = [i for i, p in enumerate(probes) if not p[3] and counts[p[2]] == 1]
    valid_set = set(valid)
    by_probe = {}
    for mx, my, pi in matches:
        by_probe.setdefault(pi, []).append((mx, my))
    votes = {}
    for pi in valid:
        ms = by_probe.get(pi, [])
        if not 1 <= len(ms) <= max_matches:
            continue
        px, py = probes[pi][0], probes[pi][1]
        for mx, my in ms:
            d = (px - mx, py - my)
            if d == (0, 0):
                continue
            votes[d] = votes.get(d, 0) + 1
    threshold = max(8, len(valid_set) // 10)
    ranked = sorted((d for d, v in votes.items() if v >= threshold),
                    key=lambda d: (-votes[d], abs(d[1]), abs(d[0]), d[1], d[0]))
    return [list(d) for d in ranked[:top]]


def build_copy_message(pts, flags, codec, copies, rects, chunks):
    """REGION payload with the copy layout (spec 04 §4.1). chunks: [(rawLen, compressed)]."""
    out = bytearray(struct.pack(">QBB", pts, flags, codec))
    if flags & 2:
        out += struct.pack(">H", len(copies))
        for c in copies:
            out += struct.pack(">HHHHHH", *c)
    out += struct.pack(">H", len(rects))
    for r in rects:
        out += struct.pack(">HHHH", *r)
    out += struct.pack(">H", len(chunks))
    for raw_len, comp in chunks:
        out += struct.pack(">II", raw_len, len(comp))
    for _, comp in chunks:
        out += comp
    return bytes(out)


def apply_region(canvas, canvas_w, copies, rects, rgb):
    """CPU tablet: copies with snapshot semantics, then rect pixels. canvas: bytearray RGB."""
    snap = bytes(canvas)
    for sx, sy, dx, dy, w, h in copies:
        for row in range(h):
            s = ((sy + row) * canvas_w + sx) * 3
            d = ((dy + row) * canvas_w + dx) * 3
            canvas[d:d + w * 3] = snap[s:s + w * 3]
    off = 0
    for x, y, w, h in rects:
        for row in range(h):
            d = ((y + row) * canvas_w + x) * 3
            canvas[d:d + w * 3] = rgb[off:off + w * 3]
            off += w * 3
    return canvas
