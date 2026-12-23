package com.andresmarpz.sidetab

import android.os.Process
import java.util.Locale
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit

/**
 * The hybrid pipeline: the native picture (tiles, or one frame) and the scaled stream, both drawn
 * by one [CanvasCompositor]. The native decoders render into the compositor's tile surfaces and
 * the scaled decoder renders into its scaled surface.
 *
 * The scaled stream has its own feeder, like a tile, so a slow keyframe does not hold up the
 * native sets. With `native: false` there is no native path and only the scaled decoder runs.
 */
class HybridStream(
    private val compositor: CanvasCompositor,
    config: VideoConfig,
    private val profile: DecoderProfile?,
    onTilingFailed: () -> Unit,
    private val requestKeyframe: (Int) -> Unit,
    private val onPresented: (Long) -> Unit,
    private val onPresentedReport: ((PresentReport) -> Unit)? = null,
    private val onReady: ((Long) -> Unit)? = null,
) : VideoPipeline {

    private val firstRung = config.hybrid?.scaled?.firstOrNull()

    @Volatile
    private var lastScaledWidth = firstRung?.widthPx ?: 0

    @Volatile
    private var lastScaledHeight = firstRung?.heightPx ?: 0

    @Volatile
    private var released = false

    private val native: VideoPipeline? = if (config.hybrid?.native != true) {
        null
    } else if (config.tilesX * config.tilesY > 1) {
        TileStream(
            surfaces = compositor.tileSurfaces,
            tilesX = config.tilesX,
            tilesY = config.tilesY,
            decoderName = profile?.name,
            vendorKeys = profile?.vendorKeys == true,
            onTilingFailed = onTilingFailed,
            requestKeyframe = { requestKeyframe(Protocol.KEYFRAME_TARGET_NATIVE) },
            onPresented = onPresented,
            onPresentedReport = onPresentedReport,
            compositor = compositor,
        )
    } else {
        VideoDecoder(
            surface = compositor.tileSurfaces.first(),
            decoderName = profile?.name,
            vendorKeys = profile?.vendorKeys == true,
            presenter = TilePresenter(
                tileCount = 1,
                onPresented = onPresented,
                onPresentedReport = onPresentedReport?.let { callback ->
                    { report -> callback(withPipelineStats(report)) }
                },
            ).apply { this.compositor = compositor },
            logStats = false,
            requestKeyframe = { requestKeyframe(Protocol.KEYFRAME_TARGET_NATIVE) },
        )
    }

    private val scaled: VideoDecoder? = firstRung?.let { rung ->
        VideoDecoder(
            surface = compositor.scaledSurface,
            decoderName = profile?.name,
            vendorKeys = profile?.vendorKeys == true,
            presenter = ScaledPresenter(
                compositor = compositor,
                fallbackWidth = rung.widthPx,
                fallbackHeight = rung.heightPx,
                onPresented = onPresented,
                onPresentedReport = onPresentedReport?.let { callback ->
                    { report -> callback(withPipelineStats(report)) }
                },
            ),
            logStats = false,
            requestKeyframe = { requestKeyframe(Protocol.KEYFRAME_TARGET_SCALED) },
            adaptiveMaxWidth = rung.widthPx,
            adaptiveMaxHeight = rung.heightPx,
        )
    }

    private class QueuedScaled(
        val data: ByteArray,
        val ptsUs: Long,
        val keyframe: Boolean,
        val prime: Boolean,
        val recvUs: Long,
        val width: Int,
        val height: Int,
    )

    private inner class ScaledFeeder(private val decoder: VideoDecoder) {
        private val queue = ArrayBlockingQueue<QueuedScaled>(FEED_QUEUE_CAPACITY)
        private val thread = Thread({ loop() }, "sidetab-decode-scaled").apply {
            isDaemon = true
            start()
        }

        fun enqueue(item: QueuedScaled): Boolean {
            if (released) return false
            return try {
                queue.offer(item, FEED_OFFER_MS, TimeUnit.MILLISECONDS)
            } catch (_: InterruptedException) {
                false
            }
        }

        fun stop() {
            queue.clear()
            queue.offer(POISON)
            thread.interrupt()
            try {
                thread.join(FEED_JOIN_MS)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }

        private fun loop() {
            try {
                Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
            } catch (_: Throwable) {
            }
            while (!released) {
                val item = try {
                    queue.take()
                } catch (_: InterruptedException) {
                    if (released) return
                    continue
                }
                if (item === POISON || released) return
                decoder.onSizedFrame(
                    item.data,
                    0,
                    item.data.size,
                    item.ptsUs,
                    item.keyframe,
                    item.prime,
                    item.recvUs,
                    item.width,
                    item.height,
                )
            }
        }
    }

    private val feeder: ScaledFeeder? = scaled?.let { ScaledFeeder(it) }

    init {
        // A decode or pool failure asks the host for a full refresh REGION (§3.3).
        compositor.onRegionError = { requestKeyframe(Protocol.KEYFRAME_TARGET_REGIONS) }
        val readyCallback = onReady
        if (readyCallback != null) compositor.onReady = { pts -> readyCallback(pts) }
    }

    override fun onConfig(config: VideoConfig) {
        // The scaled decoder takes its size from each frame, so only the native path needs this.
        native?.onConfig(config)
    }

    override fun onFrame(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        recvUs: Long,
    ) {
        native?.onFrame(data, offset, length, ptsUs, keyframe, recvUs)
    }

    override fun onTile(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        tileIndex: Int,
        tileMask: Int,
        recvUs: Long,
    ) {
        native?.onTile(data, offset, length, ptsUs, keyframe, tileIndex, tileMask, recvUs)
    }

    override fun onScaledFrame(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        flags: Int,
        rung: Int,
        width: Int,
        height: Int,
        recvUs: Long,
    ) {
        val target = scaled ?: return
        lastScaledWidth = width
        lastScaledHeight = height
        val item = QueuedScaled(
            data = data.copyOfRange(offset, offset + length),
            ptsUs = ptsUs,
            keyframe = (flags and Protocol.SCALED_FLAG_KEY) != 0,
            prime = (flags and Protocol.SCALED_FLAG_PRIME) != 0,
            recvUs = recvUs,
            width = width,
            height = height,
        )
        if (feeder?.enqueue(item) != true) target.markDroppedAndRequestKeyframe()
    }

    /**
     * A REGION applies into the canvas texture on the compose thread. After the swap that shows
     * it, the hybrid ACK reports the REGION pts and the PRESENTED report carries flags bit 6.
     */
    override fun onRegion(update: RegionUpdate, payload: ByteArray, recvUs: Long) {
        compositor.submitRegion(update, payload, recvUs) { presentUs, decodeUs ->
            onPresented(update.ptsUs)
            onPresentedReport?.invoke(
                PresentReport(
                    ptsUs = update.ptsUs,
                    tabletPresentUs = presentUs,
                    tabletRecvFirstUs = recvUs,
                    recvSpanUs = 0L,
                    inputWaitUs = 0L,
                    decodeUs = decodeUs,
                    presentHoldUs = 0L,
                    tabletDropped = dropped,
                    tabletIncomplete = 0L,
                    flags = Protocol.PRESENTED_FLAG_REGION,
                    tilesPresented = 1,
                    tilesExpected = 1,
                    inFlight = inFlight,
                ),
            )
        }
    }

    override fun takeDecodedCount(): Long =
        (native?.takeDecodedCount() ?: 0L) + (scaled?.takeDecodedCount() ?: 0L)

    override val inFlight: Int
        get() = (native?.inFlight ?: 0) + (scaled?.inFlight ?: 0)

    override val dropped: Long
        get() = (native?.dropped ?: 0L) + (scaled?.dropped ?: 0L)

    override val activeName: String?
        get() = native?.activeName ?: scaled?.activeName

    override val needsKeyframe: Boolean
        get() = native?.needsKeyframe == true || scaled?.needsKeyframe == true

    override val keyframeTargets: Int
        get() = Protocol.keyframeTargets(
            native = native?.needsKeyframe == true,
            scaled = scaled?.needsKeyframe == true,
        )

    override val averageDecodeMs: Double
        get() {
            val samples = listOfNotNull(native, scaled)
                .map { it.averageDecodeMs }
                .filter { it >= 0 }
            return if (samples.isEmpty()) -1.0 else samples.average()
        }

    override fun extraStats(): String {
        val parts = ArrayList<String>(2)
        native?.extraStats()?.let { parts.add(it) }
        val decoder = scaled
        if (decoder != null) {
            val decode = decoder.averageDecodeMs
            parts.add(
                if (decode < 0) {
                    String.format(Locale.US, "scaled %dx%d", lastScaledWidth, lastScaledHeight)
                } else {
                    String.format(
                        Locale.US,
                        "scaled %dx%d decode %.1f ms",
                        lastScaledWidth,
                        lastScaledHeight,
                        decode,
                    )
                },
            )
        }
        return if (parts.isEmpty()) "hybrid" else parts.joinToString(" · ")
    }

    override fun release() {
        if (released) return
        released = true
        feeder?.stop()
        native?.release()
        scaled?.release()
    }

    private fun withPipelineStats(report: PresentReport): PresentReport = PresentReport(
        ptsUs = report.ptsUs,
        tabletPresentUs = report.tabletPresentUs,
        tabletRecvFirstUs = report.tabletRecvFirstUs,
        recvSpanUs = report.recvSpanUs,
        inputWaitUs = report.inputWaitUs,
        decodeUs = report.decodeUs,
        presentHoldUs = report.presentHoldUs,
        tabletDropped = dropped,
        tabletIncomplete = report.tabletIncomplete,
        flags = report.flags,
        tilesPresented = report.tilesPresented,
        tilesExpected = report.tilesExpected,
        inFlight = inFlight,
    )

    private companion object {
        const val FEED_QUEUE_CAPACITY = 4
        const val FEED_OFFER_MS = 100L
        const val FEED_JOIN_MS = 300L
        val POISON = QueuedScaled(ByteArray(0), 0L, false, false, 0L, 0, 0)
    }
}
