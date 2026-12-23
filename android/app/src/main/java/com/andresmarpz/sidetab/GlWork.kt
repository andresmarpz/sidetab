package com.andresmarpz.sidetab

/**
 * GL work done per frame: rasterized pixels (clear and draw), draw/clear calls, and bytes
 * uploaded to textures. Used by the replay test to compare composition paths.
 */
internal class GlWork(private val canvasPixels: Long) {
    var clears = 0L
        private set
    var draws = 0L
        private set
    var clearPixels = 0L
        private set
    var drawPixels = 0L
        private set
    var uploads = 0L
        private set
    var uploadBytes = 0L
        private set

    fun clearAll() {
        clears = 0L
        draws = 0L
        clearPixels = 0L
        drawPixels = 0L
        uploads = 0L
        uploadBytes = 0L
    }

    fun addClear(pixels: Long) {
        clears++
        clearPixels += pixels
    }

    fun addDraw(pixels: Long) {
        draws++
        drawPixels += pixels
    }

    fun addUpload(bytes: Long) {
        uploads++
        uploadBytes += bytes
    }

    val totalPixels: Long
        get() = clearPixels + drawPixels

    val fullCanvasPasses: Double
        get() = if (canvasPixels <= 0L) 0.0 else totalPixels.toDouble() / canvasPixels.toDouble()

    fun snapshot(): Snapshot = Snapshot(
        clears = clears,
        draws = draws,
        clearPixels = clearPixels,
        drawPixels = drawPixels,
        uploads = uploads,
        uploadBytes = uploadBytes,
        canvasPixels = canvasPixels,
    )

    class Snapshot(
        val clears: Long,
        val draws: Long,
        val clearPixels: Long,
        val drawPixels: Long,
        val uploads: Long,
        val uploadBytes: Long,
        val canvasPixels: Long,
    ) {
        val ops: Long
            get() = clears + draws
        val totalPixels: Long
            get() = clearPixels + drawPixels
        val fullCanvasPasses: Double
            get() = if (canvasPixels <= 0L) 0.0 else totalPixels.toDouble() / canvasPixels.toDouble()
    }
}
