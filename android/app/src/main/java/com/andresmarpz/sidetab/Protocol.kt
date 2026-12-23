package com.andresmarpz.sidetab

import java.nio.ByteBuffer
import java.nio.ByteOrder

/** Wire protocol per docs/protocol.md and docs/pairing.md: u8 type, u32 big-endian length, payload. */
object Protocol {
    const val VERSION = 3

    const val HELLO = 0x01
    const val POINTER = 0x02
    const val SCROLL = 0x03
    const val RIGHT_CLICK = 0x04
    const val KEYFRAME_REQUEST = 0x05
    const val PING = 0x06
    const val PONG = 0x07
    const val ACTIVATE = 0x08
    const val PRESENTED = 0x09
    const val PRESENTED_ACK = 0x0A
    const val READY = 0x0B

    const val CLIENT_HELLO = 0x10
    const val PAIR_REQUEST = 0x11
    const val PAIR_CONFIRM = 0x12

    const val CONFIG = 0x81
    const val FRAME = 0x82
    const val TILE = 0x83
    const val STILL = 0x84
    const val DIRTY = 0x85
    const val HOST_PONG = 0x86
    const val BYE = 0x87
    const val HOST_PING = 0x88
    const val DEACTIVATED = 0x89
    const val TELEMETRY = 0x8A
    const val CURSOR_SHAPE = 0x8B
    const val CURSOR_POS = 0x8C
    const val SCALED_FRAME = 0x8D
    const val REGION = 0x8E
    const val HOST_HELLO = 0x90
    const val PAIR_RESULT = 0x91
    const val HOST_CONFIRM = 0x92

    /** KEYFRAME_REQUEST target bits: the native stream, the scaled stream and the region layer. */
    const val KEYFRAME_TARGET_NATIVE = 0x01
    const val KEYFRAME_TARGET_SCALED = 0x02
    const val KEYFRAME_TARGET_REGIONS = 0x04

    const val PRESENTED_FLAG_INCOMPLETE = 0x01
    const val PRESENTED_FLAG_KEYFRAME = 0x02
    const val PRESENTED_FLAG_CLOCK_SYNC = 0x04
    const val PRESENTED_FLAG_LATE = 0x08
    const val PRESENTED_FLAG_CURSOR = 0x10
    const val PRESENTED_FLAG_SCALED = 0x20
    const val PRESENTED_FLAG_REGION = 0x40
    const val PRESENTED_FLAG_FRONT = 0x80

    const val PHASE_DOWN = 0
    const val PHASE_MOVE = 1
    const val PHASE_UP = 2

    /** Side of the block grid that STILL rectangles and DIRTY rectangles are aligned to. */
    const val BLOCK = 64

    const val FRAME_HEADER = 9
    const val TILE_HEADER = 11
    const val SCALED_HEADER = 14

    /** SCALED_FRAME flag bits: the access unit is a keyframe, or primes the decoder unseen. */
    const val SCALED_FLAG_KEY = 1
    const val SCALED_FLAG_PRIME = 2

    private const val STILL_HEADER = 17
    private const val DIRTY_HEADER = 10
    private const val DIRTY_RECT = 8
    private const val STILL_FORMAT_PNG = 1

    /** REGION header, then rectangles, then the chunk table and the chunk bytes (§3.1). */
    private const val REGION_HEADER = 12
    private const val REGION_RECT = 8
    private const val REGION_CHUNK = 8
    private const val REGION_COPY = 12
    private const val REGION_MAX_RECTS = 2048
    private const val REGION_MAX_CHUNKS = 64
    private const val REGION_MAX_COPIES = 64
    private const val REGION_MAX_CHUNK_RAW = 1_048_576

    const val REGION_CODEC_RAW = 0
    const val REGION_CODEC_ZSTD = 1
    const val REGION_CODEC_LZ4 = 2

    /** REGION `flags` bit 0: the message carries every block of the canvas. */
    const val REGION_FLAG_REFRESH = 0x01

    /** REGION `flags` bit 1: the copy table follows the header (docs/specs/04-region-copy.md §4.1). */
    const val REGION_FLAG_COPIES = 0x02

    /** REGION `flags` bits 2-7: zero, and rejected once the copy layout is negotiated. */
    private const val REGION_UNKNOWN_FLAGS = 0xFC

    /** The HELLO `regions.copy` feature version this tablet implements. */
    const val REGION_COPY_VERSION = 1

    /** One wire message before encryption: the type byte and its payload. */
    class Message(val type: Int, val payload: ByteArray)

    /** A malformed message from the host. The caller logs it and ignores that message. */
    class Malformed(message: String) : Exception(message)

    // --- handshake ---

    fun clientHello(
        id: String,
        name: String,
        publicKey: String,
        ephemeral: String,
        commit: String,
    ): Message {
        val json = StringBuilder()
        json.append("{\"protocol\":").append(VERSION)
        json.append(",\"id\":").append(quote(id))
        json.append(",\"name\":").append(quote(name))
        json.append(",\"publicKey\":").append(quote(publicKey))
        json.append(",\"ephemeral\":").append(quote(ephemeral))
        json.append(",\"commit\":").append(quote(commit))
        json.append('}')
        return Message(CLIENT_HELLO, json.toString().toByteArray(Charsets.UTF_8))
    }

    class HostHello(
        val protocol: Int,
        val id: String,
        val name: String,
        val os: String,
        val publicKey: ByteArray,
        val ephemeral: ByteArray,
        val nonce: ByteArray,
    ) {
        val publicKeyBase64: String
            get() = Crypto.b64(publicKey)
    }

    /**
     * Parses HOST_HELLO. A host hello for another protocol version returns with only the fields
     * the caller needs to report an outdated computer; everything else must pass every check or
     * the result is null.
     */
    fun parseHostHello(payload: ByteArray): HostHello? = try {
        val json = org.json.JSONObject(String(payload, Charsets.UTF_8))
        val protocolValue = json.opt("protocol")
        if (protocolValue !is Int) {
            null
        } else if (protocolValue != VERSION) {
            val name = (json.opt("name") as? String)?.ifEmpty { "computer" } ?: "computer"
            val os = json.opt("os") as? String ?: ""
            HostHello(protocolValue, "", name, os, ByteArray(0), ByteArray(0), ByteArray(0))
        } else {
            val id = json.getString("id")
            val nameValue = json.opt("name")
            val osValue = json.opt("os")
            val publicKey = Crypto.unb64(json.getString("publicKey"))
            val ephemeral = Crypto.unb64(json.getString("ephemeral"))
            val nonce = Crypto.unb64(json.getString("nonce"))
            when {
                nameValue !is String || osValue !is String -> null
                publicKey == null || ephemeral == null || nonce == null -> null
                publicKey.size != Crypto.POINT_SIZE -> null
                ephemeral.size != Crypto.POINT_SIZE -> null
                nonce.size != Crypto.NONCE_LEN -> null
                Crypto.decodePoint(publicKey) == null -> null
                Crypto.decodePoint(ephemeral) == null -> null
                id != Crypto.idFor(publicKey) -> null
                else -> HostHello(
                    protocol = protocolValue,
                    id = id,
                    name = nameValue.ifEmpty { "computer" },
                    os = osValue,
                    publicKey = publicKey,
                    ephemeral = ephemeral,
                    nonce = nonce,
                )
            }
        }
    } catch (t: Throwable) {
        null
    }

    /** HOST_CONFIRM: a JSON object whose `known` is a JSON boolean, otherwise null. */
    fun parseHostConfirm(payload: ByteArray): Boolean? = try {
        when (val value = org.json.JSONObject(String(payload, Charsets.UTF_8)).opt("known")) {
            is Boolean -> value
            else -> null
        }
    } catch (t: Throwable) {
        null
    }

    /** A cleartext BYE before HOST_HELLO: the protocol key it carried (if any) and its reason. */
    fun parseCleartextBye(payload: ByteArray): Pair<Int?, String?> = try {
        val json = org.json.JSONObject(String(payload, Charsets.UTF_8))
        (json.opt("protocol") as? Int) to (json.opt("reason") as? String)
    } catch (t: Throwable) {
        null to null
    }

    fun hello(
        info: DeviceInfo,
        active: Boolean,
        hybrid: Boolean = false,
        regions: Boolean = false,
        regionCopy: Boolean = false,
        front: Boolean = false,
        pacingReady: Boolean = true,
    ): Message {
        val json = StringBuilder()
        json.append("{\"protocol\":").append(VERSION)
        json.append(",\"device\":").append(quote(info.name))
        json.append(",\"widthPx\":").append(info.widthPx)
        json.append(",\"heightPx\":").append(info.heightPx)
        json.append(",\"densityDpi\":").append(info.densityDpi)
        json.append(",\"maxFps\":").append(info.maxFps)
        json.append(",\"active\":").append(active)
        val profile = info.decoder
        if (profile?.name != null) {
            json.append(",\"decoder\":").append(quote(profile.name))
        }
        val modes = profile?.modes.orEmpty()
        if (modes.isNotEmpty()) {
            json.append(",\"modes\":[")
            modes.forEachIndexed { index, mode ->
                if (index > 0) json.append(',')
                json.append("{\"widthPx\":").append(mode.widthPx)
                json.append(",\"heightPx\":").append(mode.heightPx)
                json.append(",\"maxFps\":").append(mode.maxFps)
                if (mode.tilesX > 1 || mode.tilesY > 1) {
                    json.append(",\"tilesX\":").append(mode.tilesX)
                    json.append(",\"tilesY\":").append(mode.tilesY)
                }
                json.append('}')
            }
            json.append(']')
        }
        json.append(",\"stills\":[\"png\"]")
        json.append(",\"cursor\":[\"png\"]")
        val scaled = profile?.scaled.orEmpty()
        if (hybrid && scaled.isNotEmpty()) {
            json.append(",\"hybrid\":{\"scaled\":[")
            scaled.forEachIndexed { index, rung ->
                if (index > 0) json.append(',')
                json.append("{\"widthPx\":").append(rung.widthPx)
                json.append(",\"heightPx\":").append(rung.heightPx)
                json.append(",\"maxFps\":").append(rung.maxFps)
                json.append('}')
            }
            json.append("],\"adaptive\":").append(profile?.adaptive == true)
            json.append('}')
        }
        if (regions) {
            json.append(",\"regions\":{\"codecs\":[")
            RegionCodec.codecs.forEachIndexed { index, codec ->
                if (index > 0) json.append(',')
                json.append(quote(codec))
            }
            json.append("],\"maxRawBytes\":").append(regionMaxRawBytes(info.widthPx, info.heightPx))
            // COPY ops and fine rects (spec 04 §3): a host that wants them checks this version.
            if (regionCopy) json.append(",\"copy\":").append(REGION_COPY_VERSION)
            json.append('}')
        }
        if (front) {
            json.append(",\"present\":[\"front\"]")
        }
        if (pacingReady) {
            json.append(",\"pacing\":[\"ready\"]")
        }
        json.append('}')
        return Message(HELLO, json.toString().toByteArray(Charsets.UTF_8))
    }

    fun pairRequest(method: String, nonce: ByteArray, tokenProof: ByteArray? = null): Message {
        val json = StringBuilder()
        json.append("{\"method\":").append(quote(method))
        json.append(",\"nonce\":").append(quote(Crypto.b64(nonce)))
        if (tokenProof != null) {
            json.append(",\"tokenProof\":")
                .append(quote(PairUriParser.encodeBase64UrlNoPad(tokenProof)))
        }
        json.append('}')
        return Message(PAIR_REQUEST, json.toString().toByteArray(Charsets.UTF_8))
    }

    fun pairConfirm(accept: Boolean): Message =
        Message(PAIR_CONFIRM, "{\"accept\":$accept}".toByteArray(Charsets.UTF_8))

    class PairResult(val accept: Boolean, val reason: String?)

    fun parsePairResult(payload: ByteArray): PairResult = try {
        val json = org.json.JSONObject(String(payload, Charsets.UTF_8))
        PairResult(json.optBoolean("accept", false), json.optString("reason").takeIf { it.isNotEmpty() })
    } catch (t: Throwable) {
        PairResult(false, "unreadable answer")
    }

    fun activate(active: Boolean): Message =
        Message(ACTIVATE, "{\"active\":$active}".toByteArray(Charsets.UTF_8))

    fun parseDeactivated(payload: ByteArray): String = try {
        org.json.JSONObject(String(payload, Charsets.UTF_8))
            .optString("reason", "another tablet took over")
    } catch (t: Throwable) {
        "another tablet took over"
    }

    fun parseBye(payload: ByteArray): String = try {
        org.json.JSONObject(String(payload, Charsets.UTF_8))
            .optString("reason", "the computer closed the stream")
    } catch (t: Throwable) {
        "the computer closed the stream"
    }

    // --- input ---

    fun pointer(phase: Int, x: Float, y: Float): Message = frame(POINTER, 9) {
        it.put(phase.toByte())
        it.putFloat(x)
        it.putFloat(y)
    }

    fun scroll(dx: Float, dy: Float): Message = frame(SCROLL, 8) {
        it.putFloat(dx)
        it.putFloat(dy)
    }

    fun rightClick(x: Float, y: Float): Message = frame(RIGHT_CLICK, 8) {
        it.putFloat(x)
        it.putFloat(y)
    }

    fun keyframeRequest(): Message = Message(KEYFRAME_REQUEST, EMPTY)

    /** Asks for a keyframe of the streams named by [target]: bit 0 native, bit 1 scaled. */
    fun keyframeRequest(target: Int): Message =
        Message(KEYFRAME_REQUEST, byteArrayOf((target and 0xFF).toByte()))

    /** The KEYFRAME_REQUEST target mask for the streams that are waiting for a keyframe. */
    fun keyframeTargets(native: Boolean, scaled: Boolean): Int =
        (if (native) KEYFRAME_TARGET_NATIVE else 0) or (if (scaled) KEYFRAME_TARGET_SCALED else 0)

    fun presentedAck(ptsUs: Long): Message = frame(PRESENTED_ACK, 8) { it.putLong(ptsUs) }

    /** The frame was accepted into the compositor: the host may send the next one. */
    fun ready(ptsUs: Long): Message = frame(READY, 8) { it.putLong(ptsUs) }

    /** The ack hybrid mode sends: the pts, its presentation wait and its decode time, in µs. */
    fun presentedAck(ptsUs: Long, tabletUs: Long, decodeUs: Long): Message =
        frame(PRESENTED_ACK, 16) {
            it.putLong(ptsUs)
            it.putInt(tabletUs.saturatingU32())
            it.putInt(decodeUs.saturatingU32())
        }

    private fun Long.saturatingU32(): Int = coerceIn(0L, 0xFFFF_FFFFL).toInt()

    fun ping(clientTimeMicros: Long): Message = frame(PING, 8) { it.putLong(clientTimeMicros) }

    fun pong(payload: ByteArray): Message = Message(PONG, payload)

    fun presented(report: PresentReport): Message = frame(PRESENTED, 52) {
        it.putLong(report.ptsUs)
        it.putLong(report.tabletPresentUs)
        it.putLong(report.tabletRecvFirstUs)
        it.putInt(report.recvSpanUs.coerceIn(0L, 0xFFFF_FFFFL).toInt())
        it.putInt(report.inputWaitUs.coerceIn(0L, 0xFFFF_FFFFL).toInt())
        it.putInt(report.decodeUs.coerceIn(0L, 0xFFFF_FFFFL).toInt())
        it.putInt(report.presentHoldUs.coerceIn(0L, 0xFFFF_FFFFL).toInt())
        it.putInt(report.tabletDropped.coerceIn(0L, 0xFFFF_FFFFL).toInt())
        it.putInt(report.tabletIncomplete.coerceIn(0L, 0xFFFF_FFFFL).toInt())
        it.put((report.flags and 0xFF).toByte())
        it.put(report.tilesPresented.coerceIn(0, 255).toByte())
        it.put(report.tilesExpected.coerceIn(0, 255).toByte())
        it.put(report.inFlight.coerceIn(0, 255).toByte())
    }

    fun clockSyncReply(hostTimeUs: Long, tabletNowUs: Long): Message = frame(PRESENTED, 52) {
        it.putLong(hostTimeUs)
        it.putLong(tabletNowUs)
        it.putLong(0L)
        it.putInt(0)
        it.putInt(0)
        it.putInt(0)
        it.putInt(0)
        it.putInt(0)
        it.putInt(0)
        it.put(PRESENTED_FLAG_CLOCK_SYNC.toByte())
        it.put(0)
        it.put(0)
        it.put(0)
    }

    /** A client-side cursor draw, for latency telemetry (PRESENTED with the cursor flag). */
    fun cursorShown(sampleUs: Long, tabletUs: Long): Message = frame(PRESENTED, 52) {
        it.putLong(sampleUs)
        it.putLong(tabletUs)
        it.putLong(0L)
        repeat(6) { _ -> it.putInt(0) }
        it.put(PRESENTED_FLAG_CURSOR.toByte())
        it.put(0)
        it.put(0)
        it.put(0)
    }

    // --- stills ---

    /**
     * STILL: u64 pts, u16 x, u16 y, u16 w, u16 h, u8 format, image bytes. The rectangle must be
     * block-aligned inside the picture; the PNG's own size is checked when it is decoded.
     */
    fun parseStill(payload: ByteArray, pictureWidth: Int, pictureHeight: Int): StillRegion {
        if (payload.size < STILL_HEADER) throw Malformed("short STILL (${payload.size} bytes)")
        val buffer = ByteBuffer.wrap(payload).order(ByteOrder.BIG_ENDIAN)
        val ptsUs = buffer.long
        val x = buffer.short.toInt() and 0xFFFF
        val y = buffer.short.toInt() and 0xFFFF
        val width = buffer.short.toInt() and 0xFFFF
        val height = buffer.short.toInt() and 0xFFFF
        val format = payload[STILL_HEADER - 1].toInt() and 0xFF
        if (format != STILL_FORMAT_PNG) throw Malformed("unknown STILL format $format")
        requireBlockRect(x, y, width, height, pictureWidth, pictureHeight, "STILL")
        val image = payload.copyOfRange(STILL_HEADER, payload.size)
        if (image.isEmpty()) throw Malformed("empty STILL image")
        return StillRegion(ptsUs, x, y, width, height, image)
    }

    /** DIRTY: u64 pts, u16 count, then count block-aligned rectangles. */
    fun parseDirty(payload: ByteArray, pictureWidth: Int, pictureHeight: Int): DirtyUpdate {
        if (payload.size < DIRTY_HEADER) throw Malformed("short DIRTY (${payload.size} bytes)")
        val buffer = ByteBuffer.wrap(payload).order(ByteOrder.BIG_ENDIAN)
        val ptsUs = buffer.long
        val count = buffer.short.toInt() and 0xFFFF
        if (payload.size < DIRTY_HEADER + count * DIRTY_RECT) {
            throw Malformed("DIRTY lists $count rectangles but carries ${payload.size} bytes")
        }
        val rects = ArrayList<PixelRect>(count)
        for (index in 0 until count) {
            val x = buffer.short.toInt() and 0xFFFF
            val y = buffer.short.toInt() and 0xFFFF
            val width = buffer.short.toInt() and 0xFFFF
            val height = buffer.short.toInt() and 0xFFFF
            requireBlockRect(x, y, width, height, pictureWidth, pictureHeight, "DIRTY rectangle")
            rects.add(PixelRect(x, y, width, height))
        }
        return DirtyUpdate(ptsUs, rects)
    }

    /**
     * REGION: u64 pts, u8 flags, u8 codec, [copies], u16 rectCount, rects, u16 chunkCount, chunk
     * table, chunk bytes (docs/specs/01-lossless-regions.md §3.1, docs/specs/04-region-copy.md
     * §4). Every rule of both is enforced here; [copyEnabled] is CONFIG `regions.copy`.
     */
    fun parseRegion(
        payload: ByteArray,
        size: Int,
        canvasW: Int,
        canvasH: Int,
        maxRawBytes: Int,
        copyEnabled: Boolean = false,
    ): RegionUpdate {
        if (size < REGION_HEADER) throw Malformed("short REGION ($size bytes)")
        if (maxRawBytes <= 0) throw Malformed("REGION before CONFIG")
        val buffer = ByteBuffer.wrap(payload, 0, size).order(ByteOrder.BIG_ENDIAN)
        val ptsUs = buffer.long
        val flags = buffer.get().toInt() and 0xFF
        val codec = buffer.get().toInt() and 0xFF
        if (codec != REGION_CODEC_RAW && codec != REGION_CODEC_ZSTD && codec != REGION_CODEC_LZ4) {
            throw Malformed("unknown REGION codec $codec")
        }
        val hasCopies = (flags and REGION_FLAG_COPIES) != 0
        // The layout changes with bit 1, so a receiver that did not negotiate it cannot skip it.
        if (hasCopies && !copyEnabled) {
            throw Malformed("REGION carries copies without CONFIG regions.copy")
        }
        if (copyEnabled && (flags and REGION_UNKNOWN_FLAGS) != 0) {
            throw Malformed("REGION flags 0x${Integer.toHexString(flags)} have unknown bits")
        }
        val blocksX = (canvasW + BLOCK - 1) / BLOCK
        val blocksY = (canvasH + BLOCK - 1) / BLOCK
        if (blocksX <= 0 || blocksY <= 0) throw Malformed("REGION before CONFIG")
        val copies = ArrayList<RegionCopy>()
        if (hasCopies) {
            if ((flags and REGION_FLAG_REFRESH) != 0) {
                throw Malformed("refresh REGION carries copies")
            }
            if (size < REGION_HEADER + 2) throw Malformed("short REGION copy table")
            val copyCount = buffer.short.toInt() and 0xFFFF
            if (copyCount < 1 || copyCount > REGION_MAX_COPIES) {
                throw Malformed("REGION lists $copyCount copies")
            }
            if (size < REGION_HEADER + 2 + copyCount * REGION_COPY) {
                throw Malformed("short REGION copy table")
            }
            for (index in 0 until copyCount) {
                val copy = RegionCopy(
                    sx = buffer.short.toInt() and 0xFFFF,
                    sy = buffer.short.toInt() and 0xFFFF,
                    dx = buffer.short.toInt() and 0xFFFF,
                    dy = buffer.short.toInt() and 0xFFFF,
                    width = buffer.short.toInt() and 0xFFFF,
                    height = buffer.short.toInt() and 0xFFFF,
                )
                requireCopy(copy, canvasW, canvasH)
                for (other in copies) {
                    if (copyDestinationsOverlap(copy, other)) {
                        throw Malformed("REGION copy destinations overlap")
                    }
                }
                copies.add(copy)
            }
        }
        val rectsAt = REGION_HEADER + if (hasCopies) 2 + copies.size * REGION_COPY else 0
        if (size < rectsAt) throw Malformed("short REGION rectangle table")
        val rectCount = buffer.short.toInt() and 0xFFFF
        if (rectCount > REGION_MAX_RECTS || (rectCount < 1 && !hasCopies)) {
            throw Malformed("REGION lists $rectCount rectangles")
        }
        val tableEnd = rectsAt + rectCount * REGION_RECT
        if (size < tableEnd) throw Malformed("short REGION rectangle table")
        // A copy-only REGION has no rectangles; with copies negotiated the check is row-precise,
        // so a fine rect marks the segment grid instead of whole blocks (§4.3).
        val taken = if (rectCount == 0) {
            NO_FLAGS
        } else {
            BooleanArray(if (copyEnabled) canvasH * blocksX else blocksX * blocksY)
        }
        val rects = ArrayList<PixelRect>(rectCount)
        var pixelBytes = 0L
        for (index in 0 until rectCount) {
            val x = buffer.short.toInt() and 0xFFFF
            val y = buffer.short.toInt() and 0xFFFF
            val width = buffer.short.toInt() and 0xFFFF
            val height = buffer.short.toInt() and 0xFFFF
            requireRegionRect(x, y, width, height, canvasW, canvasH, fineRows = copyEnabled)
            if (copyEnabled) {
                markSegments(taken, blocksX, x, y, width, height)
            } else {
                markBlocks(taken, blocksX, blocksY, x, y, width, height)
            }
            pixelBytes += width.toLong() * height * 3L
            rects.add(PixelRect(x, y, width, height))
        }
        if (size < tableEnd + 2) throw Malformed("short REGION chunk table")
        val chunkCount = buffer.short.toInt() and 0xFFFF
        if (rectCount == 0) {
            // A copy-only REGION carries no pixels at all.
            if (chunkCount != 0) throw Malformed("REGION with no rectangles lists $chunkCount chunks")
        } else if (chunkCount < 1 || chunkCount > REGION_MAX_CHUNKS) {
            throw Malformed("REGION lists $chunkCount chunks")
        }
        if (size < tableEnd + 2 + chunkCount * REGION_CHUNK) {
            throw Malformed("short REGION chunk table")
        }
        val chunks = IntArray(chunkCount * 2)
        var rawBytes = 0L
        var compBytes = 0L
        for (index in 0 until chunkCount) {
            val rawLen = buffer.int.toLong() and 0xFFFF_FFFFL
            val compLen = buffer.int.toLong() and 0xFFFF_FFFFL
            if (rawLen < 1) throw Malformed("REGION chunk $index is empty")
            if (rawLen > REGION_MAX_CHUNK_RAW) {
                throw Malformed("REGION chunk $index is $rawLen raw bytes")
            }
            if (codec == REGION_CODEC_RAW && compLen != rawLen) {
                throw Malformed("raw REGION chunk $index is $compLen of $rawLen bytes")
            }
            rawBytes += rawLen
            compBytes += compLen
            chunks[index * 2] = rawLen.toInt()
            chunks[index * 2 + 1] = compLen.toInt()
        }
        if (rawBytes != pixelBytes) {
            throw Malformed("REGION carries $rawBytes raw bytes for ${pixelBytes / 3} pixels")
        }
        if (rawBytes > maxRawBytes) {
            throw Malformed("REGION raw $rawBytes over $maxRawBytes bytes")
        }
        val dataOffset = tableEnd + 2 + chunkCount * REGION_CHUNK
        if (compBytes != (size - dataOffset).toLong()) {
            throw Malformed("REGION chunks are $compBytes bytes, payload has ${size - dataOffset}")
        }
        return RegionUpdate(
            ptsUs = ptsUs,
            refresh = (flags and REGION_FLAG_REFRESH) != 0,
            codec = codec,
            rects = rects,
            chunks = chunks,
            dataOffset = dataOffset,
            rawBytes = rawBytes.toInt(),
            copies = copies,
        )
    }

    private fun markBlocks(
        taken: BooleanArray,
        blocksX: Int,
        blocksY: Int,
        x: Int,
        y: Int,
        width: Int,
        height: Int,
    ) {
        val firstX = x / BLOCK
        val firstY = y / BLOCK
        val lastX = (x + width - 1) / BLOCK
        val lastY = (y + height - 1) / BLOCK
        for (blockY in firstY..minOf(lastY, blocksY - 1)) {
            for (blockX in firstX..minOf(lastX, blocksX - 1)) {
                val index = blockY * blocksX + blockX
                if (taken[index]) throw Malformed("REGION rectangles overlap")
                taken[index] = true
            }
        }
    }

    /** Marks a fine rect on the segment grid: one bit per pixel row and block column (§4.3). */
    private fun markSegments(
        taken: BooleanArray,
        blocksX: Int,
        x: Int,
        y: Int,
        width: Int,
        height: Int,
    ) {
        val firstX = x / BLOCK
        val lastX = (x + width - 1) / BLOCK
        for (row in y until y + height) {
            val base = row * blocksX
            for (blockX in firstX..lastX) {
                if (taken[base + blockX]) throw Malformed("REGION rectangles overlap")
                taken[base + blockX] = true
            }
        }
    }

    /** The copy rules of §4.2: non-empty, source and destination inside the canvas. */
    private fun requireCopy(copy: RegionCopy, canvasW: Int, canvasH: Int) {
        if (copy.width < 1 || copy.height < 1) throw Malformed("REGION copy is empty")
        if (copy.sx + copy.width > canvasW || copy.sy + copy.height > canvasH) {
            throw Malformed("REGION copy source runs past the picture")
        }
        if (copy.dx + copy.width > canvasW || copy.dy + copy.height > canvasH) {
            throw Malformed("REGION copy destination runs past the picture")
        }
    }

    private fun copyDestinationsOverlap(a: RegionCopy, b: RegionCopy): Boolean =
        a.dx < b.dx + b.width && b.dx < a.dx + a.width &&
            a.dy < b.dy + b.height && b.dy < a.dy + a.height

    private fun requireRegionRect(
        x: Int,
        y: Int,
        width: Int,
        height: Int,
        canvasW: Int,
        canvasH: Int,
        fineRows: Boolean,
    ) {
        if (fineRows) {
            // §4.3: the x rules stay, y and h are free.
            if (canvasW <= 0 || canvasH <= 0) throw Malformed("REGION rectangle before CONFIG")
            if (width <= 0 || height <= 0) throw Malformed("REGION rectangle is empty")
            if (x < 0 || y < 0 || x >= canvasW || y >= canvasH) {
                throw Malformed("REGION rectangle starts outside the picture")
            }
            if (x + width > canvasW || y + height > canvasH) {
                throw Malformed("REGION rectangle runs past the picture")
            }
            if (x % BLOCK != 0) throw Malformed("REGION rectangle is not block-aligned")
            if (x + width < canvasW && width % BLOCK != 0) {
                throw Malformed("REGION rectangle width is not block-aligned")
            }
            return
        }
        requireBlockRect(x, y, width, height, canvasW, canvasH, "REGION rectangle")
    }

    private fun requireBlockRect(
        x: Int,
        y: Int,
        width: Int,
        height: Int,
        pictureWidth: Int,
        pictureHeight: Int,
        what: String,
    ) {
        if (pictureWidth <= 0 || pictureHeight <= 0) throw Malformed("$what before CONFIG")
        if (width <= 0 || height <= 0) throw Malformed("$what is empty")
        if (x < 0 || y < 0 || x >= pictureWidth || y >= pictureHeight) {
            throw Malformed("$what starts outside the picture")
        }
        if (x + width > pictureWidth || y + height > pictureHeight) {
            throw Malformed("$what runs past the picture")
        }
        if (x % BLOCK != 0 || y % BLOCK != 0) throw Malformed("$what is not block-aligned")
        if (x + width < pictureWidth && width % BLOCK != 0) {
            throw Malformed("$what width is not block-aligned")
        }
        if (y + height < pictureHeight && height % BLOCK != 0) {
            throw Malformed("$what height is not block-aligned")
        }
    }

    // --- framing ---

    fun encode(message: Message): ByteArray {
        val header = Crypto.header(message.type, message.payload.size)
        val out = ByteArray(header.size + message.payload.size)
        System.arraycopy(header, 0, out, 0, header.size)
        System.arraycopy(message.payload, 0, out, header.size, message.payload.size)
        return out
    }

    private val EMPTY = ByteArray(0)

    /** No rectangles to mark: nothing allocates the segment grid for a copy-only REGION. */
    private val NO_FLAGS = BooleanArray(0)

    private fun frame(type: Int, size: Int, fill: (ByteBuffer) -> Unit): Message {
        val buffer = ByteBuffer.allocate(size).order(ByteOrder.BIG_ENDIAN)
        fill(buffer)
        return Message(type, buffer.array())
    }

    private fun quote(value: String): String {
        val out = StringBuilder(value.length + 2)
        out.append('"')
        for (c in value) {
            when {
                c == '"' -> out.append("\\\"")
                c == '\\' -> out.append("\\\\")
                c == '\n' -> out.append("\\n")
                c == '\r' -> out.append("\\r")
                c == '\t' -> out.append("\\t")
                c < ' ' -> out.append("\\u%04x".format(c.code))
                else -> out.append(c)
            }
        }
        out.append('"')
        return out.toString()
    }
}

/**
 * HELLO carries `regions` only when hybrid is offered, the native decoder loaded, the
 * `regionsDisabled` pref is false and the debug extra `--ez regions false` is absent
 * (docs/specs/01-lossless-regions.md §2).
 */
internal fun regionsOffered(
    hybridOffered: Boolean,
    nativeAvailable: Boolean,
    prefDisabled: Boolean,
    debugDisabled: Boolean,
): Boolean = hybridOffered && nativeAvailable && !prefDisabled && !debugDisabled

/** HELLO `regions.maxRawBytes` and the cap `parseRegion` enforces: canvas pixels times three. */
internal fun regionMaxRawBytes(canvasW: Int, canvasH: Int): Int {
    if (canvasW <= 0 || canvasH <= 0) return 0
    val bytes = canvasW.toLong() * canvasH * 3L
    return if (bytes > Int.MAX_VALUE) Int.MAX_VALUE else bytes.toInt()
}

/**
 * HELLO offers `"present":["front"]` only when the device probe passed, the platform has the fences
 * this build uses, and neither the pref nor the debug extra turned it off (spec 02 §2, §4).
 */
internal fun presentOffered(
    probePassed: Boolean?,
    sdkInt: Int,
    prefDisabled: Boolean,
    debugDisabled: Boolean,
): Boolean = probePassed == true && sdkInt >= 29 && !prefDisabled && !debugDisabled

/**
 * CONFIG `present` (spec 02 §2): true for "front", false for a missing key or "queue". Null closes
 * the connection, which covers an unknown value and `front` that this tablet never offered.
 */
internal fun parsePresentConfig(value: Any?, offered: Boolean): Boolean? = when {
    value == null || value == org.json.JSONObject.NULL -> false
    value == "queue" -> false
    value == "front" -> if (offered) true else null
    else -> null
}

/** CONFIG `pacing`: "ready" turns on the 0x0B acceptance slot free; missing means off. */
internal fun parsePacingConfig(value: Any?, offered: Boolean): Boolean? = when {
    value == null || value == org.json.JSONObject.NULL -> false
    value == "queue" -> false
    value == "ready" -> if (offered) true else null
    else -> null
}
