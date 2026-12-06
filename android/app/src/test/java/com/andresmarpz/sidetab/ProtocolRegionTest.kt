package com.andresmarpz.sidetab

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.File

/** REGION parsing against docs/test-vectors/regions-v1.json (spec §3.1 and §8). */
class ProtocolRegionTest {

    private val vectors: JSONObject by lazy {
        JSONObject(findVectors().readText(Charsets.UTF_8))
    }

    private fun findVectors(): File {
        var dir: File? = File(System.getProperty("user.dir") ?: ".").absoluteFile
        while (dir != null) {
            val candidate = File(dir, "docs/test-vectors/regions-v1.json")
            if (candidate.isFile) return candidate
            dir = dir.parentFile
        }
        fail("regions-v1.json not found from ${System.getProperty("user.dir")}")
        throw IllegalStateException()
    }

    private fun hex(value: String): ByteArray {
        require(value.length % 2 == 0) { "odd hex length" }
        return ByteArray(value.length / 2) {
            ((Character.digit(value[it * 2], 16) shl 4) or
                Character.digit(value[it * 2 + 1], 16)).toByte()
        }
    }

    private fun parse(entry: JSONObject, copyEnabled: Boolean = false): RegionUpdate {
        val payload = hex(entry.getString("payloadHex"))
        val width = entry.getInt("canvasW")
        val height = entry.getInt("canvasH")
        return Protocol.parseRegion(
            payload,
            payload.size,
            width,
            height,
            regionMaxRawBytes(width, height),
            copyEnabled = copyEnabled,
        )
    }

    @Test
    fun `every message parses with its rects and chunks`() {
        for (key in listOf("messages", "zstdMessages", "lz4Messages")) {
            val list = vectors.getJSONArray(key)
            assertTrue("$key is empty", list.length() > 0)
            for (index in 0 until list.length()) {
                val entry = list.getJSONObject(index)
                val name = entry.getString("name")
                val update = try {
                    parse(entry)
                } catch (t: Protocol.Malformed) {
                    fail("$key $name: ${t.message}")
                    throw t
                }
                assertEquals(name, entry.getLong("ptsUs"), update.ptsUs)
                assertEquals(name, entry.getInt("codec"), update.codec)
                assertEquals(name, (entry.getInt("flags") and Protocol.REGION_FLAG_REFRESH) != 0, update.refresh)
                assertEquals(name, entry.getInt("rawBytes"), update.rawBytes)
                val rects = entry.getJSONArray("rects")
                assertEquals(name, rects.length(), update.rects.size)
                for (r in 0 until rects.length()) {
                    val values = rects.getJSONArray(r)
                    val expected = PixelRect(
                        values.getInt(0),
                        values.getInt(1),
                        values.getInt(2),
                        values.getInt(3),
                    )
                    assertEquals("$name rect $r", expected, update.rects[r])
                }
                assertEquals("$name chunk pair count", 0, update.chunks.size % 2)
                var compBytes = 0L
                for (c in 0 until update.chunks.size / 2) {
                    compBytes += update.chunks[c * 2 + 1].toLong()
                }
                val payload = hex(entry.getString("payloadHex"))
                assertEquals(
                    "$name data length",
                    compBytes,
                    (payload.size - update.dataOffset).toLong(),
                )
                assertEquals(
                    "$name data offset",
                    12 + 8 * update.rects.size + 2 + 8 * (update.chunks.size / 2),
                    update.dataOffset,
                )
            }
        }
    }

    @Test
    fun `every parse-stage invalid payload is rejected`() {
        val list = vectors.getJSONArray("invalid")
        var checked = 0
        for (index in 0 until list.length()) {
            val entry = list.getJSONObject(index)
            if (entry.getString("stage") != "parse") continue
            val payload = hex(entry.getString("payloadHex"))
            val width = entry.getInt("canvasW")
            val height = entry.getInt("canvasH")
            try {
                Protocol.parseRegion(
                    payload,
                    payload.size,
                    width,
                    height,
                    entry.getInt("maxRawBytes"),
                )
                fail("${entry.getString("name")} parsed but must be rejected")
            } catch (_: Protocol.Malformed) {
                checked++
            }
        }
        assertTrue("no parse-stage invalid vectors", checked > 0)
    }

    @Test
    fun `decode-stage invalid payloads parse but fail in the native decoder`() {
        val list = vectors.getJSONArray("invalid")
        var checked = 0
        for (index in 0 until list.length()) {
            val entry = list.getJSONObject(index)
            if (entry.getString("stage") != "decode") continue
            val update = try {
                parse(entry)
            } catch (t: Protocol.Malformed) {
                fail("${entry.getString("name")} must parse: ${t.message}")
                throw t
            }
            assertNotNull(update)
            if (RegionCodec.available) {
                val payload = hex(entry.getString("payloadHex"))
                val target = java.nio.ByteBuffer.allocateDirect(update.rawBytes / 3 * 4)
                val written = RegionCodec.decode(
                    update.codec,
                    payload,
                    update.dataOffset,
                    payload.size - update.dataOffset,
                    update.chunks,
                    target,
                )
                assertTrue("${entry.getString("name")} decoded", written < 0)
            }
            checked++
        }
        assertTrue("no decode-stage invalid vectors", checked > 0)
    }

    @Test
    fun `a truncated header is rejected`() {
        try {
            Protocol.parseRegion(ByteArray(11), 11, 192, 128, 73_728)
            fail("an 11-byte REGION parsed")
        } catch (_: Protocol.Malformed) {
        }
    }

    @Test
    fun `a region with no configured canvas is rejected`() {
        val payload = hex(vectors.getJSONArray("messages").getJSONObject(0).getString("payloadHex"))
        try {
            Protocol.parseRegion(payload, payload.size, 0, 0, 0)
            fail("a REGION before CONFIG parsed")
        } catch (_: Protocol.Malformed) {
        }
    }

    @Test
    fun `the refresh flag is read from the payload`() {
        val list = vectors.getJSONArray("messages")
        var seenRefresh = false
        var seenIncremental = false
        for (index in 0 until list.length()) {
            val update = parse(list.getJSONObject(index))
            if (update.refresh) seenRefresh = true else seenIncremental = true
        }
        assertTrue(seenRefresh)
        assertTrue(seenIncremental)
        assertFalse(parse(list.getJSONObject(1)).rects.isEmpty())
    }

    @Test
    fun `copy messages parse and apply to the expected canvas`() {
        val list = vectors.getJSONArray("copyMessages")
        assertTrue("copyMessages is empty", list.length() > 0)
        for (index in 0 until list.length()) {
            val entry = list.getJSONObject(index)
            val name = entry.getString("name")
            val payload = hex(entry.getString("payloadHex"))
            val width = entry.getInt("canvasW")
            val height = entry.getInt("canvasH")
            val update = try {
                parse(entry, copyEnabled = true)
            } catch (t: Protocol.Malformed) {
                fail("copyMessages $name: ${t.message}")
                throw t
            }
            assertEquals(name, entry.getLong("ptsUs"), update.ptsUs)
            assertEquals(name, entry.getInt("codec"), update.codec)
            assertEquals(name, entry.getInt("rawBytes"), update.rawBytes)
            assertEquals(name, (entry.getInt("flags") and Protocol.REGION_FLAG_COPIES) != 0, update.copies.isNotEmpty())
            val copies = entry.getJSONArray("copies")
            assertEquals(name, copies.length(), update.copies.size)
            for (c in 0 until copies.length()) {
                val values = copies.getJSONArray(c)
                assertEquals(
                    "$name copy $c",
                    RegionCopy(
                        values.getInt(0),
                        values.getInt(1),
                        values.getInt(2),
                        values.getInt(3),
                        values.getInt(4),
                        values.getInt(5),
                    ),
                    update.copies[c],
                )
            }
            val rects = entry.getJSONArray("rects")
            assertEquals(name, rects.length(), update.rects.size)
            for (r in 0 until rects.length()) {
                val values = rects.getJSONArray(r)
                assertEquals(
                    "$name rect $r",
                    PixelRect(values.getInt(0), values.getInt(1), values.getInt(2), values.getInt(3)),
                    update.rects[r],
                )
            }
            // Every copyMessages vector is raw codec, so the payload bytes are the rect pixels.
            val rgb = payload.copyOfRange(update.dataOffset, payload.size)
            assertEquals(name, entry.getString("rgbaSha256"), sha256(RegionCopyApply.rgba(rgb)))
            val canvas = RegionCopyApply.apply(
                RegionCopyApply.patternCanvas(width, height),
                width,
                update.copies,
                update.rects,
                rgb,
            )
            assertEquals(name, entry.getString("canvasRgbaSha256"), sha256(RegionCopyApply.rgba(canvas)))
        }
    }

    @Test
    fun `every copy invalid payload is rejected`() {
        val list = vectors.getJSONArray("copyInvalid")
        assertTrue("copyInvalid is empty", list.length() > 0)
        for (index in 0 until list.length()) {
            val entry = list.getJSONObject(index)
            val name = entry.getString("name")
            val payload = hex(entry.getString("payloadHex"))
            try {
                Protocol.parseRegion(
                    payload,
                    payload.size,
                    entry.getInt("canvasW"),
                    entry.getInt("canvasH"),
                    entry.getInt("maxRawBytes"),
                    copyEnabled = entry.getBoolean("copyEnabled"),
                )
                fail("$name parsed but must be rejected")
            } catch (_: Protocol.Malformed) {
            }
        }
    }

    @Test
    fun `block-aligned messages also parse with copy negotiated`() {
        for (key in listOf("messages", "zstdMessages", "lz4Messages")) {
            val list = vectors.getJSONArray(key)
            for (index in 0 until list.length()) {
                val entry = list.getJSONObject(index)
                val name = entry.getString("name")
                val update = try {
                    parse(entry, copyEnabled = true)
                } catch (t: Protocol.Malformed) {
                    fail("$key $name with copy: ${t.message}")
                    throw t
                }
                assertTrue("$key $name carries copies", update.copies.isEmpty())
                assertEquals(name, entry.getJSONArray("rects").length(), update.rects.size)
            }
        }
    }

    @Test
    fun `a copy message is rejected before copy is negotiated`() {
        val entry = vectors.getJSONArray("copyMessages").getJSONObject(0)
        try {
            parse(entry)
            fail("a copy message parsed without copy negotiated")
        } catch (_: Protocol.Malformed) {
        }
    }

    private fun sha256(bytes: ByteArray): String =
        java.security.MessageDigest.getInstance("SHA-256")
            .digest(bytes)
            .joinToString("") { "%02x".format(it.toInt() and 0xFF) }
}
