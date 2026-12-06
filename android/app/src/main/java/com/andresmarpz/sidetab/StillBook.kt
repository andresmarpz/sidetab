package com.andresmarpz.sidetab

import java.util.TreeMap

/** The blocks a STILL settles and the blocks it must clear, so a newer video wins there. */
class StillResult(val settle: IntArray, val clear: IntArray)

/**
 * Block bookkeeping for stills: which STILL owns each block, which DIRTY touched it last, and
 * which DIRTY updates have not reached their Surface yet. Returns the blocks whose visible state
 * changes, as blockY * blocksX + blockX, and does no drawing. Callers serialize every call.
 */
class StillBook {

    var blocksX = 0
        private set

    var blocksY = 0
        private set

    var settledCount = 0
        private set

    /** True while a DIRTY waits for the frame or set that carries it to be presented. */
    val hasPending: Boolean
        get() = pending.isNotEmpty()

    private var pictureWidth = 0
    private var pictureHeight = 0

    /** Still pts that owns each block's pixels, or [NONE] when the overlay shows video there. */
    private var stillPts = LongArray(0)

    /** Newest DIRTY pts that touched each block, so a still decoded late cannot resurrect it. */
    private var dirtyPts = LongArray(0)

    /** Highest pts reported by a presented frame or set. */
    private var presentedPts = NONE

    private val pending = TreeMap<Long, ArrayList<PixelRect>>()

    /** Starts over at a new picture size. CONFIG always clears, even when the size repeats. */
    fun reset(width: Int, height: Int) {
        pictureWidth = width
        pictureHeight = height
        blocksX = (width + Protocol.BLOCK - 1) / Protocol.BLOCK
        blocksY = (height + Protocol.BLOCK - 1) / Protocol.BLOCK
        stillPts = LongArray(blocksX * blocksY) { NONE }
        dirtyPts = LongArray(blocksX * blocksY) { NONE }
        pending.clear()
        presentedPts = NONE
        settledCount = 0
    }

    /** A decoded STILL. A block a newer DIRTY touched shows video again instead of the still. */
    fun onStill(x: Int, y: Int, width: Int, height: Int, pts: Long): StillResult {
        if (blocksX == 0 || width <= 0 || height <= 0) return StillResult(EMPTY, EMPTY)
        val right = minOf(x + width, pictureWidth)
        val bottom = minOf(y + height, pictureHeight)
        if (x < 0 || y < 0 || x >= right || y >= bottom) return StillResult(EMPTY, EMPTY)
        val settle = ArrayList<Int>()
        val clear = ArrayList<Int>()
        for (blockY in y / Protocol.BLOCK..(bottom - 1) / Protocol.BLOCK) {
            for (blockX in x / Protocol.BLOCK..(right - 1) / Protocol.BLOCK) {
                val index = blockY * blocksX + blockX
                if (dirtyPts[index] > pts) {
                    // The block changed after this capture: the video for that change is newer.
                    drop(index)
                    clear.add(index)
                } else {
                    if (stillPts[index] == NONE) settledCount++
                    stillPts[index] = pts
                    settle.add(index)
                }
            }
        }
        return StillResult(settle.toIntArray(), clear.toIntArray())
    }

    /**
     * A DIRTY message. Blocks whose frame or set already reached its Surface clear now; the rest
     * wait for [onPresented]. Returns the blocks to clear now.
     */
    fun onDirty(pts: Long, rects: List<PixelRect>): IntArray {
        if (blocksX == 0) return EMPTY
        for (rect in rects) {
            val right = minOf(rect.x + rect.width, pictureWidth)
            val bottom = minOf(rect.y + rect.height, pictureHeight)
            if (rect.x >= right || rect.y >= bottom) continue
            for (blockY in rect.y / Protocol.BLOCK..(bottom - 1) / Protocol.BLOCK) {
                for (blockX in rect.x / Protocol.BLOCK..(right - 1) / Protocol.BLOCK) {
                    val index = blockY * blocksX + blockX
                    if (pts > dirtyPts[index]) dirtyPts[index] = pts
                }
            }
        }
        if (pts <= presentedPts) return clearDirty(pts, rects)
        pending.getOrPut(pts) { ArrayList() }.addAll(rects)
        val cleared = ArrayList<Int>()
        while (pending.size > MAX_PENDING) {
            val oldest = pending.firstEntry() ?: break
            pending.remove(oldest.key)
            clearDirty(oldest.key, oldest.value, cleared)
        }
        return cleared.toIntArray()
    }

    /** The frame or set with [pts] reached its Surface. Returns the blocks to clear now. */
    fun onPresented(pts: Long): IntArray {
        if (pts > presentedPts) presentedPts = pts
        val cleared = ArrayList<Int>()
        while (true) {
            val entry = pending.firstEntry() ?: break
            if (entry.key > pts) break
            pending.remove(entry.key)
            clearDirty(entry.key, entry.value, cleared)
        }
        return cleared.toIntArray()
    }

    private fun clearDirty(pts: Long, rects: List<PixelRect>): IntArray {
        val cleared = ArrayList<Int>()
        clearDirty(pts, rects, cleared)
        return cleared.toIntArray()
    }

    private fun clearDirty(pts: Long, rects: List<PixelRect>, cleared: MutableList<Int>) {
        for (rect in rects) {
            val right = minOf(rect.x + rect.width, pictureWidth)
            val bottom = minOf(rect.y + rect.height, pictureHeight)
            if (rect.x >= right || rect.y >= bottom) continue
            for (blockY in rect.y / Protocol.BLOCK..(bottom - 1) / Protocol.BLOCK) {
                for (blockX in rect.x / Protocol.BLOCK..(right - 1) / Protocol.BLOCK) {
                    val index = blockY * blocksX + blockX
                    val currentStill = stillPts[index]
                    if (currentStill == NONE || currentStill >= pts) continue
                    drop(index)
                    cleared.add(index)
                }
            }
        }
    }

    private fun drop(index: Int) {
        if (stillPts[index] != NONE) {
            stillPts[index] = NONE
            if (settledCount > 0) settledCount--
        }
    }

    private companion object {
        val EMPTY = IntArray(0)
        const val NONE = Long.MIN_VALUE
        const val MAX_PENDING = 512
    }
}
