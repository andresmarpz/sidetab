package com.andresmarpz.sidetab

import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * The picture of each step of the front-buffer duplication self-test (spec 02 §8.1).
 *
 * `tools/frontdup_test.py` builds the same picture from the same definition; the two must stay the
 * same or the script reports a picture the tablet never drew.
 */
internal object FrontDupFrames {
    const val STEP_BACKGROUND = 0
    const val STEPS = 14

    /** #202428, the picture everywhere no bar was drawn. */
    const val BACKGROUND = 0x202428

    /** #E8E8E8, the bars that make a duplicated write visible. */
    const val GLYPH = 0xE8E8E8

    const val BLOCK = Protocol.BLOCK
    private const val CHUNK_RAW = 1_048_576

    class Step(val payload: ByteArray)

    /** `bars(step)`: three 6x40 bars inside a 64x64 block, 18 px apart (§8.1). */
    fun bars(step: Int): List<PixelRect> {
        val k = (step - 1) % 4
        val x0 = 4 + 3 * k
        return (0 until 3).map { PixelRect(x0 + 18 * it, 12, 6, 40) }
    }

    /** The block written by steps 1..13, in canvas pixels: row 2 then row 3, then tile 3. */
    fun blockRect(step: Int, canvasW: Int, canvasH: Int): PixelRect {
        if (step in 1..12) {
            val k = step - 1
            return PixelRect((k % 6) * BLOCK, (2 + k / 6) * BLOCK, BLOCK, BLOCK)
        }
        val x = ((canvasW - BLOCK) / BLOCK) * BLOCK
        val y = ((canvasH - BLOCK) / BLOCK) * BLOCK
        return PixelRect(x, y, BLOCK, BLOCK)
    }

    fun step(index: Int, canvasW: Int, canvasH: Int): Step {
        if (index == STEP_BACKGROUND) {
            val rect = PixelRect(0, 0, canvasW, canvasH)
            return Step(
                region(ptsUs = 1_000_000L, refresh = true, rects = listOf(rect), canvasW = canvasW, canvasH = canvasH),
            )
        }
        val rect = blockRect(index, canvasW, canvasH)
        return Step(
            region(
                ptsUs = 1_000_000L + index * 16_667L,
                refresh = false,
                rects = listOf(rect),
                canvasW = canvasW,
                canvasH = canvasH,
                step = index,
            ),
        )
    }

    private fun region(
        ptsUs: Long,
        refresh: Boolean,
        rects: List<PixelRect>,
        canvasW: Int,
        canvasH: Int,
        step: Int = 0,
    ): ByteArray {
        val chunks = ArrayList<ByteArray>()
        for (rect in rects) {
            val pixels = pixels(rect, canvasW, canvasH, step)
            var offset = 0
            while (offset < pixels.size) {
                val end = minOf(offset + CHUNK_RAW, pixels.size)
                chunks.add(pixels.copyOfRange(offset, end))
                offset = end
            }
        }
        require(chunks.size <= 64) { "self-test REGION needs ${chunks.size} chunks" }
        val header = 12 + 8 * rects.size + 2 + 8 * chunks.size
        val buffer = ByteBuffer.allocate(header + chunks.sumOf { it.size }).order(ByteOrder.BIG_ENDIAN)
        buffer.putLong(ptsUs)
        buffer.put((if (refresh) Protocol.REGION_FLAG_REFRESH else 0).toByte())
        buffer.put(Protocol.REGION_CODEC_RAW.toByte())
        buffer.putShort(rects.size.toShort())
        for (rect in rects) {
            buffer.putShort(rect.x.toShort())
            buffer.putShort(rect.y.toShort())
            buffer.putShort(rect.width.toShort())
            buffer.putShort(rect.height.toShort())
        }
        buffer.putShort(chunks.size.toShort())
        for (chunk in chunks) {
            buffer.putInt(chunk.size)
            buffer.putInt(chunk.size)
        }
        for (chunk in chunks) buffer.put(chunk)
        return buffer.array()
    }

    /** RGB24 pixels of [rect], row-major: the background, or the glyph of [step] in one block. */
    private fun pixels(rect: PixelRect, canvasW: Int, canvasH: Int, step: Int): ByteArray {
        val out = ByteArray(rect.width * rect.height * 3)
        val bg = rgb(BACKGROUND)
        var index = 0
        while (index < out.size) {
            out[index] = bg[0]
            out[index + 1] = bg[1]
            out[index + 2] = bg[2]
            index += 3
        }
        if (step < 1) return out
        val glyph = rgb(GLYPH)
        val block = blockRect(step, canvasW, canvasH)
        for (bar in bars(step)) {
            // Bars are inside their block; the step-13 block sits at the canvas edge.
            for (y in bar.y until bar.y + bar.height) {
                for (x in bar.x until bar.x + bar.width) {
                    val px = block.x - rect.x + x
                    val py = block.y - rect.y + y
                    if (px < 0 || py < 0 || px >= rect.width || py >= rect.height) continue
                    val at = (py * rect.width + px) * 3
                    out[at] = glyph[0]
                    out[at + 1] = glyph[1]
                    out[at + 2] = glyph[2]
                }
            }
        }
        return out
    }

    private fun rgb(color: Int): ByteArray = byteArrayOf(
        ((color shr 16) and 0xFF).toByte(),
        ((color shr 8) and 0xFF).toByte(),
        (color and 0xFF).toByte(),
    )
}
