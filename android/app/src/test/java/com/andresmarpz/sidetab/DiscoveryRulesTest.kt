package com.andresmarpz.sidetab

import java.net.InetAddress
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class DiscoveryRulesTest {

    private fun pick(options: List<String>, cooldown: Map<String, Long>, now: Long = 1_000L) =
        DiscoveryRules.pick(options, { it }, cooldown, now)

    @Test
    fun `pick prefers the first option with no cooldown`() {
        val options = listOf("c1", "c2", "last")
        assertEquals("c1", pick(options, emptyMap()))
        assertEquals("c2", pick(options, mapOf("c1" to 5_000L)))
        assertEquals("last", pick(options, mapOf("c1" to 5_000L, "c2" to 6_000L)))
    }

    @Test
    fun `pick falls back to the cooldown that ends first`() {
        val options = listOf("c1", "c2", "last")
        val cooldown = mapOf("c1" to 9_000L, "c2" to 5_000L, "last" to 7_000L)
        assertEquals("c2", pick(options, cooldown))
    }

    @Test
    fun `an expired cooldown does not count`() {
        assertEquals("c1", pick(listOf("c1", "c2"), mapOf("c1" to 1_000L)))
    }

    @Test
    fun `pick of an empty list is null`() {
        assertNull(pick(emptyList(), emptyMap()))
    }

    @Test
    fun `valid ports`() {
        assertFalse(DiscoveryRules.validPort(0))
        assertTrue(DiscoveryRules.validPort(1))
        assertTrue(DiscoveryRules.validPort(65535))
        assertFalse(DiscoveryRules.validPort(65536))
        assertFalse(DiscoveryRules.validPort(-1))
    }

    @Test
    fun `usable addresses exclude loopback multicast and unspecified`() {
        assertFalse(DiscoveryRules.usableAddress(InetAddress.getByName("127.0.0.1")))
        assertFalse(DiscoveryRules.usableAddress(InetAddress.getByName("::1")))
        assertFalse(DiscoveryRules.usableAddress(InetAddress.getByName("224.0.0.251")))
        assertFalse(DiscoveryRules.usableAddress(InetAddress.getByName("0.0.0.0")))
        assertTrue(DiscoveryRules.usableAddress(InetAddress.getByName("192.168.1.20")))
        assertTrue(DiscoveryRules.usableAddress(InetAddress.getByName("fe80::1")))
    }

    @Test
    fun `sanitize drops controls and bidi overrides`() {
        assertEquals("ab", DiscoveryRules.sanitizeName("a\u0000\u202e\u2066b"))
        assertEquals("", DiscoveryRules.sanitizeName("\u0000"))
        assertEquals("", DiscoveryRules.sanitizeName("\n"))
        assertEquals("", DiscoveryRules.sanitizeName("\u202e"))
        assertEquals("", DiscoveryRules.sanitizeName("\u2066"))
        // C1 control, ALM, zero-width space/joiner, BOM.
        assertEquals("ab", DiscoveryRules.sanitizeName("a\u0085\u061c\u200b\u200d\ufeffb"))
    }

    @Test
    fun `sanitize collapses whitespace`() {
        assertEquals("a b", DiscoveryRules.sanitizeName("a \t\n b"))
        assertEquals("a b", DiscoveryRules.sanitizeName("  a   b  "))
    }

    @Test
    fun `sanitize truncates to 64 code points without splitting emoji`() {
        val long = DiscoveryRules.sanitizeName("a".repeat(200))
        assertEquals(64, long.length)

        val emoji = DiscoveryRules.sanitizeName("😀".repeat(200))
        assertEquals(64, emoji.codePointCount(0, emoji.length))
        assertEquals(128, emoji.length)
    }

    @Test
    fun `nsd keys include the endpoint`() {
        assertNotEquals(
            DiscoveryRules.nsdKey("Same", "10.0.0.1", 7878),
            DiscoveryRules.nsdKey("Same", "10.0.0.2", 7878),
        )
    }
}
