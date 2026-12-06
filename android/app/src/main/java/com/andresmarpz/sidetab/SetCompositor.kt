package com.andresmarpz.sidetab

/**
 * Draws a whole video set into one surface. [TilePresenter] only needs the tile submission, so a
 * tiled GL compositor and the canvas compositor can be swapped without touching the presenter.
 */
interface SetCompositor {
    /**
     * A batch of buffers was released to the tile surfaces with timestamp [renderNs], [frames] per
     * tile. Draws once the set is complete (or after a short deadline), then calls [onShown] on the
     * compositor's thread with the time the picture was queued to SurfaceFlinger (µs, nanoTime).
     * [ptsUs] is the newest presentation timestamp in the batch, for the still bookkeeping.
     */
    fun submit(frames: IntArray, renderNs: Long, ptsUs: Long, onShown: (Long) -> Unit)
}
