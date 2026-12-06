package com.andresmarpz.sidetab

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

class ProtocolHybridTest {

    @Test
    fun `presented ack saturates its microsecond fields`() {
        val message = Protocol.presentedAck(42L, 0x1_0000_0000L, -5L)
        assertEquals(Protocol.PRESENTED_ACK, message.type)
        assertEquals(16, message.payload.size)
        assertEquals(42L, readLong(message.payload, 0))
        assertEquals(0xFFFF_FFFFL, readU32(message.payload, 8))
        assertEquals(0L, readU32(message.payload, 12))
    }

    @Test
    fun `keyframe targets name only the stream that waits`() {
        assertEquals(0, Protocol.keyframeTargets(native = false, scaled = false))
        assertEquals(0x01, Protocol.keyframeTargets(native = true, scaled = false))
        assertEquals(0x02, Protocol.keyframeTargets(native = false, scaled = true))
        assertEquals(0x03, Protocol.keyframeTargets(native = true, scaled = true))
    }

    @Test
    fun `hello offers the hybrid rungs only when hybrid is allowed`() {
        val profile = DecoderProfile(
            name = "decoder",
            hardware = true,
            lowLatency = true,
            vendorKeys = false,
            modes = emptyList(),
            scaled = listOf(ScaledRung(1632, 1088, 60), ScaledRung(1440, 960, 60)),
            adaptive = true,
        )
        val info = DeviceInfo("tablet", 2400, 1600, 240, 60, profile)

        val offered = JSONObject(String(Protocol.hello(info, active = true, hybrid = true).payload))
        val hybrid = offered.getJSONObject("hybrid")
        assertEquals(true, hybrid.getBoolean("adaptive"))
        assertEquals(2, hybrid.getJSONArray("scaled").length())
        assertEquals(1632, hybrid.getJSONArray("scaled").getJSONObject(0).getInt("widthPx"))
        assertEquals(1088, hybrid.getJSONArray("scaled").getJSONObject(0).getInt("heightPx"))
        assertEquals(60, hybrid.getJSONArray("scaled").getJSONObject(1).getInt("maxFps"))

        val plain = JSONObject(String(Protocol.hello(info, active = true, hybrid = false).payload))
        assertFalse(plain.has("hybrid"))
    }

    private fun readLong(buffer: ByteArray, offset: Int): Long {
        var value = 0L
        for (index in 0 until 8) value = (value shl 8) or (buffer[offset + index].toLong() and 0xFF)
        return value
    }

    private fun readU32(buffer: ByteArray, offset: Int): Long {
        var value = 0L
        for (index in 0 until 4) value = (value shl 8) or (buffer[offset + index].toLong() and 0xFF)
        return value
    }
}
