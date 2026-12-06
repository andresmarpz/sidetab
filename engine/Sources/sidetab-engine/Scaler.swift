import Foundation
import CoreVideo
import VideoToolbox

/// Scales one 420v frame into a pooled buffer at the rung size.
final class Scaler {
    let width: Int
    let height: Int

    private var session: VTPixelTransferSession?
    private var pool: CVPixelBufferPool?
    private var invalidated = false

    init?(width: Int, height: Int) {
        guard width > 1, height > 1 else { return nil }
        self.width = width
        self.height = height

        var created: VTPixelTransferSession?
        let status = VTPixelTransferSessionCreate(
            allocator: kCFAllocatorDefault,
            pixelTransferSessionOut: &created
        )
        guard status == noErr, let session = created else {
            log("scaler: VTPixelTransferSessionCreate failed (\(status))")
            return nil
        }
        VTSessionSetProperty(
            session,
            key: kVTPixelTransferPropertyKey_ScalingMode,
            value: kVTScalingMode_Normal
        )
        VTSessionSetProperty(
            session,
            key: kVTPixelTransferPropertyKey_DownsamplingMode,
            value: kVTDownsamplingMode_Average
        )
        VTSessionSetProperty(
            session,
            key: kVTPixelTransferPropertyKey_RealTime,
            value: kCFBooleanTrue
        )
        self.session = session

        guard let pool = Scaler.makePool(width: width, height: height) else {
            self.session = nil
            VTPixelTransferSessionInvalidate(session)
            return nil
        }
        self.pool = pool
    }

    func scale(_ source: CVPixelBuffer) -> CVPixelBuffer? {
        guard !invalidated, let session, let pool else { return nil }
        var output: CVPixelBuffer?
        guard CVPixelBufferPoolCreatePixelBuffer(kCFAllocatorDefault, pool, &output) == kCVReturnSuccess,
              let output else { return nil }
        guard VTPixelTransferSessionTransferImage(session, from: source, to: output) == noErr else {
            return nil
        }
        CVBufferPropagateAttachments(source, output)
        return output
    }

    func invalidate() {
        guard !invalidated else { return }
        invalidated = true
        if let session {
            self.session = nil
            VTPixelTransferSessionInvalidate(session)
        }
        pool = nil
    }

    deinit {
        invalidate()
    }

    private static func makePool(width: Int, height: Int) -> CVPixelBufferPool? {
        let bufferAttributes: [CFString: Any] = [
            kCVPixelBufferPixelFormatTypeKey: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange,
            kCVPixelBufferWidthKey: width,
            kCVPixelBufferHeightKey: height,
            kCVPixelBufferIOSurfacePropertiesKey: [:] as CFDictionary,
        ]
        let poolAttributes: [CFString: Any] = [
            kCVPixelBufferPoolMinimumBufferCountKey: 4,
        ]
        var pool: CVPixelBufferPool?
        let status = CVPixelBufferPoolCreate(
            kCFAllocatorDefault,
            poolAttributes as CFDictionary,
            bufferAttributes as CFDictionary,
            &pool
        )
        guard status == kCVReturnSuccess else {
            log("scaler: CVPixelBufferPoolCreate failed (\(status))")
            return nil
        }
        return pool
    }
}
