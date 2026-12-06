package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Test

class ScaledLadderTest {

    @Test
    fun `three by two screen on a 1080p decoder`() {
        val ladder = DecoderCaps.ladderFor(2400, 1600, 1920, 1088) { width, height ->
            width % 16 == 0 && height % 16 == 0
        }
        assertEquals(
            listOf(1632 to 1088, 1440 to 960, 1200 to 800),
            ladder,
        )
    }

    @Test
    fun `sixteen by ten screen on a decoder capped at 1920 by 1088`() {
        val ladder = DecoderCaps.ladderFor(2560, 1600, 1920, 1088) { width, height ->
            width % 64 == 0 && height % 16 == 0
        }
        assertEquals(
            listOf(1664 to 1040, 1408 to 880, 1280 to 800),
            ladder,
        )
    }
}
