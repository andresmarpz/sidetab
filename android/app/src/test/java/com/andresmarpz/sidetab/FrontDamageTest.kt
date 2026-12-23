package com.andresmarpz.sidetab

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** The front-buffer damage accumulator (spec 02 §5.2, §9). */
class FrontDamageTest {

    private val width = 2400
    private val height = 1600

    @Test
    fun `a region rect damages the blocks it covers`() {
        val damage = FrontDamage(width, height)
        damage.addRect(x = 0, y = 128, width = 96, height = 64)
        // Damage is per block: a 96 px wide rect still copies two whole 64 px blocks.
        assertEquals(listOf(PixelRect(0, 128, 128, 64)), damage.mergedRects())
    }

    @Test
    fun `rows with the same run join into one rect`() {
        val damage = FrontDamage(width, height)
        damage.addRect(0, 128, 128, 128)
        assertEquals(listOf(PixelRect(0, 128, 128, 128)), damage.mergedRects())
    }

    @Test
    fun `mask changes damage single blocks and merge neighbours`() {
        val damage = FrontDamage(width, height)
        val row = 2 * damage.blocksX
        damage.addBlock(row)
        damage.addBlock(row + 1)
        damage.addBlock(row + damage.blocksX)
        assertEquals(
            listOf(PixelRect(0, 128, 128, 64), PixelRect(0, 192, 64, 64)),
            damage.mergedRects(),
        )
    }

    @Test
    fun `unsettled blocks damage where the video shows through`() {
        val damage = FrontDamage(width, height)
        val mask = ByteArray(damage.blocksX * damage.blocksY) { 255.toByte() }
        mask[damage.blocksX + 1] = 0.toByte()
        mask[damage.blocksX + 2] = 128.toByte()
        damage.addUnsettled(mask)
        assertEquals(listOf(PixelRect(64, 64, 128, 64)), damage.mergedRects())
    }

    @Test
    fun `a draw with no change copies nothing`() {
        val damage = FrontDamage(width, height)
        assertTrue(damage.isEmpty)
        assertTrue(damage.mergedRects().isEmpty())
        damage.addBlock(0)
        damage.clear()
        assertTrue(damage.isEmpty)
        assertTrue(damage.mergedRects().isEmpty())
    }

    @Test
    fun `the partial last block column stops at the canvas edge`() {
        val damage = FrontDamage(width, height)
        assertEquals(38, damage.blocksX)
        damage.addBlock(37)
        assertEquals(listOf(PixelRect(2368, 0, 32, 64)), damage.mergedRects())
    }

    @Test
    fun `a damaged block stops a vertical merge and separate runs stay separate`() {
        val damage = FrontDamage(width, height)
        val row = 2 * damage.blocksX
        damage.addBlock(row)
        damage.addBlock(row + 1)
        damage.addBlock(row + damage.blocksX + 1)
        damage.addBlock(row + 2 * damage.blocksX + 1)
        assertEquals(
            listOf(
                PixelRect(0, 128, 128, 64),
                PixelRect(64, 192, 64, 128),
            ),
            damage.mergedRects(),
        )
    }

}
