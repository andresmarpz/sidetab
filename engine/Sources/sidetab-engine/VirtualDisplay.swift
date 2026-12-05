import Foundation
import CoreGraphics
import CGVirtualDisplayPrivate

/// A real (virtual) macOS display that macOS arranges like a plugged-in monitor.
/// Create, position and destroy it on the main queue; `waitForActive` polls and may sleep.
final class VirtualDisplay {
    let pixelWidth: Int
    let pixelHeight: Int
    let scale: Double
    let fps: Int
    private let dpi: Double

    private var display: CGVirtualDisplay?
    private var appliedSettings: CGVirtualDisplaySettings?
    private(set) var displayID: CGDirectDisplayID = 0

    /// Points, as macOS sees the display. With HiDPI the backing store is twice this.
    var pointWidth: Int { scale > 1 ? Int((Double(pixelWidth) / scale).rounded()) : pixelWidth }
    var pointHeight: Int { scale > 1 ? Int((Double(pixelHeight) / scale).rounded()) : pixelHeight }
    private var backingWidth: Int { scale > 1 ? pointWidth * 2 : pixelWidth }
    private var backingHeight: Int { scale > 1 ? pointHeight * 2 : pixelHeight }

    init(pixelWidth: Int, pixelHeight: Int, dpi: Double, scale: Double, fps: Int) {
        self.pixelWidth = pixelWidth
        self.pixelHeight = pixelHeight
        self.dpi = dpi > 1 ? dpi : 240
        self.scale = max(1, scale)
        self.fps = max(1, fps)
    }

    func create() -> Bool {
        let descriptor = CGVirtualDisplayDescriptor()
        descriptor.name = "Sidetab"
        descriptor.vendorID = 0x5354
        descriptor.productID = 0x7462
        descriptor.serialNum = 0x0001
        descriptor.queue = .main
        descriptor.sizeInMillimeters = CGSize(
            width: CGFloat(pixelWidth) / CGFloat(dpi) * 25.4,
            height: CGFloat(pixelHeight) / CGFloat(dpi) * 25.4
        )
        descriptor.maxPixelsWide = UInt32(backingWidth)
        descriptor.maxPixelsHigh = UInt32(backingHeight)

        guard let created = CGVirtualDisplay(descriptor: descriptor) else {
            log("virtual display: CGVirtualDisplay init returned nil")
            return false
        }
        guard let mode = CGVirtualDisplayMode(
            width: UInt32(pointWidth),
            height: UInt32(pointHeight),
            refreshRate: Double(fps)
        ) else {
            log("virtual display: could not create mode \(pointWidth)x\(pointHeight)@\(fps)")
            return false
        }
        let settings = CGVirtualDisplaySettings()
        settings.modes = [mode]
        settings.hiDPI = scale > 1 ? 1 : 0
        guard created.apply(settings) else {
            log("virtual display: applySettings failed")
            return false
        }
        display = created
        appliedSettings = settings
        displayID = created.displayID
        return displayID != 0
    }

    func waitForActive(timeout: TimeInterval) -> Bool {
        guard displayID != 0 else { return false }
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if CGDisplayIsActive(displayID) != 0 {
                let bounds = CGDisplayBounds(displayID)
                if bounds.width > 0, bounds.height > 0 {
                    return true
                }
            }
            Thread.sleep(forTimeInterval: 0.05)
        }
        var ids = [CGDirectDisplayID](repeating: 0, count: 32)
        var count: UInt32 = 0
        CGGetActiveDisplayList(UInt32(ids.count), &ids, &count)
        log("virtual display: not active after waiting (id \(displayID), active \(CGDisplayIsActive(displayID)), active displays \(Array(ids.prefix(Int(count)))))")
        return CGDisplayIsActive(displayID) != 0 && CGDisplayBounds(displayID).width > 0
    }

    func position(_ mode: String) {
        guard displayID != 0 else { return }
        let active = activeDisplays().filter { $0 != displayID }
        let mainBounds = CGDisplayBounds(CGMainDisplayID())
        var originX: Int32
        switch mode.lowercased() {
        case "left":
            let minX = active.map { CGDisplayBounds($0).minX }.min() ?? 0
            originX = Int32((minX - CGFloat(pointWidth)).rounded())
        case "right":
            let maxX = active.map { CGDisplayBounds($0).maxX }.max() ?? mainBounds.width
            originX = Int32(maxX.rounded())
        default:
            return
        }
        let originY = Int32(mainBounds.minY.rounded())
        var config: CGDisplayConfigRef?
        guard CGBeginDisplayConfiguration(&config) == .success else {
            log("virtual display: could not begin display configuration")
            return
        }
        CGConfigureDisplayOrigin(config, displayID, originX, originY)
        let result = CGCompleteDisplayConfiguration(config, .forSession)
        if result != .success {
            log("virtual display: could not place display (error \(result.rawValue))")
        }
    }

    func reapply() -> Bool {
        guard let display, let appliedSettings else { return false }
        return display.apply(appliedSettings)
    }

    func destroy() {
        display = nil
        appliedSettings = nil
        displayID = 0
    }

    private func activeDisplays() -> [CGDirectDisplayID] {
        var ids = [CGDirectDisplayID](repeating: 0, count: 32)
        var count: UInt32 = 0
        let result = CGGetActiveDisplayList(UInt32(ids.count), &ids, &count)
        guard result == .success else { return [] }
        return Array(ids.prefix(Int(count)))
    }
}
