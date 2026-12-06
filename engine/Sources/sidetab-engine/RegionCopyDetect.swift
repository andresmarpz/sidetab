import Foundation
import IOSurface

/// Copy detection and residual rects for one REGION (`docs/specs/04-region-copy.md` §5.4). It
/// drives the real `RegionGPU` and `RegionPlanner` but needs no session or client, so
/// `--check-region-copy` runs it end to end.
enum RegionCopyDetect {
    static let minBlocks = 16
    private static let maxVerifies = 3
    private static let probeMatchLimit = 65_536
    private static let referenceMatchAccept = 1024
    private static let trustedRatio = 0.8

    struct Result {
        /// Segments still to send as pixels, with the accepted copy's segments removed.
        var segments: SegmentMask
        var changed: BlockMask
        var copies: [RegionCopy]
        var shift: (dx: Int, dy: Int)?
        var verifies: Int
        var detectUs: UInt64
        var applyUs: UInt64
        /// The GPU could not move the reference for an accepted shift: the frame needs a refresh.
        var applyFailed: Bool
        /// Share of the frame's changed segments the accepted shift explained.
        var ratio: Double
    }

    /// The previous frame's accepted shift, and how much of that frame's change it explained.
    struct Previous {
        let shift: (dx: Int, dy: Int)
        let ratio: Double
    }

    /// Steps 1-3 of §5.4: find the shift that explains `segments`, verify it per pixel, keep only
    /// region-owned blocks, apply it to the reference and return what is left to send.
    static func detect(
        surface: IOSurface,
        segments input: SegmentMask,
        gpu: RegionGPU,
        planner: RegionPlanner,
        canvasW: Int,
        canvasH: Int,
        previous: Previous?
    ) -> Result {
        let started = hostUptimeMicros()
        var segments = input
        var changed = segments.blocks(blocksY: planner.blocksY)
        var copies: [RegionCopy] = []
        var shift: (dx: Int, dy: Int)?
        var ratio = 0.0
        var applyUs: UInt64 = 0
        var applyFailed = false
        var verifies = 0
        let totalSegments = segments.count
        let area = changedArea(changed, canvasW: canvasW, canvasH: canvasH)
        var tried: [RegionShift] = []

        func verify(_ candidate: (dx: Int, dy: Int)) -> Bool {
            verifies += 1
            let mismatched = gpu.shiftMismatch(surface, shift: candidate, area: area)
            var matched = segments.subtracting(mismatched)
            matched = regionOwned(
                matched, shift: candidate, planner: planner, canvasW: canvasW, canvasH: canvasH
            )
            let needed = max(referenceMatchAccept, totalSegments / 2)
            guard matched.count >= needed,
                  let rects = copyRects(matched, shift: candidate, canvasW: canvasW) else { return false }
            let applyStart = hostUptimeMicros()
            let applied = gpu.applyCopies(rects)
            applyUs = hostUptimeMicros() - applyStart
            guard applied else {
                applyFailed = true
                return false
            }
            copies = rects
            segments.formSubtract(matched)
            changed = segments.blocks(blocksY: planner.blocksY)
            shift = candidate
            ratio = Double(matched.count) / Double(max(1, totalSegments))
            return true
        }

        if let previous {
            if verify(previous.shift) {
                return Result(
                    segments: segments, changed: changed, copies: copies, shift: shift,
                    verifies: verifies, detectUs: hostUptimeMicros() - started, applyUs: applyUs,
                    applyFailed: applyFailed, ratio: ratio
                )
            }
            tried.append(RegionShift(dx: previous.shift.dx, dy: previous.shift.dy))
        }

        // A shift that explained almost everything last frame is worth one verification only.
        let lastWasStrong = previous.map { $0.ratio >= trustedRatio } ?? false
        if !lastWasStrong {
            let probes = probePositions(changed, canvasW: canvasW, canvasH: canvasH)
            if !probes.isEmpty,
               let voted = voteProbes(surface: surface, gpu: gpu, probes: probes, area: area) {
                for candidate in voted {
                    guard verifies < maxVerifies else { break }
                    let key = RegionShift(dx: candidate.dx, dy: candidate.dy)
                    guard !tried.contains(key) else { continue }
                    tried.append(key)
                    if verify(candidate) { break }
                }
            }
        }

        return Result(
            segments: segments, changed: changed, copies: copies, shift: shift,
            verifies: verifies, detectUs: hostUptimeMicros() - started, applyUs: applyUs,
            applyFailed: applyFailed, ratio: ratio
        )
    }

    /// Row-precise rects for the hot and cold groups, whole blocks for sticky ones. `segments`
    /// nil is the path without copy negotiation and keeps the block rects of spec 01.
    static func rects(
        segments: SegmentMask?,
        split: (sticky: BlockMask, hotNew: BlockMask, cold: BlockMask),
        canvasW: Int,
        canvasH: Int
    ) -> (hot: [PixelRect], cold: [PixelRect], sticky: [PixelRect]) {
        guard let segments else {
            return (
                hot: split.hotNew.mergedRects().map { PixelRect($0) },
                cold: split.cold.mergedRects().map { PixelRect($0) },
                sticky: split.sticky.mergedRects().map { PixelRect($0) }
            )
        }
        let hot = split.hotNew.isEmpty ? [] : fineRects(
            segments, within: split.hotNew, canvasW: canvasW, canvasH: canvasH
        )
        let cold = split.cold.isEmpty ? [] : fineRects(
            segments, within: split.cold, canvasW: canvasW, canvasH: canvasH
        )
        // One REGION carries both groups, and a fine-rect fallback is per group: 2,048 is a
        // message limit, so both groups fall back together when their total would exceed it.
        if hot.count + cold.count > RegionWire.maxRects {
            return (
                hot: split.hotNew.mergedRects().map { PixelRect($0) },
                cold: split.cold.mergedRects().map { PixelRect($0) },
                sticky: split.sticky.mergedRects().map { PixelRect($0) }
            )
        }
        return (hot: hot, cold: cold, sticky: split.sticky.mergedRects().map { PixelRect($0) })
    }

    // MARK: - Probes

    /// The shifts the probe hashes vote for. The GPU searches sorted hashes, so the sorted index
    /// is mapped back to the probe it came from.
    private static func voteProbes(
        surface: IOSurface,
        gpu: RegionGPU,
        probes: [(x: Int, y: Int)],
        area: PixelRect
    ) -> [(dx: Int, dy: Int)]? {
        let hashed = gpu.probeHashes(surface, positions: probes)
        guard hashed.count == probes.count else { return nil }
        let probeHashes = probes.enumerated().map { index, position in
            (x: position.x, y: position.y, hash: hashed[index].hash, uniform: hashed[index].uniform)
        }
        // Only probes that can vote are searched. A uniform window hashes the same as every
        // uniform row of the reference and would flood the match buffer with matches that
        // `voteShifts` throws away, possibly burying the ones that matter.
        var seen: [UInt64: Int] = [:]
        for probe in probeHashes {
            seen[probe.hash, default: 0] += 1
        }
        let order = (0..<probes.count)
            .filter { !probeHashes[$0].uniform && seen[probeHashes[$0].hash] == 1 }
            .sorted { probeHashes[$0].hash < probeHashes[$1].hash }
        guard !order.isEmpty else { return [] }
        let found = gpu.referenceMatches(
            sortedHashes: order.map { probeHashes[$0].hash },
            area: area,
            limit: probeMatchLimit
        )
        // `truncated` only makes the vote sample partial. A vote is a candidate, and every
        // candidate is verified per pixel, so a partial sample can cost a detection, never
        // correctness.
        let matches = found.matches.map { match -> (x: Int32, y: Int32, probe: Int32) in
            let sorted = Int(match.probe)
            let probe = sorted < order.count ? Int32(order[sorted]) : -1
            return (match.x, match.y, probe)
        }
        return voteShifts(probes: probeHashes, matches: matches)
    }

    // MARK: - Helpers

    /// The bounding box of the changed blocks in pixels: block columns stay whole, rows follow the
    /// changed block rows.
    static func changedArea(_ changed: BlockMask, canvasW: Int, canvasH: Int) -> PixelRect {
        guard !changed.isEmpty else { return PixelRect(0, 0, 0, 0) }
        var minCol = Int.max
        var maxCol = -1
        var minRow = Int.max
        var maxRow = -1
        changed.forEachSetIndex { block in
            let row = block / changed.cols
            let column = block % changed.cols
            minCol = min(minCol, column)
            maxCol = max(maxCol, column)
            minRow = min(minRow, row)
            maxRow = max(maxRow, row)
        }
        let x = minCol * RegionWire.blockSize
        let y = minRow * RegionWire.blockSize
        return PixelRect(
            x,
            y,
            min(canvasW, (maxCol + 1) * RegionWire.blockSize) - x,
            min(canvasH, (maxRow + 1) * RegionWire.blockSize) - y
        )
    }

    /// Drops matched segments the tablet does not hold exactly: video-owned destinations, and
    /// sources that touch a video-owned block (§5.4 step 3, §4.5).
    private static func regionOwned(
        _ matched: SegmentMask,
        shift: (dx: Int, dy: Int),
        planner: RegionPlanner,
        canvasW: Int,
        canvasH: Int
    ) -> SegmentMask {
        let blocksX = matched.blocksX
        let blockCount = planner.blocksX * planner.blocksY
        var video = [Bool](repeating: false, count: blockCount)
        for index in 0..<blockCount {
            video[index] = planner.isVideoOwned(block: index)
        }
        var result = SegmentMask(blocksX: blocksX, height: matched.height, widthPx: matched.widthPx)
        matched.forEachSetIndex { segment in
            let y = segment / blocksX
            let column = segment % blocksX
            if video[(y / RegionWire.blockSize) * blocksX + column] { return }
            let sourceRow = y - shift.dy
            guard sourceRow >= 0, sourceRow < canvasH else { return }
            let firstX = column * RegionWire.blockSize - shift.dx
            let lastX = min((column + 1) * RegionWire.blockSize, canvasW) - 1 - shift.dx
            guard firstX >= 0, lastX < canvasW, firstX <= lastX else { return }
            let sourceRowBlocks = (sourceRow / RegionWire.blockSize) * blocksX
            for sourceColumn in (firstX / RegionWire.blockSize)...(lastX / RegionWire.blockSize) {
                if video[sourceRowBlocks + sourceColumn] { return }
            }
            result.set(index: segment)
        }
        return result
    }
}
