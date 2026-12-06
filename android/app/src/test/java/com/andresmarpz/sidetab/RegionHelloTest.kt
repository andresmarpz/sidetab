package com.andresmarpz.sidetab

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** HELLO `regions` and the switches that turn it on (spec §2, edge case 9). */
class RegionHelloTest {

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
            scaled = listOf(ScaledRung(1632, 1088, 60), ScaledRung(1200, 800, 60)),
            adaptive = true,
        ),
    )

    private fun hello(regions: Boolean, regionCopy: Boolean = false): JSONObject =
        JSONObject(
            String(
                Protocol.hello(
                    device,
                    active = true,
                    hybrid = true,
                    regions = regions,
                    regionCopy = regionCopy,
                ).payload,
            ),
        )

    @Test
    fun `a tablet with the native decoder offers all three codecs`() {
        val json = hello(regions = true).getJSONObject("regions")
        val codecs = json.getJSONArray("codecs")
        assertEquals(listOf("zstd", "lz4", "raw"), (0 until codecs.length()).map { codecs.getString(it) })
        assertEquals(2400L * 1600 * 3, json.getLong("maxRawBytes"))
        assertFalse("copy is off unless offered", json.has("copy"))
    }

    @Test
    fun `copy is offered at version 1`() {
        val json = hello(regions = true, regionCopy = true).getJSONObject("regions")
        assertEquals(1, json.getInt("copy"))
    }

    @Test
    fun `copy needs regions in the same hello`() {
        assertFalse(hello(regions = false, regionCopy = true).has("regions"))
    }

    @Test
    fun `a tablet without regions sends no regions key`() {
        assertFalse(hello(regions = false).has("regions"))
    }

    @Test
    fun `regions need hybrid, the library, the pref and the debug extra`() {
        assertTrue(regionsOffered(true, true, false, false))
        assertFalse(regionsOffered(false, true, false, false))
        assertFalse(regionsOffered(true, false, false, false))
        assertFalse(regionsOffered(true, true, true, false))
        assertFalse(regionsOffered(true, true, false, true))
    }

    @Test
    fun `the native library is absent in a JVM test`() {
        assertFalse(RegionCodec.available)
        assertEquals(-1, RegionCodec.decode(0, ByteArray(0), 0, 0, IntArray(0), java.nio.ByteBuffer.allocateDirect(4)))
    }

    @Test
    fun `maxRawBytes follows the canvas pixels`() {
        assertEquals(2400 * 1600 * 3, regionMaxRawBytes(2400, 1600))
        assertEquals(0, regionMaxRawBytes(0, 1600))
        assertEquals(Int.MAX_VALUE, regionMaxRawBytes(50_000, 50_000))
    }
}
