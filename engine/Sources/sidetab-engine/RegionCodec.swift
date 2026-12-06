import Foundation
import Compression
import CZstd

/// The lossless region wire format (`docs/specs/01-lossless-regions.md` §3.1) and its codecs.
/// Pure functions only; the session and the vector check call them.
enum RegionCodec: UInt8 {
    case raw = 0
    case zstd = 1
    case lz4 = 2

    var name: String {
        switch self {
        case .raw: return "raw"
        case .zstd: return "zstd"
        case .lz4: return "lz4"
        }
    }

    static func named(_ name: String) -> RegionCodec? {
        switch name {
        case "raw": return .raw
        case "zstd": return .zstd
        case "lz4": return .lz4
        default: return nil
        }
    }

    /// The first entry of the tablet's list that the host implements.
    static func choose(from codecs: [String]) -> RegionCodec? {
        for name in codecs {
            if let codec = RegionCodec.named(name) { return codec }
        }
        return nil
    }
}

struct RegionRect: Equatable {
    let x: Int
    let y: Int
    let width: Int
    let height: Int

    init(_ x: Int, _ y: Int, _ width: Int, _ height: Int) {
        self.x = x
        self.y = y
        self.width = width
        self.height = height
    }

    init<Rect: PixelGeometry>(_ rect: Rect) {
        self.init(rect.x, rect.y, rect.width, rect.height)
    }

    var pixelBytes: Int { width * height * 3 }
}

struct RegionChunk: Equatable {
    let rawLen: Int
    let comp: Data
}

struct ParsedRegion {
    let ptsMicros: UInt64
    let flags: UInt8
    let codec: RegionCodec
    let copies: [RegionCopy]
    let rects: [RegionRect]
    let chunks: [RegionChunk]
    let rawBytes: Int

    var hasCopies: Bool { flags & 0x02 != 0 }
    var isRefresh: Bool { flags & 0x01 != 0 }
    var compBytes: Int { chunks.reduce(0) { $0 + $1.comp.count } }
}

enum RegionCodecError: Error {
    case compressFailed
    case decompressFailed
}

enum RegionWire {
    static let blockSize = 64
    /// Hosts cut chunks at 256 KiB raw bytes; receivers accept up to 1 MiB.
    static let hostChunkRawBytes = 262_144
    static let maxChunkRawBytes = 1_048_576
    static let maxRects = 2048
    static let maxCopies = 64
    static let maxChunks = 64

    // MARK: - Encoding

    static func encode(
        ptsMicros: UInt64,
        flags: UInt8,
        codec: RegionCodec,
        copies: [RegionCopy] = [],
        rects: [RegionRect],
        rgb: UnsafeRawBufferPointer,
        chunkRawBytes: Int = hostChunkRawBytes
    ) throws -> Data {
        let chunks = try compress(rgb, codec: codec, chunkRawBytes: chunkRawBytes)
        return payload(
            ptsMicros: ptsMicros,
            flags: flags,
            codec: codec,
            copies: copies,
            rects: rects,
            chunks: chunks
        )
    }

    /// Splits the raw RGB stream exactly as the reference generator does: host-sized chunks and a
    /// shorter last one. A copy-only message has no pixels at all and therefore no chunks.
    static func chunkBounds(rawBytes: Int, chunkRawBytes: Int) -> [(offset: Int, length: Int)] {
        guard rawBytes > 0 else { return [(0, 0)] }
        let size = max(1, min(chunkRawBytes, maxChunkRawBytes))
        var bounds: [(offset: Int, length: Int)] = []
        var offset = 0
        while offset < rawBytes {
            let length = min(size, rawBytes - offset)
            bounds.append((offset, length))
            offset += length
        }
        return bounds
    }

    static func compress(
        _ rgb: UnsafeRawBufferPointer,
        codec: RegionCodec,
        chunkRawBytes: Int = hostChunkRawBytes
    ) throws -> [RegionChunk] {
        guard rgb.count > 0 else { return [] }
        var chunks: [RegionChunk] = []
        for bound in chunkBounds(rawBytes: rgb.count, chunkRawBytes: chunkRawBytes) {
            let slice = UnsafeRawBufferPointer(rebasing: rgb[bound.offset..<(bound.offset + bound.length)])
            chunks.append(RegionChunk(rawLen: bound.length, comp: try compressChunk(slice, codec: codec)))
        }
        return chunks
    }

    private static func compressChunk(_ raw: UnsafeRawBufferPointer, codec: RegionCodec) throws -> Data {
        switch codec {
        case .raw:
            guard let base = raw.baseAddress else { return Data() }
            return Data(bytes: base, count: raw.count)
        case .zstd:
            let bound = Int(ZSTD_compressBound(raw.count))
            guard bound > 0 else { return Data() }
            var output = Data(count: bound)
            let written: Int = output.withUnsafeMutableBytes { dst in
                let result = ZSTD_compress(dst.baseAddress, bound, raw.baseAddress, raw.count, 1)
                return ZSTD_isError(result) != 0 ? -1 : result
            }
            guard written >= 0 else { throw RegionCodecError.compressFailed }
            return output.prefix(written)
        case .lz4:
            guard raw.count > 0 else { return Data() }
            let bound = raw.count + raw.count / 255 + 16
            var output = Data(count: bound)
            let written: Int = output.withUnsafeMutableBytes { dst in
                compression_encode_buffer(
                    dst.baseAddress!.assumingMemoryBound(to: UInt8.self),
                    bound,
                    raw.baseAddress!.assumingMemoryBound(to: UInt8.self),
                    raw.count,
                    nil,
                    COMPRESSION_LZ4_RAW
                )
            }
            guard written > 0 else { throw RegionCodecError.compressFailed }
            return output.prefix(written)
        }
    }

    static func payload(
        ptsMicros: UInt64,
        flags: UInt8,
        codec: RegionCodec,
        copies: [RegionCopy] = [],
        rects: [RegionRect],
        chunks: [RegionChunk]
    ) -> Data {
        let copyHeader = flags & 0x02 != 0 ? 2 + 12 * copies.count : 0
        var data = Data(
            capacity: 12 + copyHeader + 8 * rects.count + 2 + 8 * chunks.count
                + chunks.reduce(0) { $0 + $1.comp.count }
        )
        append(&data, ptsMicros)
        data.append(flags)
        data.append(codec.rawValue)
        if flags & 0x02 != 0 {
            append(&data, UInt16(copies.count))
            for copy in copies {
                append(&data, UInt16(copy.sx))
                append(&data, UInt16(copy.sy))
                append(&data, UInt16(copy.dx))
                append(&data, UInt16(copy.dy))
                append(&data, UInt16(copy.w))
                append(&data, UInt16(copy.h))
            }
        }
        append(&data, UInt16(rects.count))
        for rect in rects {
            append(&data, UInt16(rect.x))
            append(&data, UInt16(rect.y))
            append(&data, UInt16(rect.width))
            append(&data, UInt16(rect.height))
        }
        append(&data, UInt16(chunks.count))
        for chunk in chunks {
            append(&data, UInt32(chunk.rawLen))
            append(&data, UInt32(chunk.comp.count))
        }
        for chunk in chunks {
            data.append(chunk.comp)
        }
        return data
    }

    // MARK: - Parsing

    /// Validates every rule of §3.1 and, when the copy layout is negotiated, §4. nil means the
    /// message must be rejected.
    static func parse(
        payload: Data,
        canvasW: Int,
        canvasH: Int,
        maxRawBytes: Int,
        copyEnabled: Bool = false
    ) -> ParsedRegion? {
        let bytes = [UInt8](payload)
        guard canvasW > 0, canvasH > 0, bytes.count >= 12 else { return nil }

        var offset = 0
        func u8() -> UInt8? {
            guard offset < bytes.count else { return nil }
            let value = bytes[offset]
            offset += 1
            return value
        }
        func u16() -> UInt16? {
            guard offset + 2 <= bytes.count else { return nil }
            let value = UInt16(bytes[offset]) << 8 | UInt16(bytes[offset + 1])
            offset += 2
            return value
        }
        func u32() -> UInt32? {
            guard offset + 4 <= bytes.count else { return nil }
            let value = UInt32(bytes[offset]) << 24 | UInt32(bytes[offset + 1]) << 16
                | UInt32(bytes[offset + 2]) << 8 | UInt32(bytes[offset + 3])
            offset += 4
            return value
        }
        func u64() -> UInt64? {
            guard offset + 8 <= bytes.count else { return nil }
            var value: UInt64 = 0
            for index in 0..<8 { value = value << 8 | UInt64(bytes[offset + index]) }
            offset += 8
            return value
        }

        guard let pts = u64(), let flags = u8(), let rawCodec = u8(),
              let codec = RegionCodec(rawValue: rawCodec) else { return nil }
        let hasCopies = flags & 0x02 != 0
        // A receiver that did not negotiate copy cannot read this layout, and a refresh never
        // carries copies (§4.1, §4.2).
        if hasCopies, !copyEnabled || flags & 0x01 != 0 { return nil }

        var copies: [RegionCopy] = []
        if hasCopies {
            guard let rawCopyCount = u16(), rawCopyCount >= 1, rawCopyCount <= maxCopies else { return nil }
            copies.reserveCapacity(Int(rawCopyCount))
            for _ in 0..<Int(rawCopyCount) {
                guard let sx = u16(), let sy = u16(), let dx = u16(), let dy = u16(),
                      let width = u16(), let height = u16() else { return nil }
                copies.append(RegionCopy(
                    sx: Int(sx), sy: Int(sy), dx: Int(dx), dy: Int(dy), w: Int(width), h: Int(height)
                ))
            }
            guard validateCopies(copies, canvasW: canvasW, canvasH: canvasH) else { return nil }
        }

        guard let rawRectCount = u16() else { return nil }
        let rectCount = Int(rawRectCount)
        guard rectCount <= maxRects else { return nil }
        if !hasCopies, rectCount < 1 { return nil }

        var rects: [RegionRect] = []
        rects.reserveCapacity(rectCount)
        for _ in 0..<rectCount {
            guard let x = u16(), let y = u16(), let width = u16(), let height = u16() else { return nil }
            rects.append(RegionRect(Int(x), Int(y), Int(width), Int(height)))
        }

        guard let rawChunkCount = u16() else { return nil }
        let chunkCount = Int(rawChunkCount)
        if rectCount == 0 {
            // A copy-only message has no pixels at all.
            guard hasCopies, chunkCount == 0 else { return nil }
        } else {
            guard chunkCount >= 1, chunkCount <= maxChunks else { return nil }
        }

        var headers: [(rawLen: Int, compLen: Int)] = []
        headers.reserveCapacity(chunkCount)
        for _ in 0..<chunkCount {
            guard let rawLen = u32(), let compLen = u32() else { return nil }
            guard rawLen <= UInt32(maxChunkRawBytes) else { return nil }
            headers.append((Int(rawLen), Int(compLen)))
        }

        let dataOffset = offset
        let dataLength = bytes.count - dataOffset
        let compTotal = headers.reduce(0) { $0 + $1.compLen }
        guard compTotal == dataLength else { return nil }

        var chunks: [RegionChunk] = []
        chunks.reserveCapacity(chunkCount)
        var cursor = dataOffset
        for header in headers {
            guard cursor + header.compLen <= bytes.count else { return nil }
            if codec == .raw, header.compLen != header.rawLen { return nil }
            chunks.append(RegionChunk(rawLen: header.rawLen, comp: Data(bytes[cursor..<(cursor + header.compLen)])))
            cursor += header.compLen
        }

        // Fine rects are a property of the negotiation, not of this message: a REGION with pixels
        // only keeps them too.
        guard validateRects(rects, canvasW: canvasW, canvasH: canvasH, fine: copyEnabled) else { return nil }

        let pixelBytes = rects.reduce(Int64(0)) { $0 + Int64($1.pixelBytes) }
        let rawTotal = chunks.reduce(Int64(0)) { $0 + Int64($1.rawLen) }
        guard rawTotal == pixelBytes else { return nil }
        guard rawTotal <= Int64(maxRawBytes) else { return nil }

        return ParsedRegion(
            ptsMicros: pts,
            flags: flags,
            codec: codec,
            copies: copies,
            rects: rects,
            chunks: chunks,
            rawBytes: Int(rawTotal)
        )
    }

    /// Every copy stays inside the canvas and destinations do not overlap (§4.2).
    static func validateCopies(_ copies: [RegionCopy], canvasW: Int, canvasH: Int) -> Bool {
        for copy in copies {
            guard copy.w >= 1, copy.h >= 1, copy.sx >= 0, copy.sy >= 0, copy.dx >= 0, copy.dy >= 0 else {
                return false
            }
            guard copy.sx + copy.w <= canvasW, copy.sy + copy.h <= canvasH,
                  copy.dx + copy.w <= canvasW, copy.dy + copy.h <= canvasH else { return false }
        }
        for index in 0..<copies.count {
            for other in (index + 1)..<copies.count {
                let lhs = copies[index]
                let rhs = copies[other]
                if lhs.dx < rhs.dx + rhs.w, rhs.dx < lhs.dx + lhs.w,
                   lhs.dy < rhs.dy + rhs.h, rhs.dy < lhs.dy + lhs.h {
                    return false
                }
            }
        }
        return true
    }

    static func validateRects(_ rects: [RegionRect], canvasW: Int, canvasH: Int, fine: Bool = false) -> Bool {
        let blocksX = (canvasW + blockSize - 1) / blockSize
        let blocksY = (canvasH + blockSize - 1) / blockSize
        guard blocksX > 0, blocksY > 0 else { return false }
        if fine {
            // y and h are free; overlap is checked per (row, block column) segment (§4.3).
            var occupied = [UInt64](repeating: 0, count: (canvasH * blocksX + 63) / 64)
            for rect in rects {
                guard rect.x >= 0, rect.y >= 0, rect.width >= 1, rect.height >= 1,
                      rect.x % blockSize == 0,
                      rect.x + rect.width <= canvasW, rect.y + rect.height <= canvasH else { return false }
                if rect.x + rect.width != canvasW, rect.width % blockSize != 0 { return false }
                let c0 = rect.x / blockSize
                let c1 = (rect.x + rect.width + blockSize - 1) / blockSize
                for row in rect.y..<(rect.y + rect.height) {
                    for col in c0..<c1 {
                        let index = row * blocksX + col
                        let bit = UInt64(1) << UInt64(index & 63)
                        if occupied[index >> 6] & bit != 0 { return false }
                        occupied[index >> 6] |= bit
                    }
                }
            }
            return true
        }
        let blockCount = blocksX * blocksY
        var occupied = [UInt64](repeating: 0, count: (blockCount + 63) / 64)
        for rect in rects {
            guard rect.x >= 0, rect.y >= 0, rect.width >= 1, rect.height >= 1 else { return false }
            guard rect.x % blockSize == 0, rect.y % blockSize == 0 else { return false }
            guard rect.x + rect.width <= canvasW, rect.y + rect.height <= canvasH else { return false }
            if rect.x + rect.width != canvasW, rect.width % blockSize != 0 { return false }
            if rect.y + rect.height != canvasH, rect.height % blockSize != 0 { return false }
            let c0 = rect.x / blockSize
            let r0 = rect.y / blockSize
            let c1 = (rect.x + rect.width + blockSize - 1) / blockSize
            let r1 = (rect.y + rect.height + blockSize - 1) / blockSize
            for row in r0..<r1 {
                for col in c0..<c1 {
                    let index = row * blocksX + col
                    let bit = UInt64(1) << UInt64(index & 63)
                    if occupied[index >> 6] & bit != 0 { return false }
                    occupied[index >> 6] |= bit
                }
            }
        }
        return true
    }

    // MARK: - Decoding

    static func decode(_ region: ParsedRegion) -> Data? {
        var rgb = Data(capacity: region.rawBytes)
        for chunk in region.chunks {
            guard let decoded = decodeChunk(chunk, codec: region.codec) else { return nil }
            rgb.append(decoded)
        }
        return rgb
    }

    static func decodeChunk(_ chunk: RegionChunk, codec: RegionCodec) -> Data? {
        switch codec {
        case .raw:
            return chunk.comp.count == chunk.rawLen ? chunk.comp : nil
        case .zstd:
            guard chunk.rawLen >= 0 else { return nil }
            var output = Data(count: chunk.rawLen)
            let written: Int = output.withUnsafeMutableBytes { dst in
                guard chunk.comp.count > 0 else { return chunk.rawLen == 0 ? 0 : -1 }
                let result = chunk.comp.withUnsafeBytes { src in
                    ZSTD_decompress(dst.baseAddress, chunk.rawLen, src.baseAddress, chunk.comp.count)
                }
                return ZSTD_isError(result) != 0 ? -1 : result
            }
            return written == chunk.rawLen ? output : nil
        case .lz4:
            guard chunk.comp.count > 0 else { return chunk.rawLen == 0 ? Data() : nil }
            var output = Data(count: chunk.rawLen)
            let written: Int = output.withUnsafeMutableBytes { dst in
                chunk.comp.withUnsafeBytes { src in
                    Int(compression_decode_buffer(
                        dst.baseAddress!.assumingMemoryBound(to: UInt8.self),
                        chunk.rawLen,
                        src.baseAddress!.assumingMemoryBound(to: UInt8.self),
                        chunk.comp.count,
                        nil,
                        COMPRESSION_LZ4_RAW
                    ))
                }
            }
            return written == chunk.rawLen ? output : nil
        }
    }

    // MARK: - Test pixels

    /// The shared vector pattern, in canvas pixel coordinates.
    static func patternRGB(width: Int, height: Int, rects: [RegionRect]) -> [UInt8] {
        var rgb = [UInt8]()
        rgb.reserveCapacity(rects.reduce(0) { $0 + $1.pixelBytes })
        for rect in rects {
            for y in rect.y..<(rect.y + rect.height) {
                for x in rect.x..<(rect.x + rect.width) {
                    rgb.append(UInt8((7 * x + 3 * y) & 255))
                    rgb.append(UInt8((x ^ y) & 255))
                    rgb.append(UInt8((x * y + 11) & 255))
                }
            }
        }
        return rgb
    }

    /// The `patternNext` pixels of the copy vectors (`docs/test-vectors/regions-v1.json`).
    static func patternNextRGB(width: Int, height: Int, rects: [RegionRect]) -> [UInt8] {
        var rgb = [UInt8]()
        rgb.reserveCapacity(rects.reduce(0) { $0 + $1.pixelBytes })
        for rect in rects {
            for y in rect.y..<(rect.y + rect.height) {
                for x in rect.x..<(rect.x + rect.width) {
                    rgb.append(UInt8((5 * x + 11 * y) & 255))
                    rgb.append(UInt8((x + 3 * y) & 255))
                    rgb.append(UInt8(((7 * x) ^ y) & 255))
                }
            }
        }
        return rgb
    }

    /// Packs BGRA pixels as RGB24, row-major, for the GPU self-test's CPU reference.
    static func rgbFromBGRA(_ base: UnsafeRawPointer, bytesPerRow: Int, rect: RegionRect) -> [UInt8] {
        var rgb = [UInt8]()
        rgb.reserveCapacity(rect.pixelBytes)
        for row in 0..<rect.height {
            let pixels = base.advanced(by: (rect.y + row) * bytesPerRow + rect.x * 4)
                .assumingMemoryBound(to: UInt8.self)
            for col in 0..<rect.width {
                let index = col * 4
                rgb.append(pixels[index + 2])
                rgb.append(pixels[index + 1])
                rgb.append(pixels[index])
            }
        }
        return rgb
    }
}

private func append<T: FixedWidthInteger>(_ data: inout Data, _ value: T) {
    var big = value.bigEndian
    withUnsafeBytes(of: &big) { data.append(contentsOf: $0) }
}
