package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Test

class CanvasCompositorTest {

    private val none = Long.MIN_VALUE

    @Test
    fun `a tile newer than the scaled frame is drawn`() {
        assertEquals(REGION_TILE, regionSource(hasTile = true, tilePts = 200L, hasScaled = true, scaledPts = 100L))
    }

    @Test
    fun `a tile that is not newer leaves the scaled base`() {
        assertEquals(REGION_SCALED, regionSource(true, 100L, true, 100L))
        assertEquals(REGION_SCALED, regionSource(true, 50L, true, 100L))
    }

    @Test
    fun `the scaled frame shows before any tile frame arrives`() {
        assertEquals(REGION_SCALED, regionSource(false, none, true, 100L))
    }

    @Test
    fun `a tile alone is drawn`() {
        assertEquals(REGION_TILE, regionSource(true, 100L, false, none))
    }

    @Test
    fun `a region with no source is black`() {
        assertEquals(REGION_BLACK, regionSource(false, none, false, none))
        assertEquals(REGION_BLACK, regionSource(true, none, false, none))
    }

    @Test
    fun `fade starts at zero, is half at half time and clamps at 255`() {
        assertEquals(0, fadeValue(startMs = 1000L, nowMs = 1000L, fadeMs = 100L))
        assertEquals(0, fadeValue(1000L, 990L, 100L))
        assertEquals(127, fadeValue(1000L, 1050L, 100L))
        assertEquals(255, fadeValue(1000L, 1100L, 100L))
        assertEquals(255, fadeValue(1000L, 2000L, 100L))
    }

    @Test
    fun `a zero fade shows the still at once`() {
        assertEquals(255, fadeValue(1000L, 1000L, 0L))
    }

    @Test
    fun `front is only allowed for small lossless updates`() {
        org.junit.Assert.assertTrue(frontAllowed(false, 64L * 64L, 960_000L))
        org.junit.Assert.assertFalse(frontAllowed(false, 960_001L, 960_000L))
        org.junit.Assert.assertFalse(frontAllowed(true, 64L * 64L, 960_000L))
    }
}
