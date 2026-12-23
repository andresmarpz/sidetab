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
    fun `a batch of history samples arrives complete on an idle socket`() {
        val queue = InputQueue()
        queue.enqueuePointer(0, 0f, 0f, 0L)
        for (i in 1..30) queue.enqueuePointer(1, i.toFloat(), 0f, i.toLong())
        queue.enqueuePointer(2, 30f, 0f, 31L)
        assertEquals(
            listOf("p0:0.0,0.0@0") + (1..30).map { "p1:$it.0,0.0@$it" } + "p2:30.0,0.0@31",
            drain(queue),
        )
    }

    @Test
    fun `moves merge into the newest one only when the socket is behind`() {
        val queue = InputQueue()
        for (i in 1..100) queue.enqueuePointer(1, i.toFloat(), 0f, i.toLong())
        assertEquals(InputQueue.MERGE_BEHIND, queue.size())
        val items = drain(queue)
        assertEquals("p1:31.0,0.0@31", items[InputQueue.MERGE_BEHIND - 2])
        assertEquals("p1:100.0,0.0@100", items.last())
    }

    @Test
    fun `down up and right click are never merged or lost while behind`() {
        val queue = InputQueue(4)
        for (i in 1..InputQueue.MERGE_BEHIND) queue.enqueuePointer(1, i.toFloat(), 0f, i.toLong())
        queue.enqueuePointer(2, 1f, 1f, 100L)
        queue.enqueueRightClick(2f, 2f, 101L)
        queue.enqueuePointer(0, 3f, 3f, 102L)
        queue.enqueuePointer(1, 4f, 4f, 103L)
        queue.enqueuePointer(1, 5f, 5f, 104L)
        queue.enqueuePointer(2, 5f, 5f, 105L)
        assertEquals(
            listOf(
                "p2:1.0,1.0@100",
                "r:2.0,2.0@101",
                "p0:3.0,3.0@102",
                "p1:5.0,5.0@104",
                "p2:5.0,5.0@105",
            ),
            drain(queue).drop(InputQueue.MERGE_BEHIND),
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
