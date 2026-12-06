package com.andresmarpz.sidetab

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class StillBookTest {

    private fun book(width: Int = 128, height: Int = 64) = StillBook().apply { reset(width, height) }

    private fun full() = PixelRect(0, 0, 128, 64)

    @Test
    fun `a still older than a dirty does not settle`() {
        val subject = book()
        subject.onDirty(200L, listOf(full()))

        val result = subject.onStill(0, 0, 128, 64, 100L)

        assertArrayEquals(IntArray(0), result.settle)
        assertArrayEquals(intArrayOf(0, 1), result.clear)
        assertEquals(0, subject.settledCount)
        // The blocks are already clear, so the presented dirty does not clear them again.
        assertArrayEquals(IntArray(0), subject.onPresented(200L))
    }

    @Test
    fun `a dirty older than a still does not clear`() {
        val subject = book()
        subject.onDirty(100L, listOf(full()))

        val result = subject.onStill(0, 0, 128, 64, 200L)

        assertArrayEquals(intArrayOf(0, 1), result.settle)
        assertArrayEquals(IntArray(0), result.clear)
        assertEquals(2, subject.settledCount)
        assertArrayEquals(IntArray(0), subject.onPresented(100L))
        assertEquals(2, subject.settledCount)
    }

    @Test
    fun `onPresented clears in pts order and only blocks with an older still`() {
        val subject = book()
        subject.onStill(0, 0, 64, 64, 150L)
        subject.onStill(64, 0, 64, 64, 400L)
        subject.onDirty(100L, listOf(full()))
        subject.onDirty(300L, listOf(full()))

        assertArrayEquals(IntArray(0), subject.onPresented(200L))
        assertEquals(2, subject.settledCount)

        assertArrayEquals(intArrayOf(0), subject.onPresented(300L))
        assertEquals(1, subject.settledCount)
        assertFalse(subject.hasPending)
    }

    @Test
    fun `overflow past 512 pending clears the oldest`() {
        val subject = book()
        subject.onStill(0, 0, 64, 64, 100L)
        subject.onStill(64, 0, 64, 64, 900L)
        for (pts in 401L..912L) subject.onDirty(pts, listOf(full()))
        assertTrue(subject.hasPending)

        val cleared = subject.onDirty(913L, listOf(full()))

        assertArrayEquals(intArrayOf(0), cleared)
        assertEquals(1, subject.settledCount)
        assertArrayEquals(intArrayOf(1), subject.onPresented(913L))
        assertEquals(0, subject.settledCount)
    }

    @Test
    fun `reset clears the blocks, the dirties and the pending updates`() {
        val subject = book()
        subject.onStill(0, 0, 128, 64, 100L)
        subject.onDirty(200L, listOf(full()))
        assertEquals(2, subject.settledCount)
        assertTrue(subject.hasPending)

        subject.reset(100, 70)

        assertEquals(2, subject.blocksX)
        assertEquals(2, subject.blocksY)
        assertEquals(0, subject.settledCount)
        assertFalse(subject.hasPending)
        assertArrayEquals(IntArray(0), subject.onPresented(1000L))
        assertArrayEquals(intArrayOf(0), subject.onStill(0, 0, 64, 64, 50L).settle)
    }

    @Test
    fun `a dirty the presented frame already carried clears at once`() {
        val subject = book()
        subject.onPresented(500L)
        subject.onStill(0, 0, 128, 64, 100L)

        val cleared = subject.onDirty(400L, listOf(full()))

        assertArrayEquals(intArrayOf(0, 1), cleared)
        assertEquals(0, subject.settledCount)
        assertFalse(subject.hasPending)
    }

    @Test
    fun `a still settles only the blocks a newer dirty did not touch`() {
        val subject = book()
        subject.onDirty(300L, listOf(PixelRect(64, 0, 64, 64)))

        val result = subject.onStill(0, 0, 128, 64, 200L)

        assertArrayEquals(intArrayOf(0), result.settle)
        assertArrayEquals(intArrayOf(1), result.clear)
        assertEquals(1, subject.settledCount)
    }

    @Test
    fun `a repeated still counts a block once`() {
        val subject = book()
        subject.onStill(0, 0, 128, 64, 100L)
        subject.onStill(0, 0, 128, 64, 100L)
        assertEquals(2, subject.settledCount)
    }

    @Test
    fun `a region newer than a dirty settles and an older one clears`() {
        // Edge case 2: a video frame's DIRTY (10) followed by a REGION settling the same blocks
        // (12) settles them; a later REGION with an older pts (9) shows video again.
        val subject = book()
        subject.onDirty(10L, listOf(full()))

        val newer = subject.onStill(0, 0, 128, 64, 12L)
        assertArrayEquals(intArrayOf(0, 1), newer.settle)
        assertArrayEquals(IntArray(0), newer.clear)
        assertEquals(2, subject.settledCount)

        val older = subject.onStill(0, 0, 128, 64, 9L)
        assertArrayEquals(IntArray(0), older.settle)
        assertArrayEquals(intArrayOf(0, 1), older.clear)
        assertEquals(0, subject.settledCount)
    }

    @Test
    fun `a refresh region settles every block without a video frame`() {
        // Edge case 1: the host's refresh REGION is one rect per 64 px block row, last row short.
        val subject = StillBook().apply { reset(136, 72) }
        var settled = 0
        for (y in 0 until 72 step Protocol.BLOCK) {
            val height = minOf(Protocol.BLOCK, 72 - y)
            settled += subject.onStill(0, y, 136, height, 500L).settle.size
        }
        assertEquals(subject.blocksX * subject.blocksY, settled)
        assertEquals(subject.blocksX * subject.blocksY, subject.settledCount)
    }
}
