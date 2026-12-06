package com.andresmarpz.sidetab

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class PairUriTest {

    private val hostId = "727235892575dc68a1db851287f453e5"

    private fun ok(raw: String, allowLoopback: Boolean = false): PairUri {
        val result = PairUriParser.parse(raw, allowLoopback)
        assertTrue("expected Ok for '$raw', got $result", result is PairUriResult.Ok)
        return (result as PairUriResult.Ok).uri
    }

    @Test
    fun `valid single ipv4 uri`() {
        val uri = ok(
            "sidetab://pair?v=1&id=$hostId&n=Ada%27s%20MacBook%20Pro" +
                "&a=192.168.1.42&p=7878&t=QEFCQ0RFRkdISUpLTE1OTw",
        )
        assertEquals(hostId, uri.hostId)
        assertEquals("Ada's MacBook Pro", uri.name)
        assertEquals(listOf("192.168.1.42"), uri.addresses)
        assertEquals(7878, uri.port)
        assertEquals(16, uri.tokenBytes.size)
        assertArrayEquals(ByteArray(16) { (0x40 + it).toByte() }, uri.tokenBytes)
    }

    @Test
    fun `multi address uri with ipv4 and ipv6`() {
        val uri = ok(
            "sidetab://pair?v=1&id=$hostId&a=192.168.1.42,fd12:3456::1&t=QEFCQ0RFRkdISUpLTE1OTw",
        )
        assertEquals(listOf("192.168.1.42", "fd12:3456::1"), uri.addresses)
        assertEquals(7878, uri.port)
        assertEquals("", uri.name)
    }

    @Test
    fun `encode and decode base64url without padding round trip`() {
        val bytes = ByteArray(32) { (it * 7 + 3).toByte() }
        val text = PairUriParser.encodeBase64UrlNoPad(bytes)
        assertEquals(43, text.length)
        assertTrue(!text.contains('='))
        assertArrayEquals(bytes, PairUriParser.decodeBase64UrlNoPad(text))
    }

    @Test
    fun `unsupported version is reported`() {
        val result = PairUriParser.parse(
            "sidetab://pair?v=2&id=$hostId&a=192.168.1.42&t=QEFCQ0RFRkdISUpLTE1OTw",
        )
        assertTrue(result is PairUriResult.UnsupportedVersion)
        assertEquals(2, (result as PairUriResult.UnsupportedVersion).version)
    }

    @Test
    fun `another scheme is not sidetab`() {
        assertTrue(
            PairUriParser.parse("https://example.com/pair?v=1") is PairUriResult.NotSidetab,
        )
    }

    @Test
    fun `bad ids are refused`() {
        assertTrue(
            PairUriParser.parse(
                "sidetab://pair?v=1&id=1234&a=192.168.1.42&t=QEFCQ0RFRkdISUpLTE1OTw",
            ) is PairUriResult.Invalid,
        )
        assertTrue(
            PairUriParser.parse(
                "sidetab://pair?v=1&id=ZZZZ35892575dc68a1db851287f453e5&a=192.168.1.42&t=QEFCQ0RFRkdISUpLTE1OTw",
            ) is PairUriResult.Invalid,
        )
    }

    @Test
    fun `loopback is refused unless explicitly allowed`() {
        val raw = "sidetab://pair?v=1&id=$hostId&a=127.0.0.1&t=QEFCQ0RFRkdISUpLTE1OTw"
        assertTrue(PairUriParser.parse(raw) is PairUriResult.Invalid)
        assertEquals(listOf("127.0.0.1"), ok(raw, allowLoopback = true).addresses)
    }

    @Test
    fun `link local and malformed addresses are refused`() {
        for (address in listOf("169.254.1.1", "fe80::1", "192.168.1.999", "my-mac.local")) {
            val raw = "sidetab://pair?v=1&id=$hostId&a=$address&t=QEFCQ0RFRkdISUpLTE1OTw"
            assertTrue(
                "expected Invalid for $address",
                PairUriParser.parse(raw) is PairUriResult.Invalid,
            )
        }
    }

    @Test
    fun `bad tokens are refused`() {
        for (token in listOf("short", "QEFCQ0RFRkdISUpLTE1OTw==", "QEFCQ0RFRkdISUpLTE1OT+", "")) {
            val raw = "sidetab://pair?v=1&id=$hostId&a=192.168.1.42&t=$token"
            assertTrue(
                "expected Invalid for token '$token'",
                PairUriParser.parse(raw) is PairUriResult.Invalid,
            )
        }
    }

    @Test
    fun `missing required parameters are refused`() {
        assertTrue(
            PairUriParser.parse("sidetab://pair?a=192.168.1.42") is PairUriResult.Invalid,
        )
        assertTrue(
            PairUriParser.parse("sidetab://pair?v=1&id=$hostId&t=QEFCQ0RFRkdISUpLTE1OTw") is
                PairUriResult.Invalid,
        )
    }

    @Test
    fun `duplicate parameters are refused`() {
        val raw = "sidetab://pair?v=1&id=$hostId&id=$hostId&a=192.168.1.42&t=QEFCQ0RFRkdISUpLTE1OTw"
        assertTrue(PairUriParser.parse(raw) is PairUriResult.Invalid)
    }

    @Test
    fun `percent decoded utf8 name`() {
        val uri = ok(
            "sidetab://pair?v=1&id=$hostId&n=Caf%C3%A9%20Mac&a=192.168.1.42&t=QEFCQ0RFRkdISUpLTE1OTw",
        )
        assertEquals("Café Mac", uri.name)
    }

    @Test
    fun `bad percent escape is refused`() {
        val raw = "sidetab://pair?v=1&id=$hostId&n=bad%2&a=192.168.1.42&t=QEFCQ0RFRkdISUpLTE1OTw"
        assertTrue(PairUriParser.parse(raw) is PairUriResult.Invalid)
    }

    @Test
    fun `port out of range is refused`() {
        val raw = "sidetab://pair?v=1&id=$hostId&a=192.168.1.42&p=70000&t=QEFCQ0RFRkdISUpLTE1OTw"
        assertTrue(PairUriParser.parse(raw) is PairUriResult.Invalid)
    }

    @Test
    fun nameDropsBidiOverridesAndZeroWidthCharacters() {
        val uri = ok(
            "sidetab://pair?v=1&id=0123456789abcdef0123456789abcdef&n=Ada%E2%80%AE%E2%80%8Bs%20Mac" +
                "&a=192.168.1.42&p=7878&t=AAECAwQFBgcICQoLDA0ODw",
        )
        assertEquals("Adas Mac", uri.name)
    }
}
