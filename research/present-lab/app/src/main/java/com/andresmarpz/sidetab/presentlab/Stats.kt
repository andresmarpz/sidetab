package com.andresmarpz.sidetab.presentlab

import android.util.Log
import java.util.Locale
import kotlin.math.ceil

/** Fixed-capacity nanoTime samples, cleared after every report. */
internal class Samples(private val capacity: Int = 4096) {

    private val values = LongArray(capacity)
    private var count = 0

    fun add(value: Long) {
        if (count < capacity) {
            values[count++] = value
        }
    }

    fun sorted(): LongArray = values.copyOf(count).also { it.sort() }

    fun clear() {
        count = 0
    }
}

internal fun percentile(sorted: LongArray, fraction: Double): Long {
    val rank = ceil(fraction * sorted.size).toInt().coerceIn(1, sorted.size) - 1
    return sorted[rank]
}

/** Logs one `PresentLab` line every five seconds with the latency distribution of the window. */
internal class FrameStats(
    private val mode: String,
    private val egl: EglWindow,
    private val refreshRate: () -> Float,
) {

    private val signalToDraw = Samples()
    private val drawCommands = Samples()
    private val drawToSwap = Samples()
    private val signalToGpu = Samples()
    private val swap = Samples()
    private val phase = Samples()
    private var windowStart = System.nanoTime()
    private var frames = 0L

    fun add(
        signalledAt: Long,
        drawStart: Long,
        drawDone: Long,
        swapStart: Long,
        swapReturn: Long,
        gpuDone: Long,
        lastVsync: Long,
    ) {
        signalToDraw.add(drawStart - signalledAt)
        drawCommands.add(drawDone - drawStart)
        drawToSwap.add(swapReturn - drawStart)
        signalToGpu.add(gpuDone - signalledAt)
        swap.add(swapReturn - swapStart)
        val hz = refreshRate()
        val period = if (hz > 0f) (1e9 / hz).toLong() else 0L
        if (lastVsync != 0L && period > 0) {
            phase.add((gpuDone - lastVsync).mod(period))
        }
        frames++
        val elapsed = System.nanoTime() - windowStart
        if (elapsed >= WINDOW_NANOS) {
            log(elapsed)
            windowStart = System.nanoTime()
            frames = 0
            signalToDraw.clear()
            drawCommands.clear()
            drawToSwap.clear()
            signalToGpu.clear()
            swap.clear()
            phase.clear()
        }
    }

    private fun log(elapsed: Long) {
        Log.i(
            TAG,
            String.format(
                Locale.US,
                "mode=%s rb=%s hz=%.2f frames=%d window=%.1fs | signal->draw %s ms | draw commands %s ms" +
                    " | draw->swapReturn %s ms | signal->gpuDone %s ms | swap %s ms | vsync phase %s",
                mode,
                egl.renderBufferLabel,
                refreshRate(),
                frames,
                elapsed / 1e9,
                distribution(signalToDraw),
                distribution(drawCommands),
                distribution(drawToSwap),
                distribution(signalToGpu),
                distribution(swap),
                p50(phase),
            ),
        )
    }

    private fun distribution(samples: Samples): String {
        val sorted = samples.sorted()
        if (sorted.isEmpty()) {
            return "p50=n/a p95=n/a"
        }
        return String.format(
            Locale.US,
            "p50=%.3f p95=%.3f",
            percentile(sorted, 0.50) / 1e6,
            percentile(sorted, 0.95) / 1e6,
        )
    }

    private fun p50(samples: Samples): String {
        val sorted = samples.sorted()
        if (sorted.isEmpty()) {
            return "n/a"
        }
        return String.format(Locale.US, "%.3f", percentile(sorted, 0.50) / 1e6)
    }

    private companion object {
        const val TAG = "PresentLab"
        const val WINDOW_NANOS = 5_000_000_000L
    }
}
