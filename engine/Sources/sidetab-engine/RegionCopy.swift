import Foundation

/// A pixel rectangle in canvas coordinates. Region rects keep spec 01's x rules but their y and
/// height are free once copy is negotiated (`docs/specs/04-region-copy.md` §4.3).
struct PixelRect: Equatable {
    let x: Int
    let y: Int
    let width: Int
    let height: Int

    init(_ x: Int, _ y: Int, _ width: Int, _ height: Int) {
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    init<Rect: PixelGeometry>(_ rect: Rect) {
        self.init(rect.x, rect.y, rect.width, rect.height)
    }

    var pixelBytes: Int { width * height * 3 }
}

/// Anything the region path can pack as RGB24 and blit into the reference.
protocol PixelGeometry {
    var x: Int { get }
    var y: Int { get }
    var width: Int { get }
    var height: Int { get }
}

extension BlockRect: PixelGeometry {}
extension PixelRect: PixelGeometry {}
extension RegionRect: PixelGeometry {}

/// One tablet copy: source and destination are the same size, `(dx, dy)` is the destination's
/// top-left (`docs/specs/04-region-copy.md` §4.2).
struct RegionCopy: Equatable {
    let sx: Int
    let sy: Int
    let dx: Int
    let dy: Int
    let w: Int
    let h: Int

    init(sx: Int, sy: Int, dx: Int, dy: Int, w: Int, h: Int) {
        self.sx = sx
        self.sy = sy
        self.dx = dx
        self.dy = dy
        self.w = w
        self.h = h
    }

    var pixelCount: Int { w * h }
}

/// A shift `d`: content at reference pixel `s` is now at current pixel `s + d`.
struct RegionShift: Hashable {
    let dx: Int
    let dy: Int
}

/// Changed pixel rows per 64 px block column: one bit per (row, block column), index
/// `y * blocksX + c` (`docs/specs/04-region-copy.md` §2).
struct SegmentMask: Equatable {
    let blocksX: Int
    let height: Int
    /// The canvas width, so `blocks(blocksY:)` can clamp a short last column like `BlockMask`.
    let widthPx: Int
    private var words: [UInt64]

    init(blocksX: Int, height: Int, widthPx: Int? = nil) {
        self.blocksX = max(1, blocksX)
        self.height = max(0, height)
        self.widthPx = widthPx ?? max(1, blocksX) * RegionWire.blockSize
        words = [UInt64](repeating: 0, count: (self.blocksX * self.height + 63) / 64)
    }

    private var bitCount: Int { blocksX * height }

    var count: Int {
        words.reduce(0) { $0 + $1.nonzeroBitCount }
    }

    var isEmpty: Bool {
        words.allSatisfy { $0 == 0 }
    }

    func contains(index: Int) -> Bool {
        guard index >= 0, index < bitCount else { return false }
        return words[index >> 6] & (1 << UInt64(index & 63)) != 0
    }

    mutating func set(index: Int) {
        guard index >= 0, index < bitCount else { return }
        words[index >> 6] |= 1 << UInt64(index & 63)
    }

    mutating func setAll() {
        guard bitCount > 0 else { return }
        for index in 0..<words.count {
            words[index] = ~UInt64(0)
        }
        let remainder = bitCount & 63
        if remainder != 0 {
            words[words.count - 1] = (UInt64(1) << UInt64(remainder)) - 1
        }
    }

    /// Every row of one 64 px block: what `invalidate(blocks:)` and a whole-block rect cover.
    mutating func setBlock(_ block: Int) {
        let column = block % blocksX
        let firstRow = (block / blocksX) * RegionWire.blockSize
        let lastRow = min(firstRow + RegionWire.blockSize, height)
        guard firstRow < lastRow else { return }
        for y in firstRow..<lastRow {
            set(index: y * blocksX + column)
        }
    }

    mutating func formSubtract(_ other: SegmentMask) {
        guard other.bitCount == bitCount else { return }
        for index in 0..<words.count {
            words[index] &= ~other.words[index]
        }
    }

    func subtracting(_ other: SegmentMask) -> SegmentMask {
        var result = self
        result.formSubtract(other)
        return result
    }

    func forEachSetIndex(_ body: (Int) -> Void) {
        for wordIndex in 0..<words.count {
            var word = words[wordIndex]
            let base = wordIndex << 6
            while word != 0 {
                let index = base + word.trailingZeroBitCount
                if index < bitCount {
                    body(index)
                }
                word &= word - 1
            }
        }
    }

    /// Block `(c, y / 64)` is set iff any of its segments is set.
    func blocks(blocksY: Int) -> BlockMask {
        var result = BlockMask(cols: blocksX, rows: blocksY, widthPx: widthPx, heightPx: height)
        forEachSetIndex { segment in
            let row = segment / blocksX
            let column = segment % blocksX
            result.set(index: (row / RegionWire.blockSize) * blocksX + column)
        }
        return result
    }
}

/// A run of consecutive pixel rows inside one block column.
private struct RowRun: Equatable {
    var y0: Int
    var y1: Int
}

/// Row-precise rects covering the segments of `segs` that lie in `blocks` (§5.3). Same steps and
/// output order as `fine_rects` in `tools/region_copy.py`, the reference implementation.
func fineRects(
    _ segs: SegmentMask,
    within blocks: BlockMask,
    canvasW: Int,
    canvasH: Int,
    gapRows: Int = 3,
    maxRects: Int = RegionWire.maxRects
) -> [PixelRect] {
    let blocksX = segs.blocksX
    func blockIndex(_ y: Int, _ c: Int) -> Int {
        (y / RegionWire.blockSize) * blocksX + c
    }
    func eligible(_ y: Int, _ c: Int) -> Bool {
        blocks.contains(index: blockIndex(y, c))
    }
    let runs = columnRuns(
        segs: segs, canvasH: canvasH, gapRows: gapRows, include: eligible, eligible: eligible
    )
    let rects = mergeColumns(runs, blocksX: blocksX, canvasW: canvasW)
    if rects.count > maxRects {
        return blocks.mergedRects().map { PixelRect($0) }
    }
    return rects
}

/// Copy destinations for `matched` segments under `shift` (§5.3). No gap bridging; nil when the
/// result needs more than 64 copies.
func copyRects(_ matched: SegmentMask, shift: (dx: Int, dy: Int), canvasW: Int) -> [RegionCopy]? {
    let runs = columnRuns(
        segs: matched, canvasH: matched.height, gapRows: 0, include: { _, _ in true },
        eligible: { _, _ in false }
    )
    let rects = mergeColumns(runs, blocksX: matched.blocksX, canvasW: canvasW)
    if rects.count > RegionWire.maxCopies {
        return nil
    }
    return rects.map { rect in
        RegionCopy(
            sx: rect.x - shift.dx,
            sy: rect.y - shift.dy,
            dx: rect.x,
            dy: rect.y,
            w: rect.width,
            h: rect.height
        )
    }
}

/// Probe positions for shift voting: two rows inside each changed block, row-major, subsampled to
/// `limit` (§5.3).
func probePositions(
    _ changed: BlockMask,
    canvasW: Int,
    canvasH: Int,
    limit: Int = 512
) -> [(x: Int, y: Int)] {
    var positions: [(x: Int, y: Int)] = []
    changed.forEachSetIndex { block in
        let row = block / changed.cols
        let column = block % changed.cols
        let x = column * RegionWire.blockSize
        guard x + RegionWire.blockSize <= canvasW else { return }
        for offset in [16, 48] {
            let y = row * RegionWire.blockSize + offset
            if y < canvasH {
                positions.append((x, y))
            }
        }
    }
    let total = positions.count
    if total > limit {
        positions = (0..<limit).map { positions[($0 * total) / limit] }
    }
    return positions
}

/// The shifts the probe hashes vote for (§5.3). Correctness never depends on this: every
/// candidate is verified per pixel afterwards.
func voteShifts(
    probes: [(x: Int, y: Int, hash: UInt64, uniform: Bool)],
    matches: [(x: Int32, y: Int32, probe: Int32)]
) -> [(dx: Int, dy: Int)] {
    var hashCounts: [UInt64: Int] = [:]
    for probe in probes {
        hashCounts[probe.hash, default: 0] += 1
    }
    let valid = (0..<probes.count).filter { !probes[$0].uniform && hashCounts[probes[$0].hash] == 1 }
    var byProbe: [Int: [(x: Int, y: Int)]] = [:]
    for match in matches {
        byProbe[Int(match.probe), default: []].append((Int(match.x), Int(match.y)))
    }
    var votes: [RegionShift: Int] = [:]
    for probeIndex in valid {
        let matched = byProbe[probeIndex] ?? []
        // A probe with many matches sits in a uniform or repeated area; it votes for nothing.
        guard (1...4).contains(matched.count) else { continue }
        let probe = probes[probeIndex]
        for match in matched {
            let shift = RegionShift(dx: probe.x - match.x, dy: probe.y - match.y)
            if shift.dx == 0 && shift.dy == 0 { continue }
            votes[shift, default: 0] += 1
        }
    }
    let threshold = max(8, valid.count / 10)
    let ranked = votes.keys.filter { votes[$0]! >= threshold }.sorted { lhs, rhs in
        let left = votes[lhs]!
        let right = votes[rhs]!
        if left != right { return left > right }
        if abs(lhs.dy) != abs(rhs.dy) { return abs(lhs.dy) < abs(rhs.dy) }
        if abs(lhs.dx) != abs(rhs.dx) { return abs(lhs.dx) < abs(rhs.dx) }
        if lhs.dy != rhs.dy { return lhs.dy < rhs.dy }
        return lhs.dx < rhs.dx
    }
    return ranked.prefix(2).map { (dx: $0.dx, dy: $0.dy) }
}

// MARK: - Shared run/merge steps

/// Per block column, runs of set rows that `include` accepts. A gap of at most `gapRows` unset
/// rows is bridged only when every gap row is eligible.
private func columnRuns(
    segs: SegmentMask,
    canvasH: Int,
    gapRows: Int,
    include: (Int, Int) -> Bool,
    eligible: (Int, Int) -> Bool
) -> [[RowRun]] {
    let blocksX = segs.blocksX
    var runs = [[RowRun]](repeating: [], count: blocksX)
    for column in 0..<blocksX {
        var columnRuns: [RowRun] = []
        for y in 0..<canvasH where segs.contains(index: y * blocksX + column) {
            guard include(y, column) else { continue }
            if let last = columnRuns.last {
                let gap = y - last.y1
                if gap == 0 || (gap <= gapRows && (last.y1..<y).allSatisfy({ eligible($0, column) })) {
                    columnRuns[columnRuns.count - 1].y1 = y + 1
                    continue
                }
            }
            columnRuns.append(RowRun(y0: y, y1: y + 1))
        }
        runs[column] = columnRuns
    }
    return runs
}

/// Merges horizontally adjacent column runs with identical rows, then sorts by (y, x).
private func mergeColumns(_ runs: [[RowRun]], blocksX: Int, canvasW: Int) -> [PixelRect] {
    var rects: [PixelRect] = []
    var open: [(run: RowRun, x: Int, w: Int)] = []
    for column in 0..<blocksX {
        let x = column * RegionWire.blockSize
        let w = min(RegionWire.blockSize, canvasW - x)
        guard w > 0 else { continue }
        open.removeAll { entry in
            guard !runs[column].contains(entry.run) else { return false }
            rects.append(PixelRect(entry.x, entry.run.y0, entry.w, entry.run.y1 - entry.run.y0))
            return true
        }
        for run in runs[column] {
            if let index = open.firstIndex(where: { $0.run == run }) {
                open[index].w += w
            } else {
                open.append((run, x, w))
            }
        }
    }
    for entry in open {
        rects.append(PixelRect(entry.x, entry.run.y0, entry.w, entry.run.y1 - entry.run.y0))
    }
    rects.sort { lhs, rhs in
        if lhs.y != rhs.y { return lhs.y < rhs.y }
        return lhs.x < rhs.x
    }
    return rects
}

// MARK: - CPU tablet

/// The tablet's copy step (`docs/specs/04-region-copy.md` §4.2) for the vector and self-test
/// checks: every copy reads the canvas as it was before the first one.
enum RegionCopyCPU {
    static func apply(_ copies: [RegionCopy], to canvas: inout [UInt8], width: Int, height: Int) {
        guard !copies.isEmpty else { return }
        let snapshot = canvas
        for copy in copies {
            for row in 0..<copy.h {
                let source = ((copy.sy + row) * width + copy.sx) * 3
                let destination = ((copy.dy + row) * width + copy.dx) * 3
                canvas[destination..<(destination + copy.w * 3)] =
                    snapshot[source..<(source + copy.w * 3)]
            }
        }
    }

    /// Writes one rect's RGB24 pixels, row-major, the way the tablet uploads them.
    static func upload(_ rgb: ArraySlice<UInt8>, rect: PixelRect, to canvas: inout [UInt8], width: Int, height: Int) {
        var source = rgb.startIndex
        for row in 0..<rect.height {
            let destination = ((rect.y + row) * width + rect.x) * 3
            canvas[destination..<(destination + rect.width * 3)] = rgb[source..<(source + rect.width * 3)]
            source += rect.width * 3
        }
    }
}
