import Foundation
import CoreGraphics
import ApplicationServices

/// Injects tablet input as real macOS events on the virtual display.
enum Input {
    static var isTrusted: Bool { AXIsProcessTrusted() }

    @discardableResult
    static func pointer(
        displayID: CGDirectDisplayID,
        phase: UInt8,
        x: Float,
        y: Float,
        isDown: Bool,
        lastPoint: CGPoint? = nil
    ) -> (isDown: Bool, lastPoint: CGPoint?) {
        guard isTrusted else { return (isDown, lastPoint) }
        guard let point = globalPoint(displayID: displayID, x: x, y: y) else {
            if phase == 2, isDown {
                releasePointer(at: lastPoint)
                return (false, lastPoint)
            }
            return (isDown, lastPoint)
        }
        var down = isDown
        let eventType: CGEventType
        switch phase {
        case 0:
            eventType = .leftMouseDown
            down = true
        case 1:
            eventType = isDown ? .leftMouseDragged : .mouseMoved
        case 2:
            eventType = .leftMouseUp
            down = false
        default:
            return (isDown, lastPoint)
        }
        let event = CGEvent(
            mouseEventSource: nil,
            mouseType: eventType,
            mouseCursorPosition: point,
            mouseButton: .left
        )
        event?.post(tap: .cghidEventTap)
        return (down, point)
    }

    static func releasePointer(at point: CGPoint?) {
        guard isTrusted else { return }
        let location = point ?? CGEvent(source: nil)?.location ?? .zero
        let event = CGEvent(
            mouseEventSource: nil,
            mouseType: .leftMouseUp,
            mouseCursorPosition: location,
            mouseButton: .left
        )
        event?.post(tap: .cghidEventTap)
    }

    static func rightClick(displayID: CGDirectDisplayID, x: Float, y: Float) {
        guard isTrusted else { return }
        guard let point = globalPoint(displayID: displayID, x: x, y: y) else { return }
        let down = CGEvent(
            mouseEventSource: nil,
            mouseType: .rightMouseDown,
            mouseCursorPosition: point,
            mouseButton: .right
        )
        let up = CGEvent(
            mouseEventSource: nil,
            mouseType: .rightMouseUp,
            mouseCursorPosition: point,
            mouseButton: .right
        )
        down?.post(tap: .cghidEventTap)
        up?.post(tap: .cghidEventTap)
    }

    static func scroll(displayID: CGDirectDisplayID, videoHeight: Int, dx: Float, dy: Float) {
        guard isTrusted, dx.isFinite, dy.isFinite else { return }
        let bounds = CGDisplayBounds(displayID)
        guard bounds.width > 0, bounds.height > 0, videoHeight > 0 else { return }
        let factor = Double(bounds.height) / Double(videoHeight)
        let vertical = clampToInt32((Double(dy) * factor).rounded())
        let horizontal = clampToInt32((Double(dx) * factor).rounded())
        let event = CGEvent(
            scrollWheelEvent2Source: nil,
            units: .pixel,
            wheelCount: 2,
            wheel1: vertical,
            wheel2: horizontal,
            wheel3: 0
        )
        if let event {
            let cursor = CGEvent(source: nil)?.location ?? CGPoint(x: bounds.midX, y: bounds.midY)
            if !bounds.contains(cursor) {
                event.location = CGPoint(x: bounds.midX, y: bounds.midY)
            }
            event.post(tap: .cghidEventTap)
        }
    }

    private static func globalPoint(displayID: CGDirectDisplayID, x: Float, y: Float) -> CGPoint? {
        guard x.isFinite, y.isFinite else { return nil }
        let bounds = CGDisplayBounds(displayID)
        guard bounds.width > 0, bounds.height > 0 else { return nil }
        let normalizedX = CGFloat(min(max(x, 0), 1))
        let normalizedY = CGFloat(min(max(y, 0), 1))
        let maxX = max(bounds.minX, bounds.maxX - 1)
        let maxY = max(bounds.minY, bounds.maxY - 1)
        return CGPoint(
            x: min(bounds.minX + normalizedX * bounds.width, maxX),
            y: min(bounds.minY + normalizedY * bounds.height, maxY)
        )
    }

    private static func clampToInt32(_ value: Double) -> Int32 {
        guard value.isFinite else { return 0 }
        return Int32(min(max(value, -1_000_000), 1_000_000))
    }
}
