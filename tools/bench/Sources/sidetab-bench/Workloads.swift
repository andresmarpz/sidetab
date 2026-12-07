import AppKit
import CoreGraphics
import Foundation
import WebKit

struct SidetabDisplay {
    let screen: NSScreen
    let displayID: CGDirectDisplayID
    let captureIndex: Int // 1-based index for `screencapture -D`
    let appKitFrame: NSRect
    let cgBounds: CGRect
    let primaryHeight: CGFloat

    func appKitToCG(_ pt: NSPoint) -> CGPoint {
        CGPoint(x: pt.x, y: primaryHeight - pt.y)
    }
}

func findSidetabDisplay() -> SidetabDisplay? {
    let screens = NSScreen.screens
    guard !screens.isEmpty else { return nil }
    let primaryHeight = CGDisplayBounds(CGMainDisplayID()).height

    var activeCount: UInt32 = 0
    var activeIDs = [CGDirectDisplayID](repeating: 0, count: 16)
    CGGetActiveDisplayList(16, &activeIDs, &activeCount)
    let orderedIDs = Array(activeIDs.prefix(Int(activeCount)))

    for screen in screens {
        if screen.localizedName.localizedCaseInsensitiveContains("sidetab") {
            let id = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value ?? 0
            let idx = (orderedIDs.firstIndex(of: id) ?? 0) + 1
            return SidetabDisplay(
                screen: screen,
                displayID: id,
                captureIndex: idx,
                appKitFrame: screen.frame,
                cgBounds: CGDisplayBounds(id),
                primaryHeight: primaryHeight
            )
        }
    }
    return nil
}

/// Non-activating panel so benchmark windows never steal focus from the user's main displays.
final class BenchPanel: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

/// Rich stationary desktop-like backdrop with crisp colored text, 1px lines, and cards
/// so both lossless-still crispness and real-world still byte sizes are accurately tested.
final class RichBackdropView: NSView {
    override var isOpaque: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        NSColor(calibratedRed: 0.09, green: 0.10, blue: 0.13, alpha: 1.0).setFill()
        bounds.fill()

        // Subtle 1px grid across all 4 tiles
        NSColor(calibratedRed: 0.16, green: 0.18, blue: 0.22, alpha: 1.0).setStroke()
        let grid = NSBezierPath()
        grid.lineWidth = 1.0
        var x: CGFloat = 0
        while x <= bounds.width {
            grid.move(to: NSPoint(x: x + 0.5, y: 0))
            grid.line(to: NSPoint(x: x + 0.5, y: bounds.height))
            x += 40
        }
        var y: CGFloat = 0
        while y <= bounds.height {
            grid.move(to: NSPoint(x: 0, y: y + 0.5))
            grid.line(to: NSPoint(x: bounds.width, y: y + 0.5))
            y += 40
        }
        grid.stroke()

        // Tile boundary crosshairs (visual aid in screencaps)
        NSColor(calibratedRed: 0.28, green: 0.34, blue: 0.45, alpha: 1.0).setStroke()
        let cross = NSBezierPath()
        cross.lineWidth = 1.0
        cross.move(to: NSPoint(x: bounds.midX + 0.5, y: 0))
        cross.line(to: NSPoint(x: bounds.midX + 0.5, y: bounds.height))
        cross.move(to: NSPoint(x: 0, y: bounds.midY + 0.5))
        cross.line(to: NSPoint(x: bounds.width, y: bounds.midY + 0.5))
        cross.stroke()

        // Four rich cards, one in each quadrant (code, terminal, colored badges, fine red/blue text)
        let margin: CGFloat = 28
        let cw = (bounds.width - margin * 3) / 2
        let ch = (bounds.height - margin * 3) / 2
        let cards: [(NSRect, NSColor, String)] = [
            (NSRect(x: margin, y: margin + ch + margin, width: cw, height: ch), NSColor(calibratedRed: 0.12, green: 0.13, blue: 0.17, alpha: 1), "Tile 0 · Code Editor"),
            (NSRect(x: margin * 2 + cw, y: margin + ch + margin, width: cw, height: ch), NSColor(calibratedRed: 0.96, green: 0.97, blue: 0.99, alpha: 1), "Tile 1 · Light Document"),
            (NSRect(x: margin, y: margin, width: cw, height: ch), NSColor(calibratedRed: 0.10, green: 0.12, blue: 0.15, alpha: 1), "Tile 2 · Metrics & Chroma"),
            (NSRect(x: margin * 2 + cw, y: margin, width: cw, height: ch), NSColor(calibratedRed: 0.14, green: 0.12, blue: 0.16, alpha: 1), "Tile 3 · Inspector"),
        ]
        let codeLines = [
            ("func ", NSColor.systemPink, "encodeFrame(_ buffer: CVPixelBuffer, pts: CMTime) -> Bool {"),
            ("    let ", NSColor.systemCyan, "dirty = cutter.mask(forDirtyRects: rects)"),
            ("    guard ", NSColor.systemOrange, "backlog.frames <= 2 && backlog.bytes < 1_500_000 else { return false }"),
            ("    for ", NSColor.systemPink, "tile in 0..<tileCount where (mask & (1 << tile)) != 0 {"),
            ("        // ", NSColor.systemGreen, "Sharp colored text stresses 4:2:0 chroma & PNG stills"),
            ("        tileEncoders[tile]", NSColor.systemYellow, ".encode(copy, pts: pts, forceKeyframe: key)"),
            ("    }", NSColor.systemPink, " // tile boundary alignment check 0x83 0x84 0x85"),
            ("    return ", NSColor.systemCyan, "true // p95 <= 50ms, p99 <= 80ms, max <= 120ms"),
        ]
        let mono = NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular)
        let titleFont = NSFont.systemFont(ofSize: 13, weight: .semibold)

        for (idx, (rect, bg, title)) in cards.enumerated() {
            let path = NSBezierPath(roundedRect: rect, xRadius: 10, yRadius: 10)
            bg.setFill()
            path.fill()
            NSColor(calibratedWhite: idx == 1 ? 0.8 : 0.28, alpha: 1).setStroke()
            path.lineWidth = 1.0
            path.stroke()

            let isLight = idx == 1
            let fg: NSColor = isLight ? .black : NSColor(calibratedWhite: 0.90, alpha: 1)
            (title as NSString).draw(
                at: NSPoint(x: rect.minX + 16, y: rect.maxY - 30),
                withAttributes: [.font: titleFont, .foregroundColor: fg]
            )

            // Draw colorful status pills
            let pillColors: [NSColor] = [.systemRed, .systemOrange, .systemGreen, .systemBlue, .systemPurple]
            for (pIdx, col) in pillColors.enumerated() {
                let pr = NSRect(x: rect.minX + 16 + CGFloat(pIdx) * 84, y: rect.maxY - 58, width: 74, height: 18)
                col.setFill()
                NSBezierPath(roundedRect: pr, xRadius: 4, yRadius: 4).fill()
                ("TAG-\(idx)\(pIdx)" as NSString).draw(
                    at: NSPoint(x: pr.minX + 14, y: pr.minY + 2),
                    withAttributes: [.font: NSFont.monospacedSystemFont(ofSize: 10, weight: .bold), .foregroundColor: NSColor.white]
                )
            }

            // Draw dense colored text lines
            var lineY = rect.maxY - 84
            var row = 0
            while lineY > rect.minY + 14 {
                let (kw, kwColor, rest) = codeLines[row % codeLines.count]
                let lineNum = String(format: "%02d ", row + 1)
                (lineNum as NSString).draw(
                    at: NSPoint(x: rect.minX + 14, y: lineY),
                    withAttributes: [.font: mono, .foregroundColor: NSColor.gray]
                )
                let kwAttr: [NSAttributedString.Key: Any] = [.font: mono, .foregroundColor: isLight ? NSColor.systemBlue : kwColor]
                let kwSize = (kw as NSString).size(withAttributes: kwAttr)
                (kw as NSString).draw(at: NSPoint(x: rect.minX + 42, y: lineY), withAttributes: kwAttr)
                (rest as NSString).draw(
                    at: NSPoint(x: rect.minX + 42 + kwSize.width, y: lineY),
                    withAttributes: [.font: mono, .foregroundColor: fg]
                )
                lineY -= 18
                row += 1
            }
        }
    }
}

/// Foreground draggable window with realistic UI chrome, text, and frame ticker.
final class DragCardView: NSView {
    var frameNumber: Int = 0
    private static let titleFont = NSFont.systemFont(ofSize: 12, weight: .semibold)
    private static let bodyFont = NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular)
    override var isOpaque: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        NSColor(calibratedRed: 0.16, green: 0.17, blue: 0.21, alpha: 1.0).setFill()
        bounds.fill()

        // Title bar
        let titleRect = NSRect(x: 0, y: bounds.height - 32, width: bounds.width, height: 32)
        NSColor(calibratedRed: 0.22, green: 0.24, blue: 0.29, alpha: 1.0).setFill()
        titleRect.fill()

        let dots: [NSColor] = [.systemRed, .systemYellow, .systemGreen]
        for (i, c) in dots.enumerated() {
            c.setFill()
            NSBezierPath(ovalIn: NSRect(x: 12 + CGFloat(i) * 18, y: bounds.height - 22, width: 12, height: 12)).fill()
        }
        ("Sidetab Benchmark Window · Frame #\(frameNumber)" as NSString).draw(
            at: NSPoint(x: 78, y: bounds.height - 24),
            withAttributes: [.font: DragCardView.titleFont, .foregroundColor: NSColor.white]
        )

        // Crisp high-detail interior
        let bodyFont = DragCardView.bodyFont
        let lines = [
            "Latency benchmark: crossing all 4 tile seams (2x2 @ 1200x800)",
            "Color edge check: R=255 G=0 B=0 | R=0 G=255 B=0 | R=0 G=128 B=255",
            "Target USB: p95 <= 50ms, p99 <= 80ms, max <= 120ms, >= 55 fps",
            "Checking tearing, streaking, stale stills, and head-of-line blocks",
        ]
        for i in 0..<14 {
            let y = bounds.height - 56 - CGFloat(i) * 20
            if y < 12 { break }
            let col: NSColor = [NSColor.white, NSColor.systemCyan, NSColor.systemYellow, NSColor.systemGreen][i % 4]
            let n = frameNumber + i
            let text = "[" + String(repeating: "0", count: max(0, 4 - String(n).count)) + String(n) + "] " + lines[i % lines.count]
            (text as NSString).draw(at: NSPoint(x: 14, y: y), withAttributes: [.font: bodyFont, .foregroundColor: col])
        }

        // Moving phase bar inside window so even single-pixel checks catch stalls
        let barW: CGFloat = 80
        let barX = CGFloat((frameNumber * 11) % max(1, Int(bounds.width - barW - 28))) + 14
        NSColor.systemOrange.setFill()
        NSBezierPath(roundedRect: NSRect(x: barX, y: 12, width: barW, height: 10), xRadius: 3, yRadius: 3).fill()

        NSColor(calibratedWhite: 0.45, alpha: 1).setStroke()
        let border = NSBezierPath(rect: bounds.insetBy(dx: 0.5, dy: 0.5))
        border.lineWidth = 1
        border.stroke()
    }
}

/// Continuously scrolling sharp syntax-highlighted text view covering all 4 tiles.
final class ScrollingTextView: NSView {
    var scrollOffset: CGFloat = 0
    override var isOpaque: Bool { true }

    private let mono = NSFont.monospacedSystemFont(ofSize: 13, weight: .regular)
    private let colors: [NSColor] = [
        .white,
        NSColor(calibratedRed: 0.45, green: 0.85, blue: 1.0, alpha: 1),
        NSColor(calibratedRed: 0.65, green: 0.95, blue: 0.55, alpha: 1),
        NSColor(calibratedRed: 1.0, green: 0.78, blue: 0.40, alpha: 1),
        NSColor(calibratedRed: 1.0, green: 0.55, blue: 0.65, alpha: 1),
    ]

    override func draw(_ dirtyRect: NSRect) {
        NSColor(calibratedRed: 0.08, green: 0.09, blue: 0.11, alpha: 1).setFill()
        bounds.fill()

        let rowH: CGFloat = 22
        let firstLine = Int(floor(scrollOffset / rowH))
        let frac = scrollOffset - CGFloat(firstLine) * rowH
        let visibleRows = Int(ceil(bounds.height / rowH)) + 2

        for i in 0..<visibleRows {
            let lineIdx = firstLine + i
            let y = bounds.height - CGFloat(i) * rowH + frac
            if lineIdx % 2 == 0 {
                NSColor(calibratedWhite: 1.0, alpha: 0.03).setFill()
                NSRect(x: 0, y: y - 3, width: bounds.width, height: rowH).fill()
            }
            let badgeColor = colors[lineIdx % colors.count]
            badgeColor.setFill()
            NSRect(x: 16, y: y + 1, width: 8, height: 12).fill()

            let text = String(
                format: "%06d | tile-scroll | pts=%08d | func renderTile(index: %d, mask: 0x0F, qp: 36) -> latency=%.1f ms | ABCDEFGHIJKLMNOPQRSTUVWXYZ 0123456789",
                lineIdx, lineIdx * 16667, lineIdx % 4, Double(lineIdx % 50) * 0.7
            )
            (text as NSString).draw(
                at: NSPoint(x: 34, y: y),
                withAttributes: [.font: mono, .foregroundColor: badgeColor]
            )
        }
    }
}

/// Long code lines moving sideways at a constant speed, for the horizontal COPY workload. Every row
/// moves by the same offset, so the frame is a pure horizontal shift of the previous one.
final class HorizontalScrollingTextView: NSView {
    var scrollOffset: CGFloat = 0
    override var isOpaque: Bool { true }

    private let mono = NSFont.monospacedSystemFont(ofSize: 13, weight: .regular)
    private let colors: [NSColor] = [
        .white,
        NSColor(calibratedRed: 0.45, green: 0.85, blue: 1.0, alpha: 1),
        NSColor(calibratedRed: 0.65, green: 0.95, blue: 0.55, alpha: 1),
        NSColor(calibratedRed: 1.0, green: 0.78, blue: 0.40, alpha: 1),
    ]

    override func draw(_ dirtyRect: NSRect) {
        NSColor(calibratedRed: 0.08, green: 0.09, blue: 0.11, alpha: 1).setFill()
        bounds.fill()

        let rowH: CGFloat = 22
        let rows = Int(ceil(bounds.height / rowH)) + 1
        for row in 0..<rows {
            let y = bounds.height - CGFloat(row) * rowH + 3
            if row % 2 == 0 {
                NSColor(calibratedWhite: 1.0, alpha: 0.03).setFill()
                NSRect(x: 0, y: y - 3, width: bounds.width, height: rowH).fill()
            }
            let color = colors[row % colors.count]
            (HorizontalScrollingTextView.line(row) as NSString).draw(
                at: NSPoint(x: 16 - scrollOffset, y: y),
                withAttributes: [.font: mono, .foregroundColor: color]
            )
        }

        // Bottom scrollbar: the thumb position follows the offset, so it moves horizontally too.
        let track = NSRect(x: 16, y: 8, width: bounds.width - 32, height: 8)
        NSColor(calibratedWhite: 0.25, alpha: 1).setFill()
        NSBezierPath(roundedRect: track, xRadius: 4, yRadius: 4).fill()
        let span = CGFloat(HorizontalScrollingTextView.lineWidth)
        let thumbWidth = max(120, track.width * track.width / span)
        let travel = track.width - thumbWidth
        let fraction = min(1.0, scrollOffset / max(1, span - track.width))
        NSColor(calibratedWhite: 0.6, alpha: 1).setFill()
        NSBezierPath(
            roundedRect: NSRect(x: track.minX + travel * fraction, y: track.minY, width: thumbWidth, height: track.height),
            xRadius: 4,
            yRadius: 4
        ).fill()
    }

    /// One long line per row, about 9,000 px wide, unique per row so no shift matches by accident.
    static func line(_ row: Int) -> String {
        (0..<70).map { token in
            "t\(row)_\(token)·render(pass: \(token * 37 % 97), mask: 0x\(String(token * 13 % 255, radix: 16)))"
        }.joined(separator: " ")
    }

    static let lineWidth = 9000
}

final class FullAreaAnimView: NSView {
    var phase: Double = 0
    var frameNumber: Int = 0
    override var isOpaque: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        let w = bounds.width
        let h = bounds.height
        // Animated high-frequency stripes + moving geometric blocks across entire 2400x1600 area
        let stripeCount = 24
        let stripeW = w / CGFloat(stripeCount)
        let shift = CGFloat(fmod(phase * 140.0, Double(stripeW * 2)))
        for i in -2..<(stripeCount + 2) {
            let hue = CGFloat(fmod(Double(i) / Double(stripeCount) + phase * 0.12, 1.0))
            let safeHue = hue < 0 ? hue + 1 : hue
            NSColor(calibratedHue: safeHue, saturation: 0.55, brightness: (i & 1) == 0 ? 0.28 : 0.18, alpha: 1).setFill()
            NSRect(x: CGFloat(i) * stripeW + shift, y: 0, width: stripeW + 1, height: h).fill()
        }

        // Moving horizontal bars & crisp text in all 4 quadrants
        let font = NSFont(name: "Menlo-Bold", size: 16) ?? NSFont.boldSystemFont(ofSize: 16)
        for q in 0..<4 {
            let cx = (q % 2 == 0 ? w * 0.25 : w * 0.75) + CGFloat(sin(phase * 2.3 + Double(q)) * 180)
            let cy = (q < 2 ? h * 0.75 : h * 0.25) + CGFloat(cos(phase * 1.9 + Double(q) * 1.4) * 130)
            NSColor(calibratedHue: CGFloat(q) * 0.25, saturation: 0.85, brightness: 0.9, alpha: 1).setFill()
            NSBezierPath(roundedRect: NSRect(x: cx - 120, y: cy - 50, width: 240, height: 100), xRadius: 12, yRadius: 12).fill()
            ("FULL ANIM Q\(q) #\(frameNumber)" as NSString).draw(
                at: NSPoint(x: cx - 95, y: cy - 10),
                withAttributes: [.font: font, .foregroundColor: NSColor.black]
            )
        }

        // Sweeping vertical tear-detection line
        let lineX = CGFloat(fmod(phase * 620.0, Double(w)))
        NSColor.white.setFill()
        NSRect(x: lineX, y: 0, width: 6, height: h).fill()
    }
}

/// Display-local layout of the `video` workload's two animated regions, so the static mask
/// used for the mid-run MAE matches what is actually on screen.
struct VideoLayout {
    let panelRect: NSRect
    let chatRect: NSRect

    static func make(for frame: NSRect) -> VideoLayout {
        VideoLayout(
            panelRect: NSRect(x: 40, y: (frame.height - 450) / 2, width: 800, height: 450),
            chatRect: NSRect(x: frame.width - 300, y: 0, width: 300, height: frame.height)
        )
    }
}

/// Animated 800x450 gradient panel with a moving highlight band and a text ticker.
final class VideoPanelView: NSView {
    var phase: Double = 0
    override var isOpaque: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        let base = CGFloat(fmod(phase * 0.07, 1.0))
        let colors = (0..<4).map { i -> NSColor in
            NSColor(
                calibratedHue: CGFloat(fmod(Double(base) + Double(i) * 0.11, 1.0)),
                saturation: 0.62,
                brightness: i % 2 == 0 ? 0.52 : 0.28,
                alpha: 1
            )
        }
        NSGradient(colors: colors)?.draw(in: bounds, angle: CGFloat(fmod(phase * 23.0, 360.0)))

        let bandW = bounds.width * 0.3
        let bandX = CGFloat(fmod(phase * 260.0, Double(bounds.width + bandW))) - bandW
        NSColor(calibratedWhite: 1.0, alpha: 0.14).setFill()
        NSRect(x: bandX, y: 0, width: bandW, height: bounds.height).fill()

        NSColor(calibratedWhite: 1.0, alpha: 0.5).setStroke()
        NSBezierPath(rect: bounds.insetBy(dx: 0.5, dy: 0.5)).stroke()

        let mono = NSFont.monospacedSystemFont(ofSize: 18, weight: .bold)
        let ticker = String(
            format: "TICKER %06d · gradient %5.1f° · video workload · moving content stays inside this panel",
            Int(phase * 60) + 1, fmod(phase * 23.0, 360.0)
        )
        let width = (ticker as NSString).size(withAttributes: [.font: mono]).width
        let x = bounds.width + 20 - CGFloat(fmod(phase * 140.0, Double(width + bounds.width + 40)))
        (ticker as NSString).draw(
            at: NSPoint(x: x, y: bounds.midY - 10),
            withAttributes: [.font: mono, .foregroundColor: NSColor.white]
        )
    }
}

/// 300 pt chat column that appends one line every 1.2 s.
final class ChatColumnView: NSView {
    private var lines: [String] = []
    private var seq = 0
    private static let titleFont = NSFont.systemFont(ofSize: 13, weight: .semibold)
    private static let bodyFont = NSFont.monospacedSystemFont(ofSize: 11.5, weight: .regular)
    override var isOpaque: Bool { true }

    func appendLine() {
        seq += 1
        let stamp = String(format: "%02d:%02d", seq / 60, seq % 60)
        lines.append("\(stamp) user\(seq): overlapping work \(seq * 137 % 997) ms")
        let maxLines = max(1, Int((bounds.height - 64) / 20))
        if lines.count > maxLines { lines.removeFirst(lines.count - maxLines) }
        needsDisplay = true
    }

    override func draw(_ dirtyRect: NSRect) {
        NSColor(calibratedRed: 0.12, green: 0.13, blue: 0.17, alpha: 1.0).setFill()
        bounds.fill()
        NSColor(calibratedRed: 0.20, green: 0.22, blue: 0.28, alpha: 1.0).setFill()
        NSRect(x: 0, y: bounds.height - 36, width: bounds.width, height: 36).fill()
        ("Chat · online" as NSString).draw(
            at: NSPoint(x: 14, y: bounds.height - 25),
            withAttributes: [.font: ChatColumnView.titleFont, .foregroundColor: NSColor.white]
        )
        var y = bounds.height - 62
        for (i, line) in lines.reversed().enumerated() {
            let color = i % 2 == 0 ? NSColor(calibratedWhite: 0.88, alpha: 1) : NSColor(calibratedRed: 0.55, green: 0.80, blue: 1.0, alpha: 1)
            (line as NSString).draw(
                at: NSPoint(x: 14, y: y),
                withAttributes: [.font: ChatColumnView.bodyFont, .foregroundColor: color]
            )
            y -= 20
            if y < 10 { break }
        }
    }
}

/// Text view that appends one character every 120 ms strictly inside the top-left tile.
final class TypingTextView: NSView {
    private(set) var text = ""
    var spinnerPhase: Double? = nil
    var latchFlashPhase: Int = 0
    private static let mono = NSFont.monospacedSystemFont(ofSize: 22, weight: .regular)
    private static let sample = "The quick brown fox jumps over the lazy dog. 0123456789 - typing stays inside tile zero. "
    override var isOpaque: Bool { true }

    func appendNext() {
        text.append(TypingTextView.sample[TypingTextView.sample.index(TypingTextView.sample.startIndex, offsetBy: text.count % TypingTextView.sample.count)])
        needsDisplay = true
    }

    override func draw(_ dirtyRect: NSRect) {
        if latchFlashPhase > 0 {
            let step: CGFloat = 12
            var seed: UInt64 = UInt64(latchFlashPhase) &* 0x9E3779B97F4A7C15
            var y: CGFloat = 0
            while y < bounds.height {
                var x: CGFloat = 0
                while x < bounds.width {
                    seed = seed &* 6364136223846793005 &+ 1442695040888963407
                    let r = CGFloat((seed >> 16) & 0xFF) / 255.0
                    let g = CGFloat((seed >> 24) & 0xFF) / 255.0
                    let b = CGFloat((seed >> 32) & 0xFF) / 255.0
                    NSColor(calibratedRed: r, green: g, blue: b, alpha: 1.0).setFill()
                    NSRect(x: x, y: y, width: step, height: step).fill()
                    x += step
                }
                y += step
            }
            return
        }
        NSColor(calibratedWhite: 0.97, alpha: 1.0).setFill()
        bounds.fill()
        let attrs: [NSAttributedString.Key: Any] = [.font: TypingTextView.mono, .foregroundColor: NSColor.black]
        let charW = max(1, ("M" as NSString).size(withAttributes: attrs).width)
        let left: CGFloat = 40
        let rightLimit = max(left + charW * 4, bounds.midX - 40)
        let topY = bounds.height - 64
        let bottomLimit = bounds.midY + 48
        let lineH: CGFloat = 30
        let cols = max(1, Int((rightLimit - left) / charW))
        let rows = max(1, Int((topY - bottomLimit) / lineH) + 1)
        let pageCap = cols * rows
        let offset = text.isEmpty ? 0 : ((text.count - 1) / pageCap) * pageCap
        let page = String(text.dropFirst(offset))

        var idx = page.startIndex
        var row = 0
        var caretX = left
        var caretY = topY
        while idx < page.endIndex && row < rows {
            let end = page.index(idx, offsetBy: cols, limitedBy: page.endIndex) ?? page.endIndex
            let line = String(page[idx..<end])
            let y = topY - CGFloat(row) * lineH
            (line as NSString).draw(at: NSPoint(x: left, y: y), withAttributes: attrs)
            caretX = left + CGFloat(line.count) * charW
            caretY = y
            idx = end
            row += 1
        }
        NSColor.systemBlue.setFill()
        NSRect(x: caretX, y: caretY - 2, width: 2, height: 26).fill()

        if let phase = spinnerPhase {
            let cx = bounds.width - 96.0
            let cy: CGFloat = 96.0
            let r: CGFloat = 11.0
            let path = NSBezierPath()
            let startDeg = CGFloat(phase * 360.0)
            path.appendArc(withCenter: NSPoint(x: cx, y: cy), radius: r, startAngle: startDeg, endAngle: startDeg + 250.0)
            path.lineWidth = 3.0
            path.lineCapStyle = .round
            NSColor.systemBlue.setStroke()
            path.stroke()
        }
    }
}

final class WorkloadRunner {
    let display: SidetabDisplay
    private var backdropWindow: NSWindow?
    private var activeWindow: NSWindow?
    private var secondWindow: NSWindow?
    private var timer: DispatchSourceTimer?
    private var displayLink: CVDisplayLink?
    private var tickBox: TickBox?
    private var frameCount = 0
    private var savedMouseLocation: CGPoint?
    private var mouseDown = false
    /// `cursor` workload: when each mouse move was posted (host uptime µs).
    private(set) var cursorEventsUs: [UInt64] = []
    /// `onset` workload: when each motion burst started and stopped (host uptime µs).
    private(set) var onsetOnsetsUs: [UInt64] = []
    private(set) var onsetStopsUs: [UInt64] = []
    /// Times the workload changed the picture on purpose (typing keystrokes), for input -> glass.
    private(set) var inputEventsUs: [UInt64] = []

    init(display: SidetabDisplay) {
        self.display = display
    }

    func showBackdrop() {
        let win = BenchPanel(
            contentRect: display.appKitFrame,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        win.isReleasedWhenClosed = false
        win.level = .floating
        win.hidesOnDeactivate = false
        win.collectionBehavior = [.canJoinAllSpaces, .stationary]
        win.contentView = RichBackdropView(frame: NSRect(origin: .zero, size: display.appKitFrame.size))
        win.setFrame(display.appKitFrame, display: true)
        win.orderFrontRegardless()
        self.backdropWindow = win
    }

    func startWorkload(
        _ name: String,
        durationSec: Double,
        onMotionStart: (() -> Void)? = nil,
        onScreencapMid: (() -> Void)?,
        onFinished: @escaping (_ activeMotionSec: Double) -> Void
    ) {
        let frame = display.appKitFrame
        var midCapDone = false

        switch name {
        case "drag":
            showBackdrop()
            let winSize = NSSize(width: 500, height: 340)
            let startOrigin = NSPoint(x: frame.midX - winSize.width / 2, y: frame.midY - winSize.height / 2)
            let win = BenchPanel(
                contentRect: NSRect(origin: startOrigin, size: winSize),
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            win.hasShadow = true
            let card = DragCardView(frame: NSRect(origin: .zero, size: winSize))
            win.contentView = card
            win.setFrameOrigin(startOrigin)
            win.orderFrontRegardless()
            self.activeWindow = win

            let ax = (frame.width - winSize.width) * 0.45
            let ay = (frame.height - winSize.height) * 0.45
            let cx = frame.minX + (frame.width - winSize.width) * 0.5
            let cy = frame.minY + (frame.height - winSize.height) * 0.5

            // Wait 500ms so the static backdrop settles into lossless stills before motion starts.
            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(500)) { [weak self] in
                guard let self else { return }
                let startedAt = CACurrentMediaTime()
                onMotionStart?()
                self.start60HzTimer { [weak self] in
                    guard let self else { return }
                    let t = CACurrentMediaTime() - startedAt
                    if !midCapDone && t >= durationSec * 0.5 {
                        midCapDone = true
                        onScreencapMid?()
                    }
                    if t >= durationSec {
                        self.stopTimer()
                        onFinished(t)
                        return
                    }
                    self.frameCount += 1
                    let x = (cx + ax * CGFloat(sin(t * 2.0 * .pi * 0.37))).rounded()
                    let y = (cy + ay * CGFloat(cos(t * 2.0 * .pi * 0.53))).rounded()
                    win.setFrameOrigin(NSPoint(x: x, y: y))
                    card.frameNumber = self.frameCount
                    card.needsDisplay = true
                }
            }

        case "scroll":
            let startedAt = CACurrentMediaTime()
            onMotionStart?()
            let insetRect = frame.insetBy(dx: 60, dy: 40)
            let win = BenchPanel(
                contentRect: insetRect,
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            let view = ScrollingTextView(frame: NSRect(origin: .zero, size: insetRect.size))
            win.contentView = view
            win.orderFrontRegardless()
            self.activeWindow = win

            start60HzTimer { [weak self] in
                guard let self else { return }
                let t = CACurrentMediaTime() - startedAt
                if !midCapDone && t >= durationSec * 0.5 {
                    midCapDone = true
                    onScreencapMid?()
                }
                if t >= durationSec {
                    self.stopTimer()
                    onFinished(t)
                    return
                }
                self.frameCount += 1
                view.scrollOffset = CGFloat(t * 360.0)
                view.needsDisplay = true
            }

        case "hscroll":
            let startedAt = CACurrentMediaTime()
            onMotionStart?()
            let insetRect = frame.insetBy(dx: 60, dy: 40)
            let win = BenchPanel(
                contentRect: insetRect,
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            let view = HorizontalScrollingTextView(frame: NSRect(origin: .zero, size: insetRect.size))
            win.contentView = view
            win.orderFrontRegardless()
            self.activeWindow = win

            start60HzTimer { [weak self] in
                guard let self else { return }
                let t = CACurrentMediaTime() - startedAt
                if !midCapDone && t >= durationSec * 0.5 {
                    midCapDone = true
                    onScreencapMid?()
                }
                if t >= durationSec {
                    self.stopTimer()
                    onFinished(t)
                    return
                }
                self.frameCount += 1
                view.scrollOffset = CGFloat(t * 140.0)
                view.needsDisplay = true
            }

        case "full", "fullvideo":
            let startedAt = CACurrentMediaTime()
            onMotionStart?()
            let win = BenchPanel(
                contentRect: frame,
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            let view = FullAreaAnimView(frame: NSRect(origin: .zero, size: frame.size))
            win.contentView = view
            win.orderFrontRegardless()
            self.activeWindow = win

            start60HzTimer { [weak self] in
                guard let self else { return }
                let t = CACurrentMediaTime() - startedAt
                if !midCapDone && t >= durationSec * 0.5 {
                    midCapDone = true
                    onScreencapMid?()
                }
                if t >= durationSec {
                    self.stopTimer()
                    onFinished(t)
                    return
                }
                self.frameCount += 1
                view.phase = t
                view.frameNumber = self.frameCount
                view.needsDisplay = true
            }

        case "youtube":
            // A real YouTube video in a full-display web view: the engine sees what a user
            // watching YouTube on the tablet produces. SIDETAB_BENCH_YT picks the video id.
            let startedAt = CACurrentMediaTime()
            onMotionStart?()
            let win = BenchPanel(
                contentRect: frame,
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            let config = WKWebViewConfiguration()
            config.mediaTypesRequiringUserActionForPlayback = []
            let web = WKWebView(frame: NSRect(origin: .zero, size: frame.size), configuration: config)
            let id = ProcessInfo.processInfo.environment["SIDETAB_BENCH_YT"] ?? "LXb3EKWsInQ"
            let html = """
            <html><body style="margin:0;background:#000;overflow:hidden">
            <iframe style="border:0;width:100vw;height:100vh"
             src="https://www.youtube.com/embed/\(id)?autoplay=1&mute=1&controls=0&playsinline=1&start=30"
             allow="autoplay; encrypted-media" referrerpolicy="strict-origin-when-cross-origin"></iframe>
            </body></html>
            """
            web.loadHTMLString(html, baseURL: URL(string: "https://sidetab.invalid/"))
            win.contentView = web
            win.orderFrontRegardless()
            self.activeWindow = win

            start60HzTimer { [weak self] in
                guard let self else { return }
                let t = CACurrentMediaTime() - startedAt
                if !midCapDone && t >= durationSec * 0.5 {
                    midCapDone = true
                    onScreencapMid?()
                }
                if t >= durationSec {
                    self.stopTimer()
                    onFinished(t)
                    return
                }
                self.frameCount += 1
            }

        case "video":
            showBackdrop()
            let layout = VideoLayout.make(for: frame)
            let panelOrigin = NSPoint(x: frame.minX + layout.panelRect.minX, y: frame.minY + layout.panelRect.minY)
            let panel = BenchPanel(
                contentRect: NSRect(origin: panelOrigin, size: layout.panelRect.size),
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            panel.isReleasedWhenClosed = false
            panel.level = .statusBar
            panel.hidesOnDeactivate = false
            panel.hasShadow = false
            let panelView = VideoPanelView(frame: NSRect(origin: .zero, size: layout.panelRect.size))
            panel.contentView = panelView
            panel.setFrameOrigin(panelOrigin)
            panel.orderFrontRegardless()
            self.activeWindow = panel

            let chatOrigin = NSPoint(x: frame.minX + layout.chatRect.minX, y: frame.minY + layout.chatRect.minY)
            let chat = BenchPanel(
                contentRect: NSRect(origin: chatOrigin, size: layout.chatRect.size),
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            chat.isReleasedWhenClosed = false
            chat.level = .statusBar
            chat.hidesOnDeactivate = false
            chat.hasShadow = false
            let chatView = ChatColumnView(frame: NSRect(origin: .zero, size: layout.chatRect.size))
            chat.contentView = chatView
            chat.setFrameOrigin(chatOrigin)
            chat.orderFrontRegardless()
            self.secondWindow = chat

            // Wait 500ms so the static backdrop settles into lossless stills before motion starts.
            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(500)) { [weak self] in
                guard let self else { return }
                let startedAt = CACurrentMediaTime()
                onMotionStart?()
                var lastChatAppend = 0.0
                self.start60HzTimer { [weak self] in
                    guard let self else { return }
                    let t = CACurrentMediaTime() - startedAt
                    if !midCapDone && t >= durationSec * 0.5 {
                        midCapDone = true
                        onScreencapMid?()
                    }
                    if t >= durationSec {
                        self.stopTimer()
                        onFinished(t)
                        return
                    }
                    self.frameCount += 1
                    panelView.phase = t
                    panelView.needsDisplay = true
                    if t - lastChatAppend >= 1.2 {
                        lastChatAppend = t
                        chatView.appendLine()
                    }
                }
            }

        case "typing", "typing-spinner":
            let withSpinner = (name == "typing-spinner")
            let startedAt = CACurrentMediaTime()
            onMotionStart?()
            let win = BenchPanel(
                contentRect: frame,
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            let view = TypingTextView(frame: NSRect(origin: .zero, size: frame.size))
            if withSpinner {
                view.spinnerPhase = 0.0
                view.latchFlashPhase = 1
            }
            win.contentView = view
            win.orderFrontRegardless()
            self.activeWindow = win

            var charactersAppended = 0
            var flashFrames = 0
            start60HzTimer { [weak self] in
                guard let self else { return }
                let t = CACurrentMediaTime() - startedAt
                if !midCapDone && t >= durationSec * 0.5 {
                    midCapDone = true
                    onScreencapMid?()
                }
                if t >= durationSec {
                    self.stopTimer()
                    onFinished(t)
                    return
                }
                if withSpinner && t < 0.25 {
                    flashFrames += 1
                    view.latchFlashPhase = flashFrames
                    view.needsDisplay = true
                    return
                } else if withSpinner && view.latchFlashPhase != 0 {
                    view.latchFlashPhase = 0
                    view.needsDisplay = true
                }
                if withSpinner {
                    view.spinnerPhase = t * 1.4
                    view.needsDisplay = true
                }
                let due = Int(t / 0.12)
                while charactersAppended < due {
                    charactersAppended += 1
                    view.appendNext()
                    self.inputEventsUs.append(nowUptimeUs())
                }
            }

        case "onset":
            showBackdrop()
            let winSize = NSSize(width: 500, height: 340)
            let startOrigin = NSPoint(x: frame.midX - winSize.width / 2, y: frame.midY - winSize.height / 2)
            let win = BenchPanel(
                contentRect: NSRect(origin: startOrigin, size: winSize),
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            win.hasShadow = true
            let card = DragCardView(frame: NSRect(origin: .zero, size: winSize))
            win.contentView = card
            win.setFrameOrigin(startOrigin)
            win.orderFrontRegardless()
            self.activeWindow = win

            let ax = (frame.width - winSize.width) * 0.45
            let ay = (frame.height - winSize.height) * 0.45
            let cx = frame.minX + (frame.width - winSize.width) * 0.5
            let cy = frame.minY + (frame.height - winSize.height) * 0.5

            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(500)) { [weak self] in
                guard let self else { return }
                let startedAt = CACurrentMediaTime()
                onMotionStart?()
                var moving = false
                self.start60HzTimer { [weak self] in
                    guard let self else { return }
                    let t = CACurrentMediaTime() - startedAt
                    if t >= durationSec {
                        if moving { self.onsetStopsUs.append(nowUptimeUs()) }
                        self.stopTimer()
                        onFinished(t)
                        return
                    }
                    let shouldMove = fmod(t, 2.0) < 1.0
                    if shouldMove && !moving {
                        moving = true
                        self.onsetOnsetsUs.append(nowUptimeUs())
                    } else if !shouldMove && moving {
                        moving = false
                        self.onsetStopsUs.append(nowUptimeUs())
                    }
                    if !midCapDone && t >= durationSec * 0.5 && shouldMove {
                        midCapDone = true
                        onScreencapMid?()
                    }
                    if shouldMove {
                        self.frameCount += 1
                        let x = (cx + ax * CGFloat(sin(t * 2.0 * .pi * 0.37))).rounded()
                        let y = (cy + ay * CGFloat(cos(t * 2.0 * .pi * 0.53))).rounded()
                        win.setFrameOrigin(NSPoint(x: x, y: y))
                        card.frameNumber = self.frameCount
                        card.needsDisplay = true
                    }
                }
            }

        case "cgdrag":
            showBackdrop()
            let winSize = NSSize(width: 480, height: 320)
            let startOrigin = NSPoint(x: frame.midX - winSize.width / 2, y: frame.midY - winSize.height / 2)
            let win = NSPanel(
                contentRect: NSRect(origin: startOrigin, size: winSize),
                styleMask: [.titled, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.title = "Sidetab CGEvent Drag Test"
            win.isReleasedWhenClosed = false
            win.hidesOnDeactivate = false
            win.level = .statusBar
            let card = DragCardView(frame: NSRect(origin: .zero, size: winSize))
            win.contentView = card
            win.setFrameOrigin(startOrigin)
            win.orderFrontRegardless()
            self.activeWindow = win

            // Save user's cursor, wait 500ms for backdrop stills to settle, then drag title bar
            self.savedMouseLocation = CGEvent(source: nil)?.location
            let titleAppKitPt = NSPoint(x: win.frame.midX, y: win.frame.maxY - 12)
            let startCG = display.appKitToCG(titleAppKitPt)
            let dragRadiusX = min(300.0, Double(frame.width - winSize.width) * 0.44)
            let dragRadiusY = min(190.0, Double(frame.height - winSize.height) * 0.42)

            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(500)) { [weak self] in
                guard let self else { return }
                let dragStart = CACurrentMediaTime()
                onMotionStart?()
                CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: startCG, mouseButton: .left)?.post(tap: .cghidEventTap)
                usleep(20_000)
                CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: startCG, mouseButton: .left)?.post(tap: .cghidEventTap)
                self.mouseDown = true

                self.start60HzTimer { [weak self] in
                    guard let self else { return }
                    let t = CACurrentMediaTime() - dragStart
                    if !midCapDone && t >= durationSec * 0.5 {
                        midCapDone = true
                        onScreencapMid?()
                    }
                    if t >= durationSec {
                        self.stopTimer()
                        self.releaseCGMouse(at: CGPoint(
                            x: startCG.x + dragRadiusX * sin(t * 2.0 * .pi * 0.4),
                            y: startCG.y + dragRadiusY * sin(t * 2.0 * .pi * 0.65)
                        ))
                        onFinished(t)
                        return
                    }
                    self.frameCount += 1
                    let pt = CGPoint(
                        x: (startCG.x + dragRadiusX * sin(t * 2.0 * .pi * 0.4)).rounded(),
                        y: (startCG.y + dragRadiusY * sin(t * 2.0 * .pi * 0.65)).rounded()
                    )
                    CGEvent(mouseEventSource: nil, mouseType: .leftMouseDragged, mouseCursorPosition: pt, mouseButton: .left)?.post(tap: .cghidEventTap)
                }
            }

        case "cursor":
            // Pointer-only motion: mouse moves over a static backdrop, no button held. Measures
            // how long a move takes to show on the tablet (baked into the video, or drawn by
            // the tablet when the client-side cursor is on).
            showBackdrop()
            savedMouseLocation = CGEvent(source: nil)?.location
            let center = display.appKitToCG(NSPoint(x: frame.midX, y: frame.midY))
            let radiusX = Double(frame.width) * 0.4
            let radiusY = Double(frame.height) * 0.4
            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(500)) { [weak self] in
                guard let self else { return }
                let start = CACurrentMediaTime()
                onMotionStart?()
                self.start60HzTimer { [weak self] in
                    guard let self else { return }
                    let t = CACurrentMediaTime() - start
                    if !midCapDone && t >= durationSec * 0.5 {
                        midCapDone = true
                        onScreencapMid?()
                    }
                    if t >= durationSec {
                        self.stopTimer()
                        self.releaseCGMouse(at: center)
                        onFinished(t)
                        return
                    }
                    let pt = CGPoint(
                        x: (center.x + radiusX * sin(t * 2.0 * .pi * 0.4)).rounded(),
                        y: (center.y + radiusY * sin(t * 2.0 * .pi * 0.65)).rounded()
                    )
                    CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left)?.post(tap: .cghidEventTap)
                    self.cursorEventsUs.append(nowUptimeUs())
                }
            }

        case "transitions":
            let startedAt = CACurrentMediaTime()
            onMotionStart?()
            // Cycles of 2.0s idle -> 3.0s drag -> 2.0s idle ...
            showBackdrop()
            let winSize = NSSize(width: 500, height: 340)
            let startOrigin = NSPoint(x: frame.midX - winSize.width / 2, y: frame.midY - winSize.height / 2)
            let win = BenchPanel(
                contentRect: NSRect(origin: startOrigin, size: winSize),
                styleMask: [.borderless, .nonactivatingPanel],
                backing: .buffered,
                defer: false
            )
            win.isReleasedWhenClosed = false
            win.level = .statusBar
            win.hidesOnDeactivate = false
            win.hasShadow = true
            let card = DragCardView(frame: NSRect(origin: .zero, size: winSize))
            win.contentView = card
            win.orderFrontRegardless()
            self.activeWindow = win

            let ax = (frame.width - winSize.width) * 0.45
            let ay = (frame.height - winSize.height) * 0.45
            let cx = frame.minX + (frame.width - winSize.width) * 0.5
            let cy = frame.minY + (frame.height - winSize.height) * 0.5
            var activeSeconds = 0.0
            var lastTick = startedAt

            start60HzTimer { [weak self] in
                guard let self else { return }
                let now = CACurrentMediaTime()
                let t = now - startedAt
                let dt = now - lastTick
                lastTick = now
                if t >= durationSec {
                    self.stopTimer()
                    onFinished(max(0.1, activeSeconds))
                    return
                }
                let phaseInCycle = fmod(t, 5.0)
                let moving = phaseInCycle >= 2.0 // 2s idle, 3s motion
                if !midCapDone && t >= durationSec * 0.55 && moving {
                    midCapDone = true
                    onScreencapMid?()
                }
                if moving {
                    activeSeconds += dt
                    self.frameCount += 1
                    let x = (cx + ax * CGFloat(sin(t * 2.0 * .pi * 0.41))).rounded()
                    let y = (cy + ay * CGFloat(cos(t * 2.0 * .pi * 0.57))).rounded()
                    win.setFrameOrigin(NSPoint(x: x, y: y))
                    card.frameNumber = self.frameCount
                    card.needsDisplay = true
                }
            }

        default:
            onFinished(0)
        }
    }

    func teardown() {
        stopTimer()
        if mouseDown {
            releaseCGMouse(at: CGEvent(source: nil)?.location ?? .zero)
        }
        activeWindow?.orderOut(nil)
        activeWindow?.close()
        activeWindow = nil
        secondWindow?.orderOut(nil)
        secondWindow?.close()
        secondWindow = nil
        backdropWindow?.orderOut(nil)
        backdropWindow?.close()
        backdropWindow = nil
    }

    private func releaseCGMouse(at pt: CGPoint) {
        if mouseDown {
            mouseDown = false
            CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left)?.post(tap: .cghidEventTap)
        }
        if let saved = savedMouseLocation {
            savedMouseLocation = nil
            usleep(15_000)
            CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: saved, mouseButton: .left)?.post(tap: .cghidEventTap)
        }
    }

    /// Ticks once per refresh of the Sidetab display (CVDisplayLink), so every refresh carries a
    /// change. A free-running 60 Hz timer beats against the display: two ticks land in one
    /// refresh and the next has none, which caps capture at ~57 fps.
    private func start60HzTimer(_ handler: @escaping () -> Void) {
        stopTimer()
        var link: CVDisplayLink?
        guard CVDisplayLinkCreateWithCGDisplay(display.displayID, &link) == kCVReturnSuccess, let link else {
            let timer = DispatchSource.makeTimerSource(queue: .main)
            timer.schedule(deadline: .now(), repeating: .microseconds(16_667), leeway: .nanoseconds(0))
            timer.setEventHandler(handler: handler)
            timer.resume()
            self.timer = timer
            return
        }
        let box = TickBox(handler)
        tickBox = box
        CVDisplayLinkSetOutputHandler(link) { _, _, _, _, _ in
            DispatchQueue.main.async { box.fire() }
            return kCVReturnSuccess
        }
        CVDisplayLinkStart(link)
        displayLink = link
    }

    private func stopTimer() {
        timer?.cancel()
        timer = nil
        if let link = displayLink { CVDisplayLinkStop(link) }
        displayLink = nil
        tickBox?.cancelled = true
        tickBox = nil
    }
}

/// Main-thread tick target for the display link; ignores ticks queued after a stop.
private final class TickBox {
    var cancelled = false
    private let handler: () -> Void
    init(_ handler: @escaping () -> Void) { self.handler = handler }
    func fire() { if !cancelled { handler() } }
}
