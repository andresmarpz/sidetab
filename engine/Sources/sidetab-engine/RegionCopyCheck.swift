import Foundation
import CoreVideo
import IOSurface

/// End-to-end check of the region COPY path (`docs/specs/04-region-copy.md` §8.2). It drives the
/// real `RegionGPU`, the detection and packing in `RegionCopyDetect` and a CPU model of the tablet's
/// canvas, so every frame must reproduce the screen bit-exactly.
enum RegionCopyCheck {
    private struct Failure: Error {
        let step: String
    }

    static let width = 2400
    static let height = 1600
    private static let textLeft = 213
    private static let textRight = 2201
    private static let scrollStep = 37
    private static let frameTargetBytes = 20 * 1024

    static func run() -> Int32 {
        do {
            try verticalScroll()
            try horizontalScroll()
            try windowMove()
            try repeatedScroll()
            try noShift()
            try videoOwnedSource()
            print("REGION COPY OK")
            return 0
        } catch let failure as Failure {
            print("REGION COPY FAIL: \(failure.step)")
            return 1
        } catch {
            print("REGION COPY FAIL: unexpected (\(error))")
            return 1
        }
    }

    // MARK: - Cases

    /// 1. A text page scrolling up 37 px a frame, a static sidebar and a scrollbar thumb that moves
    /// by its own amount.
    private static func verticalScroll() throws {
        let page = textPageWidths()
        let harness = try Harness()
        harness.start(page: page, offset: 0)
        var frames: [Harness.Stats] = []
        for index in 1...8 {
            let offset = index * scrollStep
            harness.renderPage(page, offset: offset, thumbTop: 120 + index * 23)
            frames.append(try harness.process(nowUs: Int64(index) * 16_667))
        }
        let bytes = frames.map(\.bytes).sorted()
        let median = bytes[bytes.count / 2]
        let copied = frames.filter { $0.copies > 0 }.count
        harness.print(title: "case 1 vertical scroll \(scrollStep) px", frames: frames)
        guard copied == frames.count else {
            throw Failure(step: "case 1: copy detection ran on \(copied) of \(frames.count) frames")
        }
        guard median <= frameTargetBytes else {
            throw Failure(step: "case 1: \(median) bytes per REGION, target \(frameTargetBytes)")
        }
    }

    /// 2. A horizontal scroll by -52 px: the shift is (dx -52, dy 0).
    private static func horizontalScroll() throws {
        let page = horizontalPage()
        let harness = try Harness()
        harness.renderHorizontal(page, offset: 0, thumbTop: 120)
        harness.start(surface: harness.surface)
        var frames: [Harness.Stats] = []
        for index in 1...6 {
            harness.renderHorizontal(page, offset: index * 52, thumbTop: 120 + index * 17)
            frames.append(try harness.process(nowUs: Int64(index) * 16_667))
        }
        harness.print(title: "case 2 horizontal scroll -52 px", frames: frames)
        guard frames.contains(where: { $0.copies > 0 && $0.shift?.dx == -52 && $0.shift?.dy == 0 }) else {
            throw Failure(step: "case 2: no frame carried a (-52, 0) copy")
        }
    }

    /// 3. A 900x600 window moved by (-23, +11) over a textured background.
    private static func windowMove() throws {
        let harness = try Harness()
        harness.renderWindow(x: 600, y: 500)
        harness.start(surface: harness.surface)
        var frames: [Harness.Stats] = []
        for step in 1...4 {
            harness.renderWindow(x: 600 - 23 * step, y: 500 + 11 * step)
            frames.append(try harness.process(nowUs: Int64(step) * 16_667))
        }
        harness.print(title: "case 3 window move (-23, +11)", frames: frames)
        guard frames.contains(where: { $0.copies > 0 && $0.shift?.dx == -23 && $0.shift?.dy == 11 }) else {
            throw Failure(step: "case 3: no frame carried a (-23, 11) copy")
        }
    }

    /// 4. The same scroll for 10 frames: after the first frame every one is verified against the
    /// previous accepted shift.
    private static func repeatedScroll() throws {
        let page = textPageWidths()
        let harness = try Harness()
        harness.start(page: page, offset: 0)
        var frames: [Harness.Stats] = []
        for index in 1...10 {
            harness.renderPage(page, offset: index * scrollStep, thumbTop: 120 + index * 23)
            frames.append(try harness.process(nowUs: Int64(index) * 16_667))
        }
        harness.print(title: "case 4 repeated scroll, 10 frames", frames: frames)
        let copied = frames.filter { $0.copies > 0 }.count
        guard copied >= 8 else {
            throw Failure(step: "case 4: only \(copied) of 10 frames carried a copy")
        }
        let probes = frames.dropFirst().filter { $0.verifies == 1 }.count
        guard probes >= 8 else {
            throw Failure(step: "case 4: only \(probes) frames reused the previous shift")
        }
    }

    /// 5. New content that is not a shift of the old: no copy, a plain REGION.
    private static func noShift() throws {
        let page = textPageWidths()
        let harness = try Harness()
        harness.start(page: page, offset: 0)
        let fresh = textPage(seed: 0x5DEECE66D, lines: 40)
        harness.renderRegion(fresh, x: 700, y: 400)
        let stats = try harness.process(nowUs: 16_667)
        harness.print(title: "case 5 new content, no shift", frames: [stats])
        guard stats.copies == 0 else {
            throw Failure(step: "case 5: sent \(stats.copies) copies for content that is not a shift")
        }
        guard stats.bytes > 0 else {
            throw Failure(step: "case 5: no REGION pixels")
        }
    }

    /// 6. A scroll whose source blocks are video-owned: those segments are not copied and the
    /// region-owned part is still exact.
    private static func videoOwnedSource() throws {
        let page = textPageWidths()
        let harness = try Harness()
        harness.start(page: page, offset: 0)
        // Block row 2 of the text area reaches the tablet as video.
        var video = harness.emptyMask()
        for column in 0..<harness.gpu.blocksX {
            video.set(index: 2 * harness.gpu.blocksX + column)
        }
        harness.planner.commit(lossless: harness.emptyMask(), video: video)
        var frames: [Harness.Stats] = []
        for index in 1...5 {
            harness.renderPage(page, offset: index * scrollStep, thumbTop: 120 + index * 23)
            frames.append(try harness.process(nowUs: Int64(index) * 16_667))
        }
        harness.print(title: "case 6 scroll with a video-owned source row", frames: frames)
        let copied = frames.filter { $0.copies > 0 }.count
        guard copied == frames.count else {
            throw Failure(step: "case 6: only \(copied) of \(frames.count) frames carried a copy")
        }
        // The video-owned block row must appear in no copy, as source or destination.
        let videoTop = 2 * RegionWire.blockSize
        let videoBottom = videoTop + RegionWire.blockSize
        for frame in frames {
            for copy in frame.copyRects {
                guard copy.dy + copy.h <= videoTop || copy.dy >= videoBottom,
                      copy.sy + copy.h <= videoTop || copy.sy >= videoBottom else {
                    throw Failure(step: "case 6: copy \(copy) touches the video-owned block row")
                }
            }
        }
    }

    // MARK: - Content

    /// A text-like page: mostly background with sparse ink, per-pixel from a seeded hash so every
    /// line and every window differs. It compresses like real text and never matches by accident.
    private static func textPage(seed: UInt64, lines: Int) -> [UInt32] {
        let pageWidth = textRight - textLeft
        let pageHeight = lines * 22
        var page = pageBackground(pageWidth, pageHeight, light: false)
        let ink: [UInt32] = [0xFFE8E8E8, 0xFF7AD8FF, 0xFFA6F28C, 0xFFFFC766, 0xFFFF8CA6]
        for line in 0..<lines {
            let y0 = line * 22
            let lineColor = ink[Int(hash(line, 7, seed) % UInt64(ink.count))]
            for dy in 4..<15 {
                let y = y0 + dy
                guard y < pageHeight else { continue }
                for cell in 0..<(pageWidth / 8) {
                    let cellBits = hash(line, cell, seed)
                    if cellBits % 17 < 4 { continue }
                    for dx in 0..<8 {
                        guard hash(line * 64 + dy, cell * 8 + dx, seed) % 100 < 14 else { continue }
                        page[y * pageWidth + cell * 8 + dx] = lineColor
                    }
                }
            }
            // A left gutter with a line number keeps row starts distinguishable.
            for dy in 0..<9 {
                for dx in 0..<3 where hash(line, dy * 8 + dx + 1, seed) % 3 != 0 {
                    page[(y0 + dy) * pageWidth + 2 + dx] = 0xFF3A4654
                }
            }
        }
        return page
    }

    private static func textPageWidths() -> [UInt32] {
        textPage(seed: 0x9E3779B97F4A7C15, lines: 120)
    }

    /// A wide page for the horizontal scroll: width covers every frame's visible slice.
    private static func horizontalPage() -> [UInt32] {
        let pageWidth = (textRight - textLeft) + 52 * 8
        let pageHeight = height
        var page = pageBackground(pageWidth, pageHeight, light: true)
        let ink: [UInt32] = [0xFFE6E6E6, 0xFF9AD8FF, 0xFFB4F09A, 0xFFFFD080]
        for line in 0..<(pageHeight / 22) {
            let y0 = line * 22
            let lineColor = ink[Int(hash(line, 11, 0xC0FFEE) % UInt64(ink.count))]
            for dy in 4..<16 {
                let y = y0 + dy
                guard y < pageHeight else { continue }
                for cell in 0..<(pageWidth / 8) {
                    if hash(line, cell, 0xC0FFEE) % 19 < 4 { continue }
                    for dx in 0..<8 {
                        guard hash(line * 64 + dy, cell * 8 + dx, 0xC0FFEE) % 100 < 14 else { continue }
                        page[y * pageWidth + cell * 8 + dx] = lineColor
                    }
                }
            }
        }
        return page
    }

    /// Background with a faint 8 px tint that varies with x and y: a shift by any amount changes
    /// every row, like the antialiasing and gradients of a real screen, and it still compresses.
    static func pageBackground(_ width: Int, _ height: Int, light: Bool) -> [UInt32] {
        let base: UInt32 = light ? 0xFF0E_1216 : 0xFF0C_0E12
        var page = [UInt32](repeating: 0, count: width * height)
        for y in 0..<height {
            for x in 0..<width {
                page[y * width + x] = base | UInt32((x / 8 + y) % 5)
            }
        }
        return page
    }

    /// A cheap 64-bit mix of two coordinates and a seed.
    private static func hash(_ a: Int, _ b: Int, _ seed: UInt64) -> UInt64 {
        var value = UInt64(truncatingIfNeeded: a) &* 0x9E37_79B9_7F4A_7C15
        value ^= UInt64(truncatingIfNeeded: b) &* 0xC2B2_AE3D_27D4_EB4F
        value ^= seed
        value ^= value >> 33
        value = value &* 0xFF51_AFD7_ED55_8CCD
        value ^= value >> 33
        return value
    }

    // MARK: - Harness

    /// One GPU, one planner and one CPU model of the tablet's still texture.
    private final class Harness {
        struct Stats {
            var copies = 0
            var copyPixels = 0
            var bytes = 0
            var rects = 0
            var diffUs: UInt64 = 0
            var detectUs: UInt64 = 0
            var applyUs: UInt64 = 0
            var packUs: UInt64 = 0
            var compUs: UInt64 = 0
            var verifies = 0
            var shift: (dx: Int, dy: Int)?
            var copyRects: [RegionCopy] = []
        }

        let gpu: RegionGPU
        let planner: RegionPlanner
        let buffer: CVPixelBuffer
        let surface: IOSurface
        private let pixels: UnsafeMutablePointer<UInt32>
        private let bytesPerRow: Int
        private var tablet: [UInt8]
        private var lastShift: RegionCopyDetect.Previous?
        var caseTitle = "region copy"
        private let backdrop: [UInt32]
        private let windowContent: [UInt32]

        init() throws {
            guard let gpu = RegionGPU(width: RegionCopyCheck.width, height: RegionCopyCheck.height) else {
                throw Failure(step: "RegionGPU init")
            }
            self.gpu = gpu
            var config = RegionPlannerConfig()
            config.hotMin = 5
            config.settleUs = 100_000
            config.budgetBytes = 262_144
            planner = RegionPlanner(blocksX: gpu.blocksX, blocksY: gpu.blocksY, config: config)

            var pixelBuffer: CVPixelBuffer?
            let attributes: [CFString: Any] = [
                kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary,
                kCVPixelBufferMetalCompatibilityKey: true,
            ]
            guard CVPixelBufferCreate(
                kCFAllocatorDefault, RegionCopyCheck.width, RegionCopyCheck.height, kCVPixelFormatType_32BGRA,
                attributes as CFDictionary, &pixelBuffer
            ) == kCVReturnSuccess, let pixelBuffer,
                CVPixelBufferLockBaseAddress(pixelBuffer, []) == kCVReturnSuccess,
                let base = CVPixelBufferGetBaseAddress(pixelBuffer),
                let surface = CVPixelBufferGetIOSurface(pixelBuffer)?.takeUnretainedValue() else {
                throw Failure(step: "IOSurface \(RegionCopyCheck.width)x\(RegionCopyCheck.height)")
            }
            self.buffer = pixelBuffer
            self.surface = surface
            self.pixels = base.assumingMemoryBound(to: UInt32.self)
            self.bytesPerRow = CVPixelBufferGetBytesPerRow(pixelBuffer) / 4
            self.tablet = [UInt8](repeating: 0, count: RegionCopyCheck.width * RegionCopyCheck.height * 3)
            self.backdrop = Harness.backdropPixels()
            self.windowContent = Harness.windowPixels()
        }

        func count(_ mask: BlockMask) -> Int {
            var total = 0
            mask.forEachSetIndex { _ in total += 1 }
            return total
        }

        func emptyMask() -> BlockMask {
            BlockMask(cols: gpu.blocksX, rows: gpu.blocksY, widthPx: RegionCopyCheck.width, heightPx: RegionCopyCheck.height)
        }

        // MARK: Rendering

        private func fillBackdrop() {
            for y in 0..<RegionCopyCheck.height {
                let row = y * bytesPerRow
                backdrop.withUnsafeBufferPointer { source in
                    (pixels + row).update(from: source.baseAddress!, count: RegionCopyCheck.width)
                }
            }
        }

        private func drawThumb(_ top: Int) {
            let thumbHeight = 240
            for y in max(0, top)..<min(RegionCopyCheck.height, top + thumbHeight) {
                let row = y * bytesPerRow
                for x in 2220..<2232 {
                    pixels[row + x] = 0xFFC8_C8C8
                }
            }
        }

        func renderPage(_ page: [UInt32], offset: Int, thumbTop: Int) {
            fillBackdrop()
            let pageWidth = textRight - textLeft
            for y in 0..<RegionCopyCheck.height {
                let sourceRow = y + offset
                guard sourceRow + 1 <= page.count / pageWidth else { continue }
                let destination = y * bytesPerRow + textLeft
                page.withUnsafeBufferPointer { source in
                    (pixels + destination).update(from: source.baseAddress! + sourceRow * pageWidth, count: pageWidth)
                }
            }
            drawThumb(thumbTop)
        }

        func renderHorizontal(_ page: [UInt32], offset: Int, thumbTop: Int) {
            fillBackdrop()
            let visible = textRight - textLeft
            for y in 0..<RegionCopyCheck.height {
                let destination = y * bytesPerRow + textLeft
                page.withUnsafeBufferPointer { source in
                    (pixels + destination).update(from: source.baseAddress! + y * (visible + 52 * 8) + offset,
                                                 count: visible)
                }
            }
            drawThumb(thumbTop)
        }

        func renderWindow(x: Int, y: Int) {
            fillBackdrop()
            let windowWidth = 900
            let windowHeight = 600
            for row in 0..<windowHeight {
                let destination = (y + row) * bytesPerRow + x
                windowContent.withUnsafeBufferPointer { source in
                    (pixels + destination).update(from: source.baseAddress! + row * windowWidth, count: windowWidth)
                }
            }
        }

        func renderRegion(_ page: [UInt32], x: Int, y: Int) {
            let pageWidth = textRight - textLeft
            let regionWidth = 900
            let regionHeight = 600
            for row in 0..<regionHeight {
                let destination = (y + row) * bytesPerRow + x
                page.withUnsafeBufferPointer { source in
                    (pixels + destination).update(from: source.baseAddress! + row * pageWidth, count: regionWidth)
                }
            }
        }

        // MARK: Pipeline

        /// The pipeline's first REGION: a whole-canvas refresh.
        func start(page: [UInt32], offset: Int) {
            renderPage(page, offset: offset, thumbTop: 120)
            start(surface: surface)
        }

        func start(surface: IOSurface) {
            gpu.invalidateReference()
            let segments = gpu.changedSegments(surface)
            let all = segments.blocks(blocksY: gpu.blocksY)
            let rects = (0..<gpu.blocksY).map { row in
                let y = row * RegionWire.blockSize
                return PixelRect(0, y, RegionCopyCheck.width, min(RegionWire.blockSize, RegionCopyCheck.height - y))
            }
            let raw = Array(gpu.packAndCommit(surface, rects: rects, alsoCommit: [PixelRect]()))
            var source = 0
            for rect in rects {
                let length = rect.width * rect.height * 3
                RegionCopyCPU.upload(raw[source..<(source + length)], rect: rect, to: &tablet, width: RegionCopyCheck.width, height: RegionCopyCheck.height)
                source += length
            }
            planner.commit(lossless: all, video: emptyMask())
            lastShift = nil
        }

        func process(nowUs: Int64) throws -> Stats {
            var stats = Stats()
            let diffStart = hostUptimeMicros()
            let segments = gpu.changedSegments(surface)
            stats.diffUs = hostUptimeMicros() - diffStart
            var changed = segments.blocks(blocksY: gpu.blocksY)
            var residual: SegmentMask? = segments
            var copies: [RegionCopy] = []
            if count(changed) >= RegionCopyDetect.minBlocks {
                let detectStart = hostUptimeMicros()
                let detected = RegionCopyDetect.detect(
                    surface: surface,
                    segments: segments,
                    gpu: gpu,
                    planner: planner,
                    canvasW: RegionCopyCheck.width,
                    canvasH: RegionCopyCheck.height,
                    previous: lastShift
                )
                guard !detected.applyFailed else {
                    throw Failure(step: "\(caseTitle): the GPU could not apply the copy")
                }
                stats.detectUs = hostUptimeMicros() - detectStart
                stats.applyUs = detected.applyUs
                stats.verifies = detected.verifies
                stats.shift = detected.shift
                residual = detected.segments
                changed = detected.changed
                copies = detected.copies
                lastShift = detected.shift.map { RegionCopyDetect.Previous(shift: $0, ratio: detected.ratio) }
            }

            let split = planner.observe(changed, nowUs: nowUs)
            // The wire order of §4.4: copies first, then the rects' pixels.
            RegionCopyCPU.apply(copies, to: &tablet, width: RegionCopyCheck.width, height: RegionCopyCheck.height)
            var sentRects: [PixelRect] = []
            var chunks: [RegionChunk] = []
            if !changed.isEmpty {
                let rows = RegionCopyDetect.rects(
                    segments: residual, split: split, canvasW: RegionCopyCheck.width, canvasH: RegionCopyCheck.height
                )
                let packed = rows.hot + rows.cold
                let packStart = hostUptimeMicros()
                let raw = Array(gpu.packAndCommit(surface, rects: packed, alsoCommit: rows.sticky))
                stats.packUs = hostUptimeMicros() - packStart

                var rectGroups: [[PixelRect]] = []
                var rawOffsets: [Int] = []
                if !rows.hot.isEmpty { rectGroups.append(rows.hot) }
                if !rows.cold.isEmpty { rectGroups.append(rows.cold) }
                var groups: [(rawBytes: Int, comp: [RegionChunk])] = []
                let compStart = hostUptimeMicros()
                var offset = 0
                for rects in rectGroups {
                    let rawBytes = rects.reduce(0) { $0 + $1.pixelBytes }
                    let view = raw.withUnsafeBufferPointer { buffer in
                        UnsafeRawBufferPointer(rebasing: UnsafeRawBufferPointer(buffer)[offset..<(offset + rawBytes)])
                    }
                    guard let compressed = try? RegionWire.compress(view, codec: .zstd) else {
                        throw Failure(step: "compress")
                    }
                    groups.append((rawBytes, compressed))
                    rawOffsets.append(offset)
                    offset += rawBytes
                }
                stats.compUs = hostUptimeMicros() - compStart

                var groupIndex = 0
                var hotGroup: (rawBytes: Int, comp: [RegionChunk])?
                var coldGroup: (rawBytes: Int, comp: [RegionChunk])?
                var hotRawOffset = 0
                var coldRawOffset = 0
                if !rows.hot.isEmpty {
                    hotGroup = groups[groupIndex]
                    hotRawOffset = rawOffsets[groupIndex]
                    groupIndex += 1
                }
                if !rows.cold.isEmpty {
                    coldGroup = groups[groupIndex]
                    coldRawOffset = rawOffsets[groupIndex]
                }

                let decision = planner.decide(
                    sticky: split.sticky,
                    hotNew: split.hotNew,
                    hotNewBytes: hotGroup.map { compBytes($0.comp) } ?? 0,
                    cold: split.cold,
                    coldBytes: coldGroup.map { compBytes($0.comp) } ?? 0
                )
                // Nothing may go to video here: the CPU model has no video path to fall back on.
                guard count(decision.video) == count(split.sticky) else {
                    throw Failure(
                        step: "\(caseTitle): \(count(decision.video) - count(split.sticky)) blocks went to video"
                    )
                }

                var includeHot = false
                if !rows.hot.isEmpty, !decision.lossless.isEmpty {
                    var firstHot: Int?
                    split.hotNew.forEachSetIndex { if firstHot == nil { firstHot = $0 } }
                    includeHot = firstHot.map { decision.lossless.contains(index: $0) } ?? false
                }
                if !decision.lossless.isEmpty {
                    if includeHot, let hotGroup {
                        sentRects += rows.hot
                        chunks += hotGroup.comp
                        upload(raw, from: hotRawOffset, rects: rows.hot)
                    }
                    if let coldGroup {
                        sentRects += rows.cold
                        chunks += coldGroup.comp
                        upload(raw, from: coldRawOffset, rects: rows.cold)
                    }
                }
                planner.commit(lossless: decision.lossless, video: split.sticky)
                stats.rects = sentRects.count
            } else {
                planner.commit(lossless: emptyMask(), video: emptyMask())
            }

            stats.copies = copies.count
            stats.copyPixels = copies.reduce(0) { $0 + $1.pixelCount }
            stats.copyRects = copies
            let payload = RegionWire.payload(
                ptsMicros: 1,
                flags: copies.isEmpty ? 0 : 0x02,
                codec: .zstd,
                copies: copies,
                rects: sentRects.map(RegionRect.init),
                chunks: chunks
            )
            stats.bytes = payload.count
            // The message this frame would put on the wire must parse back to what it says it is.
            guard let parsed = RegionWire.parse(
                payload: payload,
                canvasW: RegionCopyCheck.width,
                canvasH: RegionCopyCheck.height,
                maxRawBytes: RegionCopyCheck.width * RegionCopyCheck.height * 3,
                copyEnabled: true
            ) else {
                throw Failure(
                    step: "\(caseTitle): the REGION does not parse back (\(sentRects.count) rects, "
                        + "\(chunks.count) chunks, \(copies.count) copies)"
                )
            }
            guard parsed.copies == copies, parsed.rects == sentRects.map(RegionRect.init),
                  parsed.rawBytes == sentRects.reduce(0, { $0 + $1.pixelBytes }),
                  parsed.chunks.map(\.rawLen) == chunks.map(\.rawLen) else {
                throw Failure(
                    step: "\(caseTitle): the parsed REGION differs (\(parsed.rects.count) of "
                        + "\(sentRects.count) rects, \(parsed.copies.count) of \(copies.count) copies)"
                )
            }
            try verify()
            return stats
        }

        private func upload(_ raw: [UInt8], from offset: Int, rects: [PixelRect]) {
            var source = offset
            for rect in rects {
                let length = rect.pixelBytes
                RegionCopyCPU.upload(
                    raw[source..<(source + length)], rect: rect, to: &tablet, width: RegionCopyCheck.width, height: RegionCopyCheck.height
                )
                source += length
            }
        }

        private func compBytes(_ chunks: [RegionChunk]) -> Int {
            chunks.reduce(0) { $0 + $1.comp.count }
        }

        /// The tablet's canvas must equal the screen wherever the still texture is exact.
        private func verify() throws {
            var mismatched = 0
            var first: (x: Int, y: Int)?
            for y in 0..<RegionCopyCheck.height {
                let blockRow = y / RegionWire.blockSize
                let row = y * bytesPerRow
                for column in 0..<gpu.blocksX {
                    if planner.isVideoOwned(block: blockRow * gpu.blocksX + column) { continue }
                    let start = column * RegionWire.blockSize
                    let end = min(RegionCopyCheck.width, start + RegionWire.blockSize)
                    for x in start..<end {
                        let value = pixels[row + x]
                        let index = (y * RegionCopyCheck.width + x) * 3
                        if tablet[index] != UInt8((value >> 16) & 0xff)
                            || tablet[index + 1] != UInt8((value >> 8) & 0xff)
                            || tablet[index + 2] != UInt8(value & 0xff) {
                            mismatched += 1
                            if first == nil { first = (x, y) }
                        }
                    }
                }
            }
            guard mismatched == 0 else {
                let point = first ?? (0, 0)
                throw Failure(step: "tablet canvas differs in \(mismatched) pixels, first \(point.x),\(point.y)")
            }
        }

        // MARK: Reporting

        func print(title: String, frames: [Stats]) {
            guard !frames.isEmpty else { return }
            func p50(_ values: [UInt64]) -> Double {
                Double(values.sorted()[values.count / 2]) / 1000.0
            }
            let bytes = frames.map(\.bytes).sorted()
            let copies = frames.reduce(0) { $0 + $1.copies }
            let lines = String(
                format: "%@: %d frames | diff %.2f ms | detect %.2f ms (applyCopies %.2f) | pack %.2f ms | comp %.2f ms"
                    + " | REGION %d B p50, %d B max | %d copies (%.1f/frame), %d px/frame | verifies %d",
                title,
                frames.count,
                p50(frames.map(\.diffUs)),
                p50(frames.map(\.detectUs)),
                p50(frames.map(\.applyUs)),
                p50(frames.map(\.packUs)),
                p50(frames.map(\.compUs)),
                bytes[bytes.count / 2],
                bytes.last ?? 0,
                copies,
                Double(copies) / Double(frames.count),
                frames.reduce(0) { $0 + $1.copyPixels } / frames.count,
                frames.reduce(0) { $0 + $1.verifies }
            )
            Swift.print(lines)
        }

        // MARK: Static content

        private static func backdropPixels() -> [UInt32] {
            var pixels = [UInt32](repeating: 0xFF14_161A, count: RegionCopyCheck.width * RegionCopyCheck.height)
            for y in 0..<RegionCopyCheck.height {
                for x in 0..<RegionCopyCheck.width {
                    var value: UInt32 = ((x / 40) & 1) == ((y / 40) & 1) ? 0xFF17_1A1F : 0xFF1B1F_25
                    if x % 40 == 0 || y % 40 == 0 { value = 0xFF2C_333D }
                    pixels[y * RegionCopyCheck.width + x] = value
                }
            }
            return pixels
        }

        private static func windowPixels() -> [UInt32] {
            let windowWidth = 900
            let windowHeight = 600
            var pixels = [UInt32](repeating: 0xFF232A_33, count: windowWidth * windowHeight)
            var state: UInt64 = 0xABCD_EF01_2345_6789
            func random() -> UInt64 {
                state ^= state << 13
                state ^= state >> 7
                state ^= state << 17
                return state
            }
            for row in 0..<windowHeight {
                for column in 0..<windowWidth {
                    let bits = random()
                    var value = pixels[row * windowWidth + column]
                    if column % 37 < 2 || row % 29 < 2 { value = 0xFF3A_4654 }
                    if bits % 97 == 0 { value = 0xFF9E_C6FF }
                    pixels[row * windowWidth + column] = value
                }
            }
            return pixels
        }
    }
}
