package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Test

class PresentedAckTest {

    @Test
    fun `a hybrid ack carries the pts and the tablet times`() {
        val message = presentedAckFor(hybrid = true, ptsUs = 900L, tabletUs = 12_000L, decodeUs = 3_400L)
        assertEquals(Protocol.PRESENTED_ACK, message.type)
        assertEquals(16, message.payload.size)
        assertEquals(900L, readLong(message.payload, 0))
        assertEquals(12_000L, readU32(message.payload, 8))
        assertEquals(3_400L, readU32(message.payload, 12))
    }

    @Test
    fun `a classic ack carries only the pts`() {
        val message = presentedAckFor(hybrid = false, ptsUs = 900L, tabletUs = 12_000L, decodeUs = 3_400L)
        assertEquals(Protocol.PRESENTED_ACK, message.type)
        assertEquals(8, message.payload.size)
        assertEquals(900L, readLong(message.payload, 0))
    }

    @Test
    fun `a hybrid ack saturates a negative wait to zero`() {
        val message = presentedAckFor(hybrid = true, ptsUs = 1L, tabletUs = -20L, decodeUs = 5L)
        assertEquals(0L, readU32(message.payload, 8))
        assertEquals(5L, readU32(message.payload, 12))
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
