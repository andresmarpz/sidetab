package com.andresmarpz.sidetab

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** HELLO `present`, the CONFIG key and their switches (spec 02 §2, §4). */
class ProtocolFrontTest {

    private val device = DeviceInfo(
        name = "TCL TAB A1 Plus",
        widthPx = 2400,
        heightPx = 1600,
        densityDpi = 240,
        maxFps = 120,
        decoder = DecoderProfile(
            name = "c2.mtk.avc.decoder",
            hardware = true,
            lowLatency = true,
            vendorKeys = false,
            modes = listOf(StreamMode(2400, 1600, 60)),
            scaled = listOf(ScaledRung(1632, 1088, 60)),
            adaptive = true,
        ),
    )

    private fun hello(front: Boolean): JSONObject =
        JSONObject(String(Protocol.hello(device, active = true, hybrid = true, regions = true, front = front).payload))

    @Test
    fun `hello offers front only when the probe passed`() {
        val offered = hello(front = true)
        assertTrue(offered.has("present"))
        assertEquals("front", offered.getJSONArray("present").getString(0))
        assertFalse(hello(front = false).has("present"))
    }

    @Test
    fun `present needs the probe, SDK 29, the pref and the debug extra`() {
        assertTrue(presentOffered(probePassed = true, sdkInt = 29, prefDisabled = false, debugDisabled = false))
        assertTrue(presentOffered(true, 34, false, false))
        assertFalse("a probe that has not finished omits it", presentOffered(null, 34, false, false))
        assertFalse(presentOffered(false, 34, false, false))
        assertFalse("EGL15 fences need SDK 29", presentOffered(true, 28, false, false))
        assertFalse(presentOffered(true, 34, prefDisabled = true, debugDisabled = false))
        assertFalse(presentOffered(true, 34, prefDisabled = false, debugDisabled = true))
    }

    @Test
    fun `a missing config key means queue`() {
        assertEquals(false, parsePresentConfig(null, offered = false))
        assertEquals(false, parsePresentConfig("queue", offered = false))
    }

    @Test
    fun `config front closes the connection when it was not offered`() {
        assertNull(parsePresentConfig("front", offered = false))
        assertEquals(true, parsePresentConfig("front", offered = true))
    }

    @Test
    fun `an unknown present value closes the connection`() {
        assertNull(parsePresentConfig("mirror", offered = true))
        assertNull(parsePresentConfig(7, offered = true))
    }

    @Test
    fun `the front present flag is bit 7`() {
        assertEquals(0x80, Protocol.PRESENTED_FLAG_FRONT)
        val report = PresentReport(
            ptsUs = 1L,
            tabletPresentUs = 2L,
            tabletRecvFirstUs = 3L,
            recvSpanUs = 0L,
            inputWaitUs = 0L,
            decodeUs = 4L,
            presentHoldUs = 5L,
            tabletDropped = 0L,
            tabletIncomplete = 0L,
            flags = Protocol.PRESENTED_FLAG_SCALED,
            tilesPresented = 1,
            tilesExpected = 1,
            inFlight = 0,
        )
        assertEquals(0xA0, report.asFront(true).flags)
        assertEquals(Protocol.PRESENTED_FLAG_SCALED, report.asFront(false).flags)
    }
}
