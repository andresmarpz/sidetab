package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class InputQueueTest {

    private fun drain(queue: InputQueue): List<String> {
        val out = InputSlot()
        val items = mutableListOf<String>()
        while (queue.poll(out)) {
            items.add(
                when (out.type) {
                    InputQueue.TYPE_POINTER -> "p${out.phase}:${out.x},${out.y}@${out.timeNanos}"
                    InputQueue.TYPE_SCROLL -> "s:${out.x},${out.y}@${out.timeNanos}"
                    else -> "r:${out.x},${out.y}@${out.timeNanos}"
                },
            )
        }
        return items
    }

    @Test
    fun `adjacent moves merge into the newest one`() {
        val queue = InputQueue()
        queue.enqueuePointer(0, 0.1f, 0.1f, 10L)
        queue.enqueuePointer(1, 0.2f, 0.2f, 20L)
        queue.enqueuePointer(1, 0.3f, 0.3f, 30L)
        queue.enqueuePointer(1, 0.4f, 0.4f, 40L)
        queue.enqueuePointer(2, 0.4f, 0.4f, 50L)
        assertEquals(
            listOf("p0:0.1,0.1@10", "p1:0.4,0.4@40", "p2:0.4,0.4@50"),
            drain(queue),
        )
    }

    @Test
    fun `moves on both sides of a control event stay separate`() {
        val queue = InputQueue()
        queue.enqueuePointer(1, 0.1f, 0.1f, 10L)
        queue.enqueueScroll(2f, -1f, 20L)
        queue.enqueuePointer(1, 0.2f, 0.2f, 30L)
        queue.enqueuePointer(1, 0.3f, 0.3f, 40L)
        queue.enqueuePointer(1, 0.9f, 0.9f, 50L)
        assertEquals(
            listOf("p1:0.1,0.1@10", "s:2.0,-1.0@20", "p1:0.9,0.9@50"),
            drain(queue),
        )
    }

    @Test
    fun `down up and right click are never merged or lost`() {
        val queue = InputQueue(4)
        queue.enqueuePointer(0, 0.5f, 0.5f, 1L)
        queue.enqueuePointer(2, 0.5f, 0.5f, 2L)
        queue.enqueueRightClick(0.5f, 0.5f, 3L)
        queue.enqueuePointer(0, 0.2f, 0.2f, 4L)
        queue.enqueuePointer(1, 0.25f, 0.25f, 5L)
        queue.enqueuePointer(1, 0.3f, 0.3f, 6L)
        queue.enqueuePointer(2, 0.3f, 0.3f, 7L)
        assertEquals(
            listOf(
                "p0:0.5,0.5@1",
                "p2:0.5,0.5@2",
                "r:0.5,0.5@3",
                "p0:0.2,0.2@4",
                "p1:0.3,0.3@6",
                "p2:0.3,0.3@7",
            ),
            drain(queue),
        )
    }

    @Test
    fun `adjacent scroll sums merge without losing the total`() {
        val queue = InputQueue()
        queue.enqueueScroll(0f, 3f, 1L)
        queue.enqueueScroll(1f, -1f, 2L)
        queue.enqueuePointer(0, 0.5f, 0.5f, 3L)
        queue.enqueueScroll(0f, 4f, 4L)
        queue.enqueueScroll(0f, 4f, 5L)
        assertEquals(
            listOf("s:1.0,2.0@2", "p0:0.5,0.5@3", "s:0.0,8.0@5"),
            drain(queue),
        )
    }

    @Test
    fun `zero scroll is skipped`() {
        val queue = InputQueue()
        queue.enqueueScroll(0f, 0f, 1L)
        assertTrue(queue.isEmpty())
        assertFalse(queue.poll(InputSlot()))
    }

    @Test
    fun `ring wraps and grows without losing order`() {
        val queue = InputQueue(16)
        for (i in 0 until 10) {
            queue.enqueuePointer(0, i.toFloat(), 0f, i.toLong())
            queue.enqueuePointer(2, i.toFloat(), 0f, i.toLong() + 100L)
        }
        val first = InputSlot()
        assertTrue(queue.poll(first))
        assertEquals(0f, first.x, 0f)
        for (i in 1 until 4) {
            queue.enqueuePointer(0, 100f + i, 1f, 1000L + i)
            queue.enqueuePointer(2, 100f + i, 1f, 2000L + i)
        }
        val items = drain(queue)
        assertEquals(20 - 1 + 6, items.size)
        assertEquals("p2:0.0,0.0@100", items[0])
        assertEquals("p2:103.0,1.0@2003", items.last())
    }
}
