import Foundation
import CoreMedia
import CoreVideo
import VideoToolbox

/// Low-latency H.264 encoder. Output is Annex-B; keyframes start with SPS and PPS.
final class Encoder {
    var onSample: ((Data, Bool, UInt64) -> Void)?
    var onDrop: ((UInt64) -> Void)?
    var onError: ((String) -> Void)?

    private let queue: DispatchQueue
    private let frameDuration: CMTime
    private var normalBitrate: Int
    private var highQualityBitrate: Int
    private let highQualityRatio: Double
    private var session: VTCompressionSession?
    private var refcon: UnsafeMutableRawPointer?
    private var invalidated = false
    private var bitrateRaised = false
    private let bitrateLock = NSLock()

    private static let qpLogLock = NSLock()
    private static var loggedMaxQPUnsupported = false

    init?(
        width: Int,
        height: Int,
        fps: Int,
        bitrateMbps: Double,
        queue: DispatchQueue,
        highQualityBitrateMbps: Double? = nil,
        maxAllowedFrameQP: Int? = nil
    ) {
        self.queue = queue
        self.frameDuration = CMTime(value: 1, timescale: CMTimeScale(max(1, fps)))
        self.normalBitrate = max(1, Int((bitrateMbps * 1_000_000).rounded()))
        let highBits = highQualityBitrateMbps.map { $0 * 1_000_000 }
            ?? min(max(bitrateMbps * 1_000_000 * 4, 60_000_000), 200_000_000)
        self.highQualityBitrate = max(1, Int(highBits.rounded()))
        self.highQualityRatio = Double(self.highQualityBitrate) / Double(self.normalBitrate)

        let specification: [CFString: Any] = [
            kVTVideoEncoderSpecification_EnableLowLatencyRateControl: true,
            kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder: true,
        ]
        var created: VTCompressionSession?
        let pointer = Unmanaged.passRetained(self).toOpaque()
        var status = VTCompressionSessionCreate(
            allocator: kCFAllocatorDefault,
            width: Int32(width),
            height: Int32(height),
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: specification as CFDictionary,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: Encoder.outputCallback,
            refcon: pointer,
            compressionSessionOut: &created
        )
        if status != noErr {
            let relaxed: [CFString: Any] = [kVTVideoEncoderSpecification_EnableLowLatencyRateControl: true]
            status = VTCompressionSessionCreate(
                allocator: kCFAllocatorDefault,
                width: Int32(width),
                height: Int32(height),
                codecType: kCMVideoCodecType_H264,
                encoderSpecification: relaxed as CFDictionary,
                imageBufferAttributes: nil,
                compressedDataAllocator: nil,
                outputCallback: Encoder.outputCallback,
                refcon: pointer,
                compressionSessionOut: &created
            )
        }
        guard status == noErr, let session = created else {
            Unmanaged<Encoder>.fromOpaque(pointer).release()
            log("encoder: VTCompressionSessionCreate failed (\(status))")
            return nil
        }
        self.session = session
        self.refcon = pointer

        let properties: [(CFString, Any)] = [
            (kVTCompressionPropertyKey_RealTime, kCFBooleanTrue as Any),
            (kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse as Any),
            // Constrained High promises the decoder no B-frames, so it never buffers for reordering.
            // (The low-latency encoder is already one frame in, one out: it rejects
            // MaxFrameDelayCount, PrioritizeEncodingSpeedOverQuality and MaxH264SliceBytes with
            // kVTPropertyNotSupportedErr, so they are not set.)
            (kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_ConstrainedHigh_AutoLevel as Any),
            (kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: normalBitrate)),
            (kVTCompressionPropertyKey_ExpectedFrameRate, NSNumber(value: fps)),
            (kVTCompressionPropertyKey_MaxKeyFrameInterval, NSNumber(value: fps * 30)),
            (kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, NSNumber(value: 30)),
        ]
        for (key, value) in properties {
            let result = VTSessionSetProperty(session, key: key, value: value as CFTypeRef)
            if result != noErr {
                log("encoder: property \(key) not accepted (\(result))")
            }
        }
        if let maxAllowedFrameQP {
            let result = VTSessionSetProperty(
                session,
                key: kVTCompressionPropertyKey_MaxAllowedFrameQP,
                value: NSNumber(value: maxAllowedFrameQP)
            )
            if result != noErr {
                Encoder.logMaxQPUnsupportedOnce(status: result)
            }
        }
        VTCompressionSessionPrepareToEncodeFrames(session)
    }

    private static func logMaxQPUnsupportedOnce(status: OSStatus) {
        qpLogLock.lock()
        let shouldLog = !loggedMaxQPUnsupported
        loggedMaxQPUnsupported = true
        qpLogLock.unlock()
        if shouldLog {
            log("encoder: kVTCompressionPropertyKey_MaxAllowedFrameQP not supported (\(status))")
        }
    }

    /// Clamp a requested target and keep the session's high-quality ratio (`docs/specs/05-link-budget.md` §5.4).
    static func targetBitrates(normalBps: Int, highRatio: Double) -> (normal: Int, high: Int) {
        let normal = max(1, min(normalBps, 200_000_000))
        let high = max(1, min(Int((Double(normal) * highRatio).rounded()), 200_000_000))
        return (normal, high)
    }

    /// Changes the live session's target without a keyframe. Called on the session queue.
    func setTargetBitrate(_ bps: Int) {
        let plan = Encoder.targetBitrates(normalBps: bps, highRatio: highQualityRatio)
        bitrateLock.lock()
        normalBitrate = plan.normal
        highQualityBitrate = plan.high
        bitrateRaised = false
        bitrateLock.unlock()
        guard let session, !invalidated else { return }
        VTSessionSetProperty(
            session,
            key: kVTCompressionPropertyKey_AverageBitRate,
            value: NSNumber(value: plan.normal)
        )
        let bytesPerSecond = max(1, Int(Double(plan.normal) / 8 * 1.5))
        VTSessionSetProperty(
            session,
            key: kVTCompressionPropertyKey_DataRateLimits,
            value: [NSNumber(value: bytesPerSecond), NSNumber(value: 1)] as CFArray
        )
    }

    static func ptsMicros(from pts: CMTime) -> UInt64 {
        var micros = CMTimeConvertScale(
            pts,
            timescale: 1_000_000,
            method: .roundHalfAwayFromZero
        ).value
        if micros < 0 { micros = 0 }
        return UInt64(micros)
    }

    func encode(_ buffer: CVPixelBuffer, pts: CMTime, forceKeyframe: Bool, highQuality: Bool = false) {
        let ptsMicros = Encoder.ptsMicros(from: pts)
        guard let session = session, !invalidated else {
            let drop = onDrop
            queue.async { drop?(ptsMicros) }
            return
        }
        var lowerBitrate: Int?
        var raisedBitrate: Int?
        bitrateLock.lock()
        if bitrateRaised, !highQuality {
            bitrateRaised = false
            lowerBitrate = normalBitrate
        }
        if highQuality {
            bitrateRaised = true
            raisedBitrate = highQualityBitrate
        }
        bitrateLock.unlock()
        if let lowerBitrate {
            VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: lowerBitrate))
        }
        if let raisedBitrate {
            VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: raisedBitrate))
        }
        let properties: CFDictionary? = forceKeyframe
            ? ([kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary)
            : nil
        let frameRefcon = UnsafeMutableRawPointer(bitPattern: UInt(truncatingIfNeeded: ptsMicros))
        let status = VTCompressionSessionEncodeFrame(
            session,
            imageBuffer: buffer,
            presentationTimeStamp: pts,
            duration: frameDuration,
            frameProperties: properties,
            sourceFrameRefcon: frameRefcon,
            infoFlagsOut: nil
        )
        if status != noErr {
            let drop = onDrop
            let handler = onError
            queue.async {
                drop?(ptsMicros)
                handler?("VTCompressionSessionEncodeFrame failed (\(status))")
            }
        }
    }

    func invalidate() {
        guard !invalidated else { return }
        invalidated = true
        if let session = session {
            self.session = nil
            VTCompressionSessionInvalidate(session)
        }
        onSample = nil
        onDrop = nil
        onError = nil
        if let pointer = refcon {
            refcon = nil
            Unmanaged<Encoder>.fromOpaque(pointer).release()
        }
    }

    deinit {
        invalidate()
    }

    private static let outputCallback: VTCompressionOutputCallback = { refcon, sourceFrameRefcon, status, infoFlags, sampleBuffer in
        guard let refcon else { return }
        let encoder = Unmanaged<Encoder>.fromOpaque(refcon).takeUnretainedValue()
        let inputPts = UInt64(UInt(bitPattern: sourceFrameRefcon))
        guard status == noErr, !infoFlags.contains(.frameDropped), let sampleBuffer else {
            encoder.handleDrop(ptsMicros: inputPts)
            return
        }
        encoder.handleOutput(sampleBuffer, fallbackPts: inputPts)
    }

    private func handleDrop(ptsMicros: UInt64) {
        let drop = onDrop
        queue.async { drop?(ptsMicros) }
    }

    private func handleOutput(_ sampleBuffer: CMSampleBuffer, fallbackPts: UInt64) {
        let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[CFString: Any]]
        let notSync = attachments?.first?[kCMSampleAttachmentKey_NotSync] as? Bool ?? false
        let keyframe = !notSync
        guard let data = Encoder.annexB(sampleBuffer: sampleBuffer, keyframe: keyframe) else {
            handleDrop(ptsMicros: fallbackPts)
            return
        }
        let samplePts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer)
        let ptsMicros = samplePts.isValid ? Encoder.ptsMicros(from: samplePts) : fallbackPts
        let handler = onSample
        queue.async { handler?(data, keyframe, ptsMicros) }
    }

    private static func annexB(sampleBuffer: CMSampleBuffer, keyframe: Bool) -> Data? {
        guard let blockBuffer = CMSampleBufferGetDataBuffer(sampleBuffer) else { return nil }
        let length = CMBlockBufferGetDataLength(blockBuffer)
        guard length > 0 else { return nil }
        var bytes = [UInt8](repeating: 0, count: length)
        let copyStatus = bytes.withUnsafeMutableBytes { buffer -> OSStatus in
            guard let base = buffer.baseAddress else { return -1 }
            return CMBlockBufferCopyDataBytes(blockBuffer, atOffset: 0, dataLength: length, destination: base)
        }
        guard copyStatus == kCMBlockBufferNoErr else { return nil }

        var output = Data(capacity: length + 128)
        var nalHeaderLength: Int32 = 4
        if let format = CMSampleBufferGetFormatDescription(sampleBuffer) {
            var count = 0
            let infoStatus = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                format,
                parameterSetIndex: 0,
                parameterSetPointerOut: nil,
                parameterSetSizeOut: nil,
                parameterSetCountOut: &count,
                nalUnitHeaderLengthOut: &nalHeaderLength
            )
            if keyframe, infoStatus == noErr, count > 0 {
                for index in 0..<count {
                    var parameter: UnsafePointer<UInt8>?
                    var size = 0
                    let status = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                        format,
                        parameterSetIndex: index,
                        parameterSetPointerOut: &parameter,
                        parameterSetSizeOut: &size,
                        parameterSetCountOut: nil,
                        nalUnitHeaderLengthOut: nil
                    )
                    if status == noErr, let parameter, size > 0 {
                        output.append(contentsOf: [0, 0, 0, 1])
                        output.append(parameter, count: size)
                    }
                }
            }
        }

        let headerSize = max(1, min(Int(nalHeaderLength), 4))
        var offset = 0
        var wroteVideoNal = false
        while offset + headerSize <= bytes.count {
            var nalLength = 0
            for byteIndex in 0..<headerSize {
                nalLength = (nalLength << 8) | Int(bytes[offset + byteIndex])
            }
            offset += headerSize
            guard nalLength > 0, offset + nalLength <= bytes.count else { break }
            output.append(contentsOf: [0, 0, 0, 1])
            output.append(contentsOf: bytes[offset..<(offset + nalLength)])
            offset += nalLength
            wroteVideoNal = true
        }
        return wroteVideoNal ? output : nil
    }
}
