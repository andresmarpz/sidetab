import AppKit
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

/// Sends the pointer to tablets that draw it themselves (HELLO `"cursor":["png"]`).
///
/// With the cursor baked into the video, every pointer move costs a capture, an encode, the
/// wire and a decode of the tiles it touches (~80 ms to the tablet's glass). Here the video is
/// captured without the cursor, and the tablet draws it from CURSOR_SHAPE (the image, when it
/// changes) and CURSOR_POS (where it is, as soon as it moves). The position is polled every
/// few ms and also sampled right after injected tablet input.
final class CursorTracker {
    /// Sends one wire message (type, payload). Called on the tracker's queue or the main queue.
    private let send: (UInt8, Data) -> Void
    private let displayID: CGDirectDisplayID
    /// Stream pixels per display point, so the cursor image is drawn 1:1 on the tablet.
    private let pixelScale: CGFloat
    private let queue = DispatchQueue(label: "com.andresmarpz.sidetab.cursor", qos: .userInteractive)
    private var timer: DispatchSourceTimer?
    private var shapeTimer: DispatchSourceTimer?
    private var lastPosition: (x: Float, y: Float, visible: Bool)?
    private var lastShapeKey: String?
    private var stopped = false

    /// Position poll interval: well under one 120 Hz frame, and cheap (one CGEvent read).
    private static let pollInterval: DispatchTimeInterval = .microseconds(4_000)
    /// Shape changes (I-beam, resize arrows) are rarer; checking them costs an image hash.
    private static let shapeInterval: DispatchTimeInterval = .milliseconds(50)

    init(displayID: CGDirectDisplayID, streamWidth: Int, send: @escaping (UInt8, Data) -> Void) {
        self.displayID = displayID
        self.send = send
        let bounds = CGDisplayBounds(displayID)
        pixelScale = bounds.width > 0 ? CGFloat(streamWidth) / bounds.width : 2
    }

    func start() {
        queue.async {
            guard self.timer == nil, !self.stopped else { return }
            let timer = DispatchSource.makeTimerSource(queue: self.queue)
            timer.schedule(deadline: .now(), repeating: Self.pollInterval, leeway: .microseconds(500))
            timer.setEventHandler { [weak self] in self?.samplePosition() }
            timer.resume()
            self.timer = timer
        }
        // NSCursor is AppKit: read it on the main queue.
        DispatchQueue.main.async {
            guard self.shapeTimer == nil, !self.stopped else { return }
            let timer = DispatchSource.makeTimerSource(queue: .main)
            timer.schedule(deadline: .now(), repeating: Self.shapeInterval, leeway: .milliseconds(5))
            timer.setEventHandler { [weak self] in self?.sampleShape() }
            timer.resume()
            self.shapeTimer = timer
        }
    }

    func stop() {
        queue.sync {
            stopped = true
            timer?.cancel()
            timer = nil
        }
        DispatchQueue.main.async {
            self.shapeTimer?.cancel()
            self.shapeTimer = nil
        }
    }

    /// Samples the position now, e.g. right after a tablet touch was injected.
    func nudge() {
        queue.async { self.samplePosition() }
    }

    /// The last sampled position in display-normalized coordinates, when it was inside the display.
    var lastNormalizedPoint: (x: Float, y: Float)? {
        queue.sync {
            guard let last = lastPosition, last.visible else { return nil }
            return (last.x, last.y)
        }
    }

    private func samplePosition() {
        guard !stopped, let global = CGEvent(source: nil)?.location else { return }
        let bounds = CGDisplayBounds(displayID)
        guard bounds.width > 0, bounds.height > 0 else { return }
        let visible = bounds.contains(global)
        let x = Float((global.x - bounds.minX) / bounds.width)
        let y = Float((global.y - bounds.minY) / bounds.height)
        if let last = lastPosition, last.visible == visible, !visible || (last.x == x && last.y == y) {
            return
        }
        lastPosition = (x, y, visible)
        var payload = Data(capacity: 17)
        payload.append(visible ? 0x01 : 0x00)
        appendFloat(&payload, x)
        appendFloat(&payload, y)
        var sampled = hostUptimeMicros().bigEndian
        withUnsafeBytes(of: &sampled) { payload.append(contentsOf: $0) }
        send(Wire.cursorPosition, payload)
    }

    private func sampleShape() {
        guard !stopped, let cursor = NSCursor.currentSystem else { return }
        let image = cursor.image
        guard image.size.width > 0, image.size.height > 0 else { return }
        let width = Int((image.size.width * pixelScale).rounded())
        let height = Int((image.size.height * pixelScale).rounded())
        guard width > 0, height > 0, width <= 512, height <= 512,
              let rendered = Self.render(image, width: width, height: height) else { return }
        let hotX = Int((cursor.hotSpot.x * pixelScale).rounded())
        let hotY = Int((cursor.hotSpot.y * pixelScale).rounded())
        // The image object changes on every call; compare the pixels.
        let key = "\(width)x\(height)@\(hotX),\(hotY):\(rendered.hash)"
        guard key != lastShapeKey, let png = Self.png(rendered.image) else { return }
        lastShapeKey = key
        var payload = Data(capacity: png.count + 4)
        appendU16(&payload, UInt16(clamping: hotX))
        appendU16(&payload, UInt16(clamping: hotY))
        payload.append(png)
        send(Wire.cursorShape, payload)
    }

    private static func render(_ image: NSImage, width: Int, height: Int) -> (image: CGImage, hash: Int)? {
        guard let context = CGContext(
            data: nil,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: width * 4,
            space: CGColorSpace(name: CGColorSpace.sRGB)!,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { return nil }
        let graphics = NSGraphicsContext(cgContext: context, flipped: false)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = graphics
        image.draw(in: NSRect(x: 0, y: 0, width: width, height: height))
        NSGraphicsContext.restoreGraphicsState()
        guard let cgImage = context.makeImage(), let data = context.data else { return nil }
        // FNV-1a over every pixel (Data's own hash only looks at a prefix).
        var hash: UInt64 = 0xcbf29ce484222325
        let pixels = data.bindMemory(to: UInt8.self, capacity: width * height * 4)
        for index in 0..<(width * height * 4) {
            hash = (hash ^ UInt64(pixels[index])) &* 0x100000001b3
        }
        return (cgImage, Int(truncatingIfNeeded: hash))
    }

    private static func png(_ image: CGImage) -> Data? {
        let output = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(output, UTType.png.identifier as CFString, 1, nil) else { return nil }
        CGImageDestinationAddImage(destination, image, nil)
        guard CGImageDestinationFinalize(destination) else { return nil }
        return output as Data
    }

    private func appendFloat(_ data: inout Data, _ value: Float) {
        var bits = value.bitPattern.bigEndian
        withUnsafeBytes(of: &bits) { data.append(contentsOf: $0) }
    }

    private func appendU16(_ data: inout Data, _ value: UInt16) {
        var bits = value.bigEndian
        withUnsafeBytes(of: &bits) { data.append(contentsOf: $0) }
    }
}
