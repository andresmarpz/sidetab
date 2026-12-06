package com.andresmarpz.sidetab

import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.Surface
import java.util.Locale

/**
 * One decoder per tile, each rendering to its own Surface. A tile's output is not shown until
 * every tile of that pts is ready, so the quarters of the picture change together.
 */
class TileStream(
    surfaces: List<Surface>,
    private val tilesX: Int,
    private val tilesY: Int,
    decoderName: String?,
    vendorKeys: Boolean,
    onTilingFailed: () -> Unit,
    requestKeyframe: () -> Unit,
    onPresented: (Long) -> Unit = {},
    private val onPresentedReport: ((PresentReport) -> Unit)? = null,
) : VideoPipeline {

    private val presenter = TilePresenter(
        surfaces.size,
        onPresented,
        onPresentedReport = onPresentedReport?.let { cb ->
            { report ->
                cb(
                    PresentReport(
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
                    ),
                )
            }
        },
    )

    private val failureLock = Any()
    private var startFailures = 0
    private var failureReported = false

    private val decoders: List<VideoDecoder> = surfaces.mapIndexed { index, surface ->
        VideoDecoder(
            surface = surface,
            decoderName = decoderName,
            vendorKeys = vendorKeys,
            tile = index,
            presenter = presenter,
            logStats = false,
            onStartFailure = { onTileFailed(onTilingFailed) },
            requestKeyframe = requestKeyframe,
        )
    }

    private val handler = Handler(Looper.getMainLooper())

    @Volatile
    private var released = false

    private var lastLogMs = SystemClock.uptimeMillis()
    private var lastTotal = 0L

    private val reporter = object : Runnable {
        override fun run() {
            if (released) return
            logWindow()
            handler.postDelayed(this, 5000)
        }
    }

    init {
        handler.postDelayed(reporter, 5000)
    }

    /** Two failed tile codecs mean this decoder cannot hold the grid, so tiling is not offered. */
    private fun onTileFailed(onTilingFailed: () -> Unit) {
        val report = synchronized(failureLock) {
            startFailures++
            if (startFailures >= MAX_START_FAILURES && !failureReported) {
                failureReported = true
                true
            } else {
                false
            }
        }
        if (report) {
            Log.w(TAG, "tile decoders failed to start ${startFailures}x, dropping tiling")
            onTilingFailed()
        }
    }

    override fun onConfig(config: VideoConfig) {
        val tile = VideoConfig(
            widthPx = config.widthPx / tilesX,
            heightPx = config.heightPx / tilesY,
            fps = config.fps,
            host = config.host,
        )
        for (decoder in decoders) decoder.onConfig(tile)
    }

    override fun onFrame(
        data: ByteArray,
        offset: Int,
        length: Int,
        ptsUs: Long,
        keyframe: Boolean,
        recvUs: Long,
    ) = Unit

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
        if (tileIndex !in decoders.indices) return
        presenter.register(ptsUs, tileMask, recvUs)
        decoders[tileIndex].onFrame(data, offset, length, ptsUs, keyframe, recvUs)
    }

    override fun takeDecodedCount(): Long = decoders.sumOf { it.takeDecodedCount() }

    override val inFlight: Int
        get() = decoders.sumOf { it.inFlight }

    override val dropped: Long
        get() = decoders.sumOf { it.dropped }

    override val activeName: String?
        get() = decoders.firstNotNullOfOrNull { it.activeName }

    override val needsKeyframe: Boolean
        get() = decoders.any { it.needsKeyframe }

    override val averageDecodeMs: Double
        get() {
            val samples = decoders.map { it.averageDecodeMs }.filter { it >= 0 }
            return if (samples.isEmpty()) -1.0 else samples.average()
        }

    override fun extraStats(): String {
        val snapshot = presenter.snapshot()
        val decode = decoders.joinToString("/") {
            if (it.averageDecodeMs < 0) "—" else String.format(Locale.US, "%.1f", it.averageDecodeMs)
        }
        val set = if (snapshot.latencyMs < 0) "set —" else
            String.format(Locale.US, "set %.1f ms", snapshot.latencyMs)
        return String.format(
            Locale.US,
            "%dx%d tiles · decode %s ms · %s · incomplete %d",
            tilesX,
            tilesY,
            decode,
            set,
            snapshot.incomplete,
        )
    }

    override fun release() {
        if (released) return
        released = true
        handler.removeCallbacksAndMessages(null)
        for (decoder in decoders) decoder.release()
        presenter.release()
    }

    private fun logWindow() {
        val now = SystemClock.uptimeMillis()
        val elapsed = (now - lastLogMs).coerceAtLeast(1)
        val total = decoders.sumOf { it.totalDecoded }
        val fps = (total - lastTotal) * 1000.0 / elapsed
        lastTotal = total
        lastLogMs = now
        val snapshot = presenter.snapshot()
        val decode = decoders.joinToString(" ") { decoder ->
            String.format(
                Locale.US,
                "t%d=%.1f",
                decoder.tile,
                decoder.averageDecodeMs,
            )
        }
        Log.i(
            TAG,
            String.format(
                Locale.US,
                "tiles %dx%d decode %.1f fps | %s ms | set %.1f ms incomplete %d | " +
                    "drop %d queue %d",
                tilesX,
                tilesY,
                fps,
                decode,
                snapshot.latencyMs,
                snapshot.incomplete,
                dropped,
                inFlight,
            ),
        )
    }

    private companion object {
        const val TAG = "Sidetab"
        const val MAX_START_FAILURES = 2
    }
}
