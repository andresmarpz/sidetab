import Foundation

/// Per-block classification state for the lossless region path
/// (`docs/specs/01-lossless-regions.md` §4.4). Pure: no Metal, no Dispatch.
struct RegionPlannerConfig {
    var hotMin = 5
    var settleUs: Int64 = 100_000
    var budgetBytes = 262_144
    /// nil means classification never sends a block to video (stage 1A); Int.max for a port
    /// that prefers a plain number.
    var videoBytesPerBlock: Int? = nil
    /// A hot set larger than this goes video however well it compresses: a full-canvas
    /// animation packs to ~30 B/block but costs the tablet a full decode and texture upload
    /// per frame. nil means no cap.
    var hotBlocksMax: Int? = nil
    /// One capture, one path: when any block of a capture goes video, all of its changed blocks
    /// do. The tablet applies a REGION at its next draw but shows video only after decode, so a
    /// split capture shows blocks of capture N beside video of capture N-2 (a checkerboard).
    var exclusive = false
    /// A capture whose video-owned changed blocks are fewer than this releases them to the hot/cold
    /// classification. Without it, exclusive plus sticky latches: one block that never goes
    /// `settleUs` without changing (a spinner, a caret, a clock) stays video, and exclusive takes
    /// every other change of every capture to video with it. nil keeps every sticky block video.
    var stickyMin: Int? = nil
}

final class RegionPlanner {
    let blocksX: Int
    let blocksY: Int
    let config: RegionPlannerConfig

    private var history: [UInt8]
    private var videoOwned: [Bool]
    private var lastChangeUs: [Int64]
    /// The canvas-shaped mask seen most recently, used to build masks between calls.
    private var template: BlockMask?

    private var blockCount: Int { blocksX * blocksY }

    init(blocksX: Int, blocksY: Int, config: RegionPlannerConfig) {
        self.blocksX = max(1, blocksX)
        self.blocksY = max(1, blocksY)
        self.config = config
        let count = self.blocksX * self.blocksY
        history = [UInt8](repeating: 0, count: count)
        videoOwned = [Bool](repeating: false, count: count)
        lastChangeUs = [Int64](repeating: 0, count: count)
    }

    func reset() {
        for index in 0..<blockCount {
            history[index] = 0
            videoOwned[index] = false
            lastChangeUs[index] = 0
        }
    }

    func observe(_ changed: BlockMask, nowUs: Int64) -> (sticky: BlockMask, hotNew: BlockMask, cold: BlockMask) {
        template = changed
        var changedIndices: [Int] = []
        changed.forEachSetIndex { changedIndices.append($0) }
        var isChanged = [Bool](repeating: false, count: blockCount)
        for index in changedIndices where index < blockCount { isChanged[index] = true }
        for index in 0..<blockCount {
            history[index] = (history[index] << 1) | (isChanged[index] ? 1 : 0)
        }
        for index in changedIndices where index < blockCount {
            lastChangeUs[index] = nowUs
        }

        var sticky: [Int] = []
        var hot: [Int] = []
        var cold: [Int] = []
        var stickyCount = 0
        for index in changedIndices where index < blockCount && videoOwned[index] { stickyCount += 1 }
        let keepSticky = config.stickyMin.map { stickyCount >= $0 } ?? true
        for index in changedIndices where index < blockCount {
            if videoOwned[index], keepSticky {
                sticky.append(index)
            } else if history[index].nonzeroBitCount >= config.hotMin {
                hot.append(index)
            } else {
                cold.append(index)
            }
        }
        return (
            mask(indices: sticky, like: changed),
            mask(indices: hot, like: changed),
            mask(indices: cold, like: changed)
        )
    }

    func decide(
        sticky: BlockMask,
        hotNew: BlockMask,
        hotNewBytes: Int,
        cold: BlockMask,
        coldBytes: Int
    ) -> (lossless: BlockMask, video: BlockMask) {
        if template == nil { template = !hotNew.isEmpty ? hotNew : (!cold.isEmpty ? cold : sticky) }
        let hotCount = count(hotNew)
        var hotIsVideo = false
        if hotCount > 0, let perBlock = config.videoBytesPerBlock,
           hotNewBytes > perBlock * hotCount {
            hotIsVideo = true
        }
        if hotCount > 0, let cap = config.hotBlocksMax, hotCount > cap {
            hotIsVideo = true
        }
        var video = sticky
        if hotIsVideo { video = union(video, hotNew) }
        var lossless = cold
        if !hotIsVideo { lossless = union(lossless, hotNew) }
        let losslessBytes = coldBytes + (hotIsVideo ? 0 : hotNewBytes)
        if !lossless.isEmpty, losslessBytes > config.budgetBytes {
            video = union(video, lossless)
            lossless = emptyLike(lossless)
        }
        if config.exclusive, !video.isEmpty, !lossless.isEmpty {
            video = union(video, lossless)
            lossless = emptyLike(lossless)
        }
        return (lossless, video)
    }

    func commit(lossless: BlockMask, video: BlockMask) {
        if template == nil { template = !lossless.isEmpty ? lossless : video }
        lossless.forEachSetIndex { index in
            if index < blockCount { videoOwned[index] = false }
        }
        video.forEachSetIndex { index in
            if index < blockCount { videoOwned[index] = true }
        }
    }

    /// Progressive refresh: blocks committed to the reference whose video frame is on its way
    /// still need a settle after `settleUs` (`docs/specs/05-link-budget.md` §5.3).
    func touch(_ blocks: BlockMask, nowUs: Int64) {
        if template == nil { template = blocks }
        blocks.forEachSetIndex { index in
            if index < blockCount { lastChangeUs[index] = nowUs }
        }
    }

    func settleDue(nowUs: Int64) -> BlockMask {
        var due: [Int] = []
        for index in 0..<blockCount where videoOwned[index] {
            if nowUs - lastChangeUs[index] >= config.settleUs { due.append(index) }
        }
        return mask(indices: due, like: template)
    }

    /// Whether the tablet sees this block through video, so its still is not exact.
    func isVideoOwned(block: Int) -> Bool {
        guard block >= 0, block < blockCount else { return false }
        return videoOwned[block]
    }

    // MARK: - Mask helpers

    func emptyLike(_ mask: BlockMask?) -> BlockMask {
        if let mask {
            return BlockMask(cols: mask.cols, rows: mask.rows, widthPx: mask.widthPx, heightPx: mask.heightPx)
        }
        if let template {
            return BlockMask(cols: template.cols, rows: template.rows, widthPx: template.widthPx, heightPx: template.heightPx)
        }
        return BlockMask(cols: blocksX, rows: blocksY, widthPx: blocksX * RegionWire.blockSize, heightPx: blocksY * RegionWire.blockSize)
    }

    private func mask(indices: [Int], like reference: BlockMask?) -> BlockMask {
        var result = emptyLike(reference)
        for index in indices { result.set(index: index) }
        return result
    }

    private func count(_ mask: BlockMask) -> Int {
        var n = 0
        mask.forEachSetIndex { _ in n += 1 }
        return n
    }

    private func union(_ lhs: BlockMask, _ rhs: BlockMask) -> BlockMask {
        var result = lhs
        result.formUnion(rhs)
        return result
    }
}
