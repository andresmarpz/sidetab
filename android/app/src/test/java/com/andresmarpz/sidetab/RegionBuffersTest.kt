package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** The RGBA decode pool and the per-rect pixel offsets (CanvasCompositor §5.5). */
class RegionBuffersTest {

    @Test
    fun `the pool allocates lazily up to its limit`() {
        val pool = DirectBufferPool(limit = 3, bytes = 16)
        assertEquals(0, pool.allocatedCount)
        val first = pool.acquire()
        assertNotNull(first)
        assertEquals(16, first!!.capacity())
        assertEquals(1, pool.allocatedCount)

        val second = pool.acquire()
        val third = pool.acquire()
        assertNotNull(second)
        assertNotNull(third)
        assertEquals(3, pool.allocatedCount)
        assertNull("a fourth buffer would exceed the pool", pool.acquire())
    }

    @Test
    fun `a released buffer comes back instead of a new allocation`() {
        val pool = DirectBufferPool(limit = 1, bytes = 8)
        val buffer = pool.acquire()!!
        assertNull(pool.acquire())
        pool.release(buffer)
        assertEquals(1, pool.allocatedCount)
        assertTrue(pool.acquire() === buffer)
    }

    @Test
    fun `a duplicate release does not grow the pool`() {
        val pool = DirectBufferPool(limit = 2, bytes = 8)
        val buffer = pool.acquire()!!
        pool.release(buffer)
        pool.release(buffer)
        assertTrue(pool.acquire() === buffer)
        assertTrue(pool.acquire() === buffer)
    }

    @Test
    fun `offsets are cumulative RGBA sizes in rect order`() {
        val offsets = regionOffsets(
            listOf(
                PixelRect(0, 0, 64, 64),
                PixelRect(64, 0, 128, 64),
                PixelRect(0, 64, 64, 8),
            ),
        )
        assertEquals(64 * 64 * 4, offsets[1])
        assertEquals(64 * 64 * 4 + 128 * 64 * 4, offsets[2])
    }

    @Test
    fun `an empty rect list has no offsets`() {
        assertEquals(0, regionOffsets(emptyList()).size)
    }

    @Test
    fun `stacked rects of the same width become one upload`() {
        val rects = listOf(
            PixelRect(64, 0, 64, 8),
            PixelRect(64, 8, 64, 16),
            PixelRect(64, 24, 64, 8),
            PixelRect(128, 0, 64, 8),
        )
        val merged = mergeVerticalUploads(rects, regionOffsets(rects))
        assertEquals(2, merged.size)
        assertEquals(64, merged[0].x)
        assertEquals(0, merged[0].y)
        assertEquals(32, merged[0].height)
        assertEquals(0, merged[0].offset)
        assertEquals(128, merged[1].x)
        assertEquals(64 * 32 * 4, merged[1].offset)
    }

    @Test
    fun `a gap or different width stops a vertical merge`() {
        val rects = listOf(
            PixelRect(0, 0, 64, 64),
            PixelRect(0, 72, 64, 64),
            PixelRect(0, 144, 64, 8),
            PixelRect(0, 152, 32, 8),
        )
        val merged = mergeVerticalUploads(rects, regionOffsets(rects))
        assertEquals(4, merged.size)
        assertEquals(listOf(64, 64, 8, 8), merged.map { it.height })
    }
}
