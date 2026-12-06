import Foundation
import CoreGraphics
import CGVirtualDisplayPrivate

/// The size macOS reports for the virtual display right now.
struct DisplayModeInfo {
    /// Physical pixels per point: the configured `scale`, derived from the point size.
    let scale: Double
    let pointWidth: Int
    let pointHeight: Int
    let pixelWidth: Int
    let pixelHeight: Int
    let refreshRate: Double
}

/// A real (virtual) macOS display that macOS arranges like a plugged-in monitor.
/// Create, position and destroy it on the main queue; `waitForActive` polls and may sleep.
final class VirtualDisplay {
    /// Every size the user can pick for the display in System Settings -> Displays.
    static let presetScales: [Double] = [1.0, 1.25, 1.5, 2.0]

    let pixelWidth: Int
    let pixelHeight: Int
    let configuredScale: Double
    private let dpi: Double
    private let fps: Int
    private let serial: UInt32

    /// Called on the main queue when macOS reports a mode change for this display.
    var onModeChanged: (() -> Void)?

    private var display: CGVirtualDisplay?
    private var appliedSettings: CGVirtualDisplaySettings?
    private let idLock = NSLock()
    private var _displayID: CGDirectDisplayID = 0
    var displayID: CGDirectDisplayID {
        idLock.lock()
        let value = _displayID
        idLock.unlock()
        return value
    }

    private func setDisplayID(_ value: CGDirectDisplayID) {
        idLock.lock()
        _displayID = value
        idLock.unlock()
    }

    private static weak var live: VirtualDisplay?
    private static var callbackRegistered = false
    private static let reconfigurationCallback: CGDisplayReconfigurationCallBack = { id, flags, _ in
        guard let display = VirtualDisplay.live, id == display.displayID else { return }
        guard flags.contains(.setModeFlag), !flags.contains(.beginConfigurationFlag) else { return }
        DispatchQueue.main.async { display.onModeChanged?() }
    }

    static func destroyLiveOnMain() {
        live?.destroy()
    }

    init(pixelWidth: Int, pixelHeight: Int, dpi: Double, scale: Double, fps: Int, serial: UInt32 = 1) {
        self.pixelWidth = pixelWidth
        self.pixelHeight = pixelHeight
        self.dpi = dpi > 1 ? dpi : 240
        self.configuredScale = max(1, scale)
        self.fps = max(1, fps)
        self.serial = serial
    }

    func create() -> Bool {
        let points = pointSize(for: configuredScale)
        let backings = modeScales.map { backingSize(for: $0) } + [backingSize(for: configuredScale)]
        let maxWidth = backings.map(\.width).max() ?? points.width
        let maxHeight = backings.map(\.height).max() ?? points.height

        let descriptor = CGVirtualDisplayDescriptor()
        descriptor.name = "Sidetab"
        descriptor.vendorID = 0x5354
        descriptor.productID = 0x7462
        descriptor.serialNum = serial
        descriptor.queue = .main
        descriptor.sizeInMillimeters = CGSize(
            width: CGFloat(pixelWidth) / CGFloat(dpi) * 25.4,
            height: CGFloat(pixelHeight) / CGFloat(dpi) * 25.4
        )
        descriptor.maxPixelsWide = UInt32(maxWidth)
        descriptor.maxPixelsHigh = UInt32(maxHeight)

        guard let created = CGVirtualDisplay(descriptor: descriptor) else {
            log("virtual display: CGVirtualDisplay init returned nil")
            return false
        }
        let settings = CGVirtualDisplaySettings()
        settings.modes = modeScales.compactMap { scale in
            let size = pointSize(for: scale)
            return CGVirtualDisplayMode(
                width: UInt32(size.width),
                height: UInt32(size.height),
                refreshRate: Double(fps)
            )
        }
        guard !(settings.modes ?? []).isEmpty else {
            log("virtual display: no usable mode for \(points.width)x\(points.height)@\(fps)")
            return false
        }
        // macOS generates the 1x and 2x variants of each point size under this flag.
        settings.hiDPI = 1
        guard created.apply(settings) else {
            log("virtual display: applySettings failed")
            return false
        }
        display = created
        appliedSettings = settings
        setDisplayID(created.displayID)
        VirtualDisplay.live = self
        return displayID != 0
    }

    /// Selects the mode that matches `scale`, so the configured size is the current one
    /// whatever order macOS picked from the list. Call it on the main queue once active.
    func selectScale(_ scale: Double) {
        guard displayID != 0, let mode = mode(matching: scale) else { return }
        var config: CGDisplayConfigRef?
        guard CGBeginDisplayConfiguration(&config) == .success else {
            log("virtual display: could not begin display configuration")
            return
        }
        CGConfigureDisplayWithDisplayMode(config, displayID, mode, nil)
        let result = CGCompleteDisplayConfiguration(config, .forSession)
        if result != .success {
            log("virtual display: could not select \(mode.width)x\(mode.height) (error \(result.rawValue))")
        }
    }

    func currentMode() -> DisplayModeInfo? {
        guard displayID != 0, let mode = CGDisplayCopyDisplayMode(displayID), mode.width > 0 else { return nil }
        return DisplayModeInfo(
            scale: Double(pixelWidth) / Double(mode.width),
            pointWidth: mode.width,
            pointHeight: mode.height,
            pixelWidth: mode.pixelWidth,
            pixelHeight: mode.pixelHeight,
            refreshRate: mode.refreshRate
        )
    }

    func waitForActive(timeout: TimeInterval, isCancelled: () -> Bool = { false }) -> Bool {
        let id = displayID
        guard id != 0 else { return false }
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if isCancelled() { return false }
            if CGDisplayIsActive(id) != 0 {
                let bounds = CGDisplayBounds(id)
                if bounds.width > 0, bounds.height > 0 {
                    return true
                }
            }
            Thread.sleep(forTimeInterval: 0.05)
        }
        if isCancelled() { return false }
        var ids = [CGDirectDisplayID](repeating: 0, count: 32)
        var count: UInt32 = 0
        CGGetActiveDisplayList(UInt32(ids.count), &ids, &count)
        log("virtual display: not active after waiting (id \(id), active \(CGDisplayIsActive(id)), active displays \(Array(ids.prefix(Int(count)))))")
        return CGDisplayIsActive(id) != 0 && CGDisplayBounds(id).width > 0
    }

    func startWatchingMode() {
        guard displayID != 0 else { return }
        if !VirtualDisplay.callbackRegistered {
            CGDisplayRegisterReconfigurationCallback(VirtualDisplay.reconfigurationCallback, nil)
            VirtualDisplay.callbackRegistered = true
        }
        VirtualDisplay.live = self
    }

    func position(_ mode: String) {
        guard displayID != 0 else { return }
        let size = currentMode().map { (width: $0.pointWidth, height: $0.pointHeight) }
            ?? pointSize(for: configuredScale)
        let active = activeDisplays().filter { $0 != displayID }
        let mainBounds = CGDisplayBounds(CGMainDisplayID())
        var originX: Int32
        switch mode.lowercased() {
        case "left":
            let minX = active.map { CGDisplayBounds($0).minX }.min() ?? 0
            originX = Int32((minX - CGFloat(size.width)).rounded())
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
        onModeChanged = nil
        if VirtualDisplay.live === self {
            if VirtualDisplay.callbackRegistered {
                CGDisplayRemoveReconfigurationCallback(VirtualDisplay.reconfigurationCallback, nil)
                VirtualDisplay.callbackRegistered = false
            }
            VirtualDisplay.live = nil
        }
        display = nil
        appliedSettings = nil
        setDisplayID(0)
    }

    // MARK: - Mode math

    private var modeScales: [Double] {
        [configuredScale] + VirtualDisplay.presetScales.filter { abs($0 - configuredScale) > 0.001 }
    }

    private func pointSize(for scale: Double) -> (width: Int, height: Int) {
        let value = max(1, scale)
        return (
            Int((Double(pixelWidth) / value).rounded()),
            Int((Double(pixelHeight) / value).rounded())
        )
    }

    private func backingSize(for scale: Double) -> (width: Int, height: Int) {
        let points = pointSize(for: scale)
        return scale > 1 ? (points.width * 2, points.height * 2) : points
    }

    private func mode(matching scale: Double) -> CGDisplayMode? {
        let points = pointSize(for: scale)
        let backing = backingSize(for: scale)
        guard let all = CGDisplayCopyAllDisplayModes(
            displayID,
            [kCGDisplayShowDuplicateLowResolutionModes: kCFBooleanTrue] as CFDictionary
        ) as? [CGDisplayMode] else { return nil }
        let samePoints = all.filter { $0.width == points.width && $0.height == points.height }
        // Prefer the rate this display was created with, so a 120 Hz display does not come up at 60.
        let wanted = Double(fps)
        if let exact = samePoints.first(where: {
            $0.pixelWidth == backing.width && $0.pixelHeight == backing.height
                && abs($0.refreshRate - wanted) <= 1
        }) {
            return exact
        }
        if let rate = samePoints.first(where: { abs($0.refreshRate - wanted) <= 1 }) {
            return rate
        }
        if let exact = samePoints.first(where: {
            $0.pixelWidth == backing.width && $0.pixelHeight == backing.height
        }) {
            return exact
        }
        return samePoints.first
    }

    private func activeDisplays() -> [CGDirectDisplayID] {
        var ids = [CGDirectDisplayID](repeating: 0, count: 32)
        var count: UInt32 = 0
        let result = CGGetActiveDisplayList(UInt32(ids.count), &ids, &count)
        guard result == .success else { return [] }
        return Array(ids.prefix(Int(count)))
    }
}
