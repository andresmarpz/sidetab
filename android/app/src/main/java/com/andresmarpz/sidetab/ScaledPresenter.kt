package com.andresmarpz.sidetab

import android.media.MediaCodec
import android.media.MediaFormat

/**
 * Presents the scaled stream: every decoded buffer goes to the compositor's scaled surface, which
 * reports the swap time back so one ack names the pts the tablet actually showed. Prime frames
 * only warm the decoder, so they are dropped without a show or an ack.
 */
class ScaledPresenter(
    private val compositor: CanvasCompositor,
    fallbackWidth: Int,
    fallbackHeight: Int,
    private val onPresented: (Long) -> Unit = {},
    private val onPresentedReport: ((PresentReport) -> Unit)? = null,
) : OutputPresenter {

    private var width = fallbackWidth
    private var height = fallbackHeight

    override fun present(
        codec: MediaCodec,
        index: Int,
        ptsUs: Long,
        tile: Int,
        recvUs: Long,
        inputWaitUs: Long,
        decodeUs: Long,
        keyframe: Boolean,
        prime: Boolean,
    ) {
        if (prime) {
            try {
                codec.releaseOutputBuffer(index, false)
            } catch (_: Throwable) {
            }
            return
        }
        val ns = System.nanoTime()
        val outUs = ns / 1000L
        try {
            codec.releaseOutputBuffer(index, ns)
        } catch (_: Throwable) {
            return
        }
        StageStats.add(StageStats.RELEASE, (System.nanoTime() - ns) / 1000L)
        readSize(codec)
        compositor.submitScaled(ns, ptsUs, width, height) { presentUs ->
            onPresented(ptsUs)
            val callback = onPresentedReport ?: return@submitScaled
            val holdUs = if (presentUs >= outUs) presentUs - outUs else 0L
            var flags = Protocol.PRESENTED_FLAG_SCALED
            if (keyframe) flags = flags or Protocol.PRESENTED_FLAG_KEYFRAME
            callback(
                PresentReport(
                    ptsUs = ptsUs,
                    tabletPresentUs = presentUs,
                    tabletRecvFirstUs = recvUs,
                    recvSpanUs = 0L,
                    inputWaitUs = inputWaitUs,
                    decodeUs = decodeUs,
                    presentHoldUs = holdUs,
                    tabletDropped = 0L,
                    tabletIncomplete = 0L,
                    flags = flags,
                    tilesPresented = 1,
                    tilesExpected = 1,
                    inFlight = 0,
                ),
            )
        }
    }

    override fun onTileReset(tile: Int, codec: MediaCodec) = Unit

    /** The coded size of the newest output, so the Catmull upscale samples the frame it drew. */
    private fun readSize(codec: MediaCodec) {
        try {
            val format = codec.outputFormat
            if (!format.containsKey(MediaFormat.KEY_WIDTH) || !format.containsKey(MediaFormat.KEY_HEIGHT)) {
                return
            }
            val w = format.getInteger(MediaFormat.KEY_WIDTH)
            val h = format.getInteger(MediaFormat.KEY_HEIGHT)
            if (w > 0 && h > 0) {
                width = w
                height = h
            }
        } catch (_: Throwable) {
        }
    }
}
