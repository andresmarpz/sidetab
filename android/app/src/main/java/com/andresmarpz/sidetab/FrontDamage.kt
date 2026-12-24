package com.andresmarpz.sidetab

/**
 * The blocks of the offscreen canvas that changed since the last front-buffer copy (spec 02 §5.2).
 * Rectangles are in canvas pixels with the origin at the top-left, like every wire rectangle; the
 * compositor flips them for GL.
 *
 * Merging keeps row runs and joins runs that repeat on the next row, the same shape the Mac's
 * BlockMask sends, so one damaged block still costs one small scissored quad.
 */
internal class FrontDamage(private val widthPx: Int, private val heightPx: Int) {

    val blocksX = (widthPx + Protocol.BLOCK - 1) / Protocol.BLOCK
    val blocksY = (heightPx + Protocol.BLOCK - 1) / Protocol.BLOCK

    private val bits = BooleanArray(blocksX * blocksY)

    val isEmpty: Boolean
        get() {
            for (bit in bits) if (bit) return false
            return true
        }

    fun clear() {
        java.util.Arrays.fill(bits, false)
    }

    /** Damaged blocks. */
    fun count(): Int = bits.count { it }

    fun addBlock(index: Int) {
        if (index in bits.indices) bits[index] = true
    }

    /** Every block the rectangle touches, clamped to the canvas. */
    fun addRect(x: Int, y: Int, width: Int, height: Int) {
        val left = maxOf(x, 0)
        val top = maxOf(y, 0)
        val right = minOf(x + width, widthPx)
        val bottom = minOf(y + height, heightPx)
        if (left >= right || top >= bottom) return
        for (row in top / Protocol.BLOCK..(bottom - 1) / Protocol.BLOCK) {
            for (column in left / Protocol.BLOCK..(right - 1) / Protocol.BLOCK) {
                bits[row * blocksX + column] = true
            }
        }
    }

    /** Every block whose mask is below 255: the video shows through there after this draw. */
    fun addUnsettled(mask: ByteArray) {
        for (index in 0 until minOf(mask.size, bits.size)) {
            if (mask[index].toInt() and 0xFF < 255) bits[index] = true
        }
    }

    fun mergedRects(): List<PixelRect> {
        val finished = ArrayList<Run>()
        var active = ArrayList<Run>()

        for (row in 0 until blocksY) {
            val nextActive = ArrayList<Run>(active.size)
            var column = 0
            while (column < blocksX) {
                while (column < blocksX && !bits[row * blocksX + column]) column++
                if (column >= blocksX) break
                val start = column
                while (column < blocksX && bits[row * blocksX + column]) column++
                val end = column

                val match = active.indexOfFirst { it.columns == IntRange(start, end - 1) && it.rowEnd == row }
                if (match >= 0) {
                    val run = active.removeAt(match)
                    run.rowEnd = row + 1
                    nextActive.add(run)
                } else {
                    nextActive.add(Run(IntRange(start, end - 1), row, row + 1))
                }
            }
            finished.addAll(active)
            active = nextActive
        }
        finished.addAll(active)

        return finished.map { run ->
            val x = run.columns.first * Protocol.BLOCK
            val y = run.rowStart * Protocol.BLOCK
            val right = minOf((run.columns.last + 1) * Protocol.BLOCK, widthPx)
            val bottom = minOf(run.rowEnd * Protocol.BLOCK, heightPx)
            PixelRect(x, y, right - x, bottom - y)
        }
    }

    private class Run(
        val columns: IntRange,
        val rowStart: Int,
        var rowEnd: Int,
    )
}
