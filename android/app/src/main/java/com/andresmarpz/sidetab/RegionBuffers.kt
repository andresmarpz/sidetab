package com.andresmarpz.sidetab

import java.nio.ByteBuffer

/**
 * A small pool of direct byte buffers of one size, allocated lazily.
 *
 * REGION decoding needs an RGBA target the native side writes straight into; three of them let a
 * new REGION decode while one is uploading. [acquire] returns null instead of throwing when the
 * heap or the pool is exhausted, which the compositor turns into a refresh request.
 */
internal class DirectBufferPool(private val limit: Int, private val bytes: Int) {

    private val free = ArrayDeque<ByteBuffer>()
    private var allocated = 0

    /** A free buffer, a newly allocated one, or null when none is available. */
    @Synchronized
    fun acquire(): ByteBuffer? {
        free.removeLastOrNull()?.let { return it }
        if (allocated >= limit) return null
        val buffer = try {
            ByteBuffer.allocateDirect(bytes)
        } catch (t: Throwable) {
            null
        }
        if (buffer == null) return null
        allocated++
        return buffer
    }

    /** Returns [buffer] for reuse. A duplicate release is ignored once the pool is full. */
    @Synchronized
    fun release(buffer: ByteBuffer) {
        if (free.size < limit) free.addLast(buffer)
    }

    /** Buffers allocated so far, for tests and the stats overlay. */
    @get:Synchronized
    val allocatedCount: Int
        get() = allocated
}

/** Byte offset of each rect's RGBA pixels in the decoded buffer, in rect order. */
internal fun regionOffsets(rects: List<PixelRect>): IntArray {
    val offsets = IntArray(rects.size)
    var at = 0
    for (index in rects.indices) {
        offsets[index] = at
        at += rects[index].width * rects[index].height * 4
    }
    return offsets
}
