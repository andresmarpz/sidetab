import Foundation
import CoreMedia
import CoreVideo
import VideoToolbox

/// Low-latency H.264 encoder. Output is Annex-B; keyframes start with SPS and PPS.
final class Encoder {
    var onSample: ((Data, Bool, UInt64) -> Void)?
    var onError: ((String) -> Void)?

    private let queue: DispatchQueue
    private let normalBitrate: Double
    private let highQualityBitrate: Double
    private var session: VTCompressionSession?
    private var refcon: UnsafeMutableRawPointer?
    private var invalidated = false
    private var bitrateRaised = false

    init?(width: Int, height: Int, fps: Int, bitrateMbps: Double, queue: DispatchQueue, highQualityBitrateMbps: Double? = nil) {
        self.queue = queue
        self.normalBitrate = bitrateMbps * 1_000_000
        self.highQualityBitrate = highQualityBitrateMbps.map { $0 * 1_000_000 }
            ?? min(max(bitrateMbps * 1_000_000 * 4, 60_000_000), 200_000_000)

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
            // Some Macs refuse the hardware requirement; retry without it.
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
            (kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_High_AutoLevel as Any),
            (kVTCompressionPropertyKey_AverageBitRate, NSNumber(value: bitrateMbps * 1_000_000)),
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
        VTCompressionSessionPrepareToEncodeFrames(session)
    }

    /// `highQuality` asks for a deliberately larger keyframe (used for the idle refresh).
    func encode(_ buffer: CVPixelBuffer, pts: CMTime, forceKeyframe: Bool, highQuality: Bool = false) {
        guard let session = session, !invalidated else { return }
        if bitrateRaised, !highQuality {
            VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: normalBitrate))
            bitrateRaised = false
        }
        if highQuality {
            VTSessionSetProperty(session, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: highQualityBitrate))
            bitrateRaised = true
        }
        let properties: CFDictionary? = forceKeyframe
            ? ([kVTEncodeFrameOptionKey_ForceKeyFrame: true] as CFDictionary)
            : nil
        let status = VTCompressionSessionEncodeFrame(
            session,
            imageBuffer: buffer,
            presentationTimeStamp: pts,
            duration: .invalid,
            frameProperties: properties,
            sourceFrameRefcon: nil,
            infoFlagsOut: nil
        )
        if status != noErr {
            let handler = onError
            queue.async { handler?("VTCompressionSessionEncodeFrame failed (\(status))") }
        }
    }

    func invalidate() {
        guard !invalidated else { return }
        invalidated = true
        if let session = session {
            self.session = nil
            VTCompressionSessionCompleteFrames(session, untilPresentationTimeStamp: .invalid)
            VTCompressionSessionInvalidate(session)
        }
        if let pointer = refcon {
            refcon = nil
            Unmanaged<Encoder>.fromOpaque(pointer).release()
        }
    }

    deinit {
        invalidate()
    }

    private static let outputCallback: VTCompressionOutputCallback = { refcon, _, status, _, sampleBuffer in
        guard status == noErr, let sampleBuffer, let refcon else { return }
        let encoder = Unmanaged<Encoder>.fromOpaque(refcon).takeUnretainedValue()
        encoder.handleOutput(sampleBuffer)
    }

    private func handleOutput(_ sampleBuffer: CMSampleBuffer) {
        let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[CFString: Any]]
        let notSync = attachments?.first?[kCMSampleAttachmentKey_NotSync] as? Bool ?? false
        let keyframe = !notSync
        guard let data = Encoder.annexB(sampleBuffer: sampleBuffer, keyframe: keyframe) else { return }
        var micros = CMTimeConvertScale(
            CMSampleBufferGetPresentationTimeStamp(sampleBuffer),
            timescale: 1_000_000,
            method: .roundHalfAwayFromZero
        ).value
        if micros < 0 { micros = 0 }
        let ptsMicros = UInt64(micros)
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
        if keyframe, let format = CMSampleBufferGetFormatDescription(sampleBuffer) {
            var count = 0
            for index in 0..<2 {
                var parameter: UnsafePointer<UInt8>?
                var size = 0
                let status = CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                    format,
                    parameterSetIndex: index,
                    parameterSetPointerOut: &parameter,
                    parameterSetSizeOut: &size,
                    parameterSetCountOut: &count,
                    nalUnitHeaderLengthOut: nil
                )
                if status == noErr, let parameter, size > 0 {
                    output.append(contentsOf: [0, 0, 0, 1])
                    output.append(parameter, count: size)
                }
            }
        }

        var offset = 0
        while offset + 4 <= bytes.count {
            let nalLength = Int(bytes[offset]) << 24 | Int(bytes[offset + 1]) << 16
                | Int(bytes[offset + 2]) << 8 | Int(bytes[offset + 3])
            offset += 4
            guard nalLength > 0, offset + nalLength <= bytes.count else { break }
            output.append(contentsOf: [0, 0, 0, 1])
            output.append(contentsOf: bytes[offset..<(offset + nalLength)])
            offset += nalLength
        }
        return output.isEmpty ? nil : output
    }
}
