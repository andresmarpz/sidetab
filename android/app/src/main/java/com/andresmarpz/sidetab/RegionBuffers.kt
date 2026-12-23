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

/** One glTexSubImage2D upload: a rectangle and its RGBA byte offset in the decoded buffer. */
internal class UploadRect(
    val x: Int,
    val y: Int,
    val width: Int,
    val height: Int,
    val offset: Int,
)

/**
 * Joins consecutive rects that form a taller rectangle of the same width. Their decoded rows are
 * already adjacent in the buffer, so one glTexSubImage2D replaces several calls (each has a fixed
 * floor on the tablet GPU).
 */
internal fun mergeVerticalUploads(rects: List<PixelRect>, offsets: IntArray): List<UploadRect> {
    val out = ArrayList<UploadRect>(rects.size)
    var index = 0
    while (index < rects.size) {
        val first = rects[index]
        var height = first.height
        var next = index + 1
        while (next < rects.size) {
            val rect = rects[next]
            if (rect.x != first.x || rect.width != first.width || rect.y != first.y + height) break
            if (offsets[next] != offsets[index] + first.width * height * 4) break
            height += rect.height
            next++
        }
        out.add(UploadRect(first.x, first.y, first.width, height, offsets[index]))
        index = next
    }
    return out
}
