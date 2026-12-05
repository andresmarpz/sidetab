package com.andresmarpz.sidetab

import java.nio.ByteBuffer
import java.nio.ByteOrder

/** Wire protocol per docs/protocol.md: u8 type, u32 big-endian length, payload. */
object Protocol {
    const val VERSION = 1

    const val HELLO = 0x01
    const val POINTER = 0x02
    const val SCROLL = 0x03
    const val RIGHT_CLICK = 0x04
    const val KEYFRAME_REQUEST = 0x05
    const val PING = 0x06
    const val PONG = 0x07

    const val CONFIG = 0x81
    const val FRAME = 0x82
    const val TILE = 0x83
    const val STILL = 0x84
    const val DIRTY = 0x85
    const val HOST_PONG = 0x86
    const val BYE = 0x87
    const val HOST_PING = 0x88

    const val PHASE_DOWN = 0
    const val PHASE_MOVE = 1
    const val PHASE_UP = 2

    /** Side of the block grid that STILL rectangles and DIRTY rectangles are aligned to. */
    const val BLOCK = 64

    private const val HEADER_SIZE = 5
    private const val STILL_HEADER = 17
    private const val DIRTY_HEADER = 10
    private const val DIRTY_RECT = 8
    private const val STILL_FORMAT_PNG = 1

    /** A malformed message from the host. The caller logs it and ignores that message. */
    class Malformed(message: String) : Exception(message)

    fun hello(info: DeviceInfo): ByteArray {
        val json = StringBuilder()
        json.append("{\"protocol\":").append(VERSION)
        json.append(",\"device\":").append(quote(info.name))
        json.append(",\"widthPx\":").append(info.widthPx)
        json.append(",\"heightPx\":").append(info.heightPx)
        json.append(",\"densityDpi\":").append(info.densityDpi)
        json.append(",\"maxFps\":").append(info.maxFps)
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
        json.append('}')
        return message(HELLO, json.toString().toByteArray(Charsets.UTF_8))
    }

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

    fun pointer(phase: Int, x: Float, y: Float): ByteArray = frame(POINTER, 9) {
        it.put(phase.toByte())
        it.putFloat(x)
        it.putFloat(y)
    }

    fun scroll(dx: Float, dy: Float): ByteArray = frame(SCROLL, 8) {
        it.putFloat(dx)
        it.putFloat(dy)
    }

    fun rightClick(x: Float, y: Float): ByteArray = frame(RIGHT_CLICK, 8) {
        it.putFloat(x)
        it.putFloat(y)
    }

    fun keyframeRequest(): ByteArray = message(KEYFRAME_REQUEST, EMPTY)

    fun ping(clientTimeMicros: Long): ByteArray = frame(PING, 8) { it.putLong(clientTimeMicros) }

    fun pong(payload: ByteArray): ByteArray = message(PONG, payload)

    private val EMPTY = ByteArray(0)

    private fun message(type: Int, payload: ByteArray): ByteArray {
        val buffer = ByteBuffer.allocate(HEADER_SIZE + payload.size).order(ByteOrder.BIG_ENDIAN)
        buffer.put(type.toByte())
        buffer.putInt(payload.size)
        buffer.put(payload)
        return buffer.array()
    }

    private fun frame(type: Int, size: Int, fill: (ByteBuffer) -> Unit): ByteArray {
        val buffer = ByteBuffer.allocate(HEADER_SIZE + size).order(ByteOrder.BIG_ENDIAN)
        buffer.put(type.toByte())
        buffer.putInt(size)
        fill(buffer)
        return buffer.array()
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
