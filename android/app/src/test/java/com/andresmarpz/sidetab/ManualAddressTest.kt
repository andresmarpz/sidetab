package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class ManualAddressTest {

    private fun ok(host: String, port: String = ""): ParsedAddress {
        val result = ManualAddress.parse(host, port)
        assertTrue("expected Ok for '$host' / '$port', got $result", result is AddressParseResult.Ok)
        return (result as AddressParseResult.Ok).parsed
    }

    private fun fails(host: String, port: String = "") {
        val result = ManualAddress.parse(host, port)
        assertTrue("expected Error for '$host' / '$port', got $result", result is AddressParseResult.Error)
    }

    @Test
    fun `ipv4 uses the default port`() {
        val parsed = ok("192.168.1.42")
        assertEquals("192.168.1.42", parsed.address)
        assertEquals(7878, parsed.port)
    }

    @Test
    fun `ipv4 with an embedded port`() {
        val parsed = ok("192.168.1.42:7900")
        assertEquals("192.168.1.42", parsed.address)
        assertEquals(7900, parsed.port)
    }

    @Test
    fun `bare ipv6 keeps its colons and uses the default port`() {
        val parsed = ok("fd12:3456::1")
        assertEquals("fd12:3456::1", parsed.address)
        assertEquals(7878, parsed.port)
    }

    @Test
    fun `bracketed ipv6`() {
        val parsed = ok("[fd12:3456::1]")
        assertEquals("fd12:3456::1", parsed.address)
        assertEquals(7878, parsed.port)
    }

    @Test
    fun `bracketed ipv6 with a port`() {
        val parsed = ok("[fd12:3456::1]:8100")
        assertEquals("fd12:3456::1", parsed.address)
        assertEquals(8100, parsed.port)
    }

    @Test
    fun `compressed ipv6 may end with a double colon`() {
        val parsed = ok("[2001:db8::]:9000")
        assertEquals("2001:db8::", parsed.address)
        assertEquals(9000, parsed.port)
        assertTrue(ManualAddress.isValidIpLiteral("1::"))
        assertTrue(ManualAddress.isValidIpLiteral("::ffff:192.168.0.1"))
    }

    @Test
    fun `hostname and hostname with a port`() {
        val plain = ok("my-mac.local")
        assertEquals("my-mac.local", plain.address)
        assertEquals(7878, plain.port)
        val ported = ok("my-mac.local:9000")
        assertEquals("my-mac.local", ported.address)
        assertEquals(9000, ported.port)
    }

    @Test
    fun `trailing dot on a hostname is dropped`() {
        assertEquals("my-mac.local", ok("my-mac.local.").address)
    }

    @Test
    fun `port from the field and port out of range`() {
        assertEquals(7999, ok("10.0.0.2", "7999").port)
        fails("10.0.0.2", "0")
        fails("10.0.0.2", "65536")
        fails("10.0.0.2", "abc")
    }

    @Test
    fun `loopback and unspecified addresses are refused`() {
        fails("127.0.0.1")
        fails("::1")
        fails("[::1]")
        fails("localhost")
        fails("0.0.0.0")
        fails("::")
    }

    @Test
    fun `urls are refused`() {
        fails("http://192.168.1.42")
        fails("sidetab://pair?v=1")
        fails("192.168.1.42/24")
        fails("192.168.1.42 extra")
    }

    @Test
    fun `a port in two places is an error`() {
        fails("192.168.1.42:7878", "7879")
    }

    @Test
    fun `empty input is an error`() {
        fails("")
        fails("   ")
    }

    @Test
    fun `invalid hosts are refused`() {
        fails("bad_host")
        fails("my host")
        fails("-bad-.local")
        fails("x..y")
    }

    @Test
    fun `formatHostPort brackets ipv6 only`() {
        assertEquals("192.168.1.42:7878", ManualAddress.formatHostPort("192.168.1.42", 7878))
        assertEquals("[fd12:3456::1]:7878", ManualAddress.formatHostPort("fd12:3456::1", 7878))
    }

    @Test
    fun `ip literal validation`() {
        assertTrue(ManualAddress.isValidIpLiteral("192.168.0.1"))
        assertTrue(ManualAddress.isValidIpLiteral("2001:db8::1"))
        assertTrue(ManualAddress.isValidIpLiteral("::ffff:192.168.0.1"))
        assertTrue(!ManualAddress.isValidIpLiteral("192.168.0.256"))
        assertTrue(!ManualAddress.isValidIpLiteral("2001:db8:::1"))
        assertTrue(!ManualAddress.isValidIpLiteral("my-mac.local"))
    }
}
