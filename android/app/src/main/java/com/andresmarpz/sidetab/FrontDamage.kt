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

    fun addBlock(index: Int) {
        if (index in bits.indices) bits[index] = true
    }

    /** Number of damaged blocks, for the front large-damage fallback. */
    fun damagedBlocks(): Int {
        var count = 0
        for (bit in bits) if (bit) count++
        return count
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
        val out = RectList()
        mergeInto(out)
        return out.toList()
    }

    fun mergeInto(out: RectList) = mergeBitsInto(bits, widthPx, heightPx, blocksX, blocksY, out)

    companion object {
        /** Merges [bits] on the 64 px block grid into disjoint pixel rectangles. */
        fun mergeBitsInto(
            bits: BooleanArray,
            widthPx: Int,
            heightPx: Int,
            blocksX: Int,
            blocksY: Int,
            out: RectList,
        ) {
            out.clear()
            val visited = out.visitedFor(blocksX * blocksY)
            for (row in 0 until blocksY) {
                var column = 0
                while (column < blocksX) {
                    val base = row * blocksX + column
                    if (!bits[base] || visited[base]) {
                        column++
                        continue
                    }
                    val start = column
                    while (column < blocksX) {
                        val index = row * blocksX + column
                        if (!bits[index] || visited[index]) break
                        column++
                    }
                    var height = 1
                    while (row + height < blocksY) {
                        var complete = true
                        for (x in start until column) {
                            val index = (row + height) * blocksX + x
                            if (!bits[index] || visited[index]) {
                                complete = false
                                break
                            }
                        }
                        if (!complete) break
                        height++
                    }
                    for (y in row until row + height) {
                        for (x in start until column) visited[y * blocksX + x] = true
                    }
                    val x = start * Protocol.BLOCK
                    val y = row * Protocol.BLOCK
                    val right = minOf(column * Protocol.BLOCK, widthPx)
                    val bottom = minOf((row + height) * Protocol.BLOCK, heightPx)
                    out.add(x, y, right - x, bottom - y)
                }
            }
        }
    }
}

/** Reusable rectangle list, so the frame path does not allocate rectangles. */
internal class RectList(capacity: Int = 256) {
    private var xs = IntArray(capacity)
    private var ys = IntArray(capacity)
    private var ws = IntArray(capacity)
    private var hs = IntArray(capacity)
    private var visited = BooleanArray(0)
    var size = 0
        private set

    fun clear() {
        size = 0
    }

    fun visitedFor(count: Int): BooleanArray {
        if (visited.size < count) visited = BooleanArray(count)
        java.util.Arrays.fill(visited, 0, count, false)
        return visited
    }

    fun add(x: Int, y: Int, width: Int, height: Int) {
        if (size == xs.size) {
            val next = xs.size * 2
            xs = xs.copyOf(next)
            ys = ys.copyOf(next)
            ws = ws.copyOf(next)
            hs = hs.copyOf(next)
        }
        xs[size] = x
        ys[size] = y
        ws[size] = width
        hs[size] = height
        size++
    }

    fun x(index: Int): Int = xs[index]
    fun y(index: Int): Int = ys[index]
    fun width(index: Int): Int = ws[index]
    fun height(index: Int): Int = hs[index]

    fun toList(): List<PixelRect> = List(size) { PixelRect(xs[it], ys[it], ws[it], hs[it]) }
}
