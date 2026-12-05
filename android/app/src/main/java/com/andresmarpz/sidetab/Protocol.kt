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
    const val HOST_PONG = 0x86
    const val BYE = 0x87
    const val HOST_PING = 0x88

    const val PHASE_DOWN = 0
    const val PHASE_MOVE = 1
    const val PHASE_UP = 2

    private const val HEADER_SIZE = 5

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
        json.append('}')
        return message(HELLO, json.toString().toByteArray(Charsets.UTF_8))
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
