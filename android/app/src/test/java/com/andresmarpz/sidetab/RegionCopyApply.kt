package com.andresmarpz.sidetab

/**
 * The CPU tablet model the copy vectors check (docs/specs/04-region-copy.md §8.1): copy with
 * snapshot semantics, then the rect pixels, on a canvas built from the vector `pattern`.
 */
internal object RegionCopyApply {

    /** RGB24 pixels of the `pattern` canvas every copyMessages vector starts from. */
    fun patternCanvas(width: Int, height: Int): ByteArray {
        val out = ByteArray(width * height * 3)
        var at = 0
        for (y in 0 until height) {
            for (x in 0 until width) {
                out[at++] = ((7 * x + 3 * y) and 0xFF).toByte()
                out[at++] = ((x xor y) and 0xFF).toByte()
                out[at++] = ((x * y + 11) and 0xFF).toByte()
            }
        }
        return out
    }

    /** Applies [copies], then the [rects]' RGB pixels from [rgb], and returns the canvas. */
    fun apply(
        canvas: ByteArray,
        width: Int,
        copies: List<RegionCopy>,
        rects: List<PixelRect>,
        rgb: ByteArray,
    ): ByteArray {
        // Every copy reads the canvas as it was before the first one.
        val snapshot = canvas.copyOf()
        for (copy in copies) {
            for (row in 0 until copy.height) {
                val source = ((copy.sy + row) * width + copy.sx) * 3
                val destination = ((copy.dy + row) * width + copy.dx) * 3
                System.arraycopy(snapshot, source, canvas, destination, copy.width * 3)
            }
        }
        var at = 0
        for (rect in rects) {
            for (row in rect.y until rect.y + rect.height) {
                val destination = (row * width + rect.x) * 3
                System.arraycopy(rgb, at, canvas, destination, rect.width * 3)
                at += rect.width * 3
            }
        }
        require(at == rgb.size) { "$at of ${rgb.size} rect pixel bytes used" }
        return canvas
    }

    /** The canvas as RGBA with A=255, which is what `canvasRgbaSha256` hashes. */
    fun rgba(canvas: ByteArray): ByteArray {
        val out = ByteArray(canvas.size / 3 * 4)
        var source = 0
        var destination = 0
        while (source < canvas.size) {
            out[destination++] = canvas[source++]
            out[destination++] = canvas[source++]
            out[destination++] = canvas[source++]
            out[destination++] = 0xFF.toByte()
        }
        return out
    }
}
