package com.andresmarpz.sidetab

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** HELLO `pacing`, CONFIG `pacing` and the READY acceptance message. */
class ProtocolReadyTest {

    private val device = DeviceInfo(
        name = "tablet",
        widthPx = 2400,
        heightPx = 1600,
        densityDpi = 240,
        maxFps = 120,
        decoder = null,
    )

    @Test
    fun `hello offers the ready pacing extension`() {
        val json = JSONObject(String(Protocol.hello(device, active = true).payload))
        assertEquals("ready", json.getJSONArray("pacing").getString(0))
    }

    @Test
    fun `ready carries the pts and has its own type`() {
        val message = Protocol.ready(0x0102030405060708L)
        assertEquals(Protocol.READY, message.type)
        assertEquals(8, message.payload.size)
        var value = 0L
        for (byte in message.payload) value = (value shl 8) or (byte.toLong() and 0xFF)
        assertEquals(0x0102030405060708L, value)
    }

    @Test
    fun `missing config pacing means older hosts keep present acks for slots`() {
        assertEquals(false, parsePacingConfig(null, offered = true))
        assertEquals(false, parsePacingConfig("queue", offered = true))
        assertEquals(true, parsePacingConfig("ready", offered = true))
        assertNull(parsePacingConfig("early", offered = true))
        assertNull(parsePacingConfig("ready", offered = false))
    }

    @Test
    fun `pacing is not negotiated unless the host asks`() {
        val default = VideoConfig(widthPx = 2400, heightPx = 1600, fps = 60, host = "mac")
        assertFalse(default.pacingReady)
        assertTrue(default.copy(pacingReady = true).pacingReady)
    }
}
