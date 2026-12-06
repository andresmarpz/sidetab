package com.andresmarpz.sidetab

import android.os.SystemClock
import android.util.Log
import java.util.Locale

/**
 * Tablet-side stage timings for the flight recorder breakdown, logged as one `stages` line every
 * 5 s (`adb logcat -s SidetabStages`): p50/p95 in ms per stage over the window.
 */
object StageStats {
    const val RELEASE = 0      // releaseOutputBuffer call
    const val AVAIL = 1        // release -> onFrameAvailable on the compose thread
    const val TEX = 2          // updateTexImage
    const val WAIT = 3         // latched -> draw start (set assembly, queueing)
    const val DRAW = 4         // draw calls before the swap
    const val SWAP = 5         // eglSwapBuffers
    const val OUT_TO_SWAP = 6  // release -> swap returned, per submission
    const val COPY = 7         // REGION copy ops through the scratch texture
    const val FRONT_GPU = 8    // swap start -> the front copy's GPU fence signalled
    private val NAMES = arrayOf("release", "avail", "tex", "wait", "draw", "swap", "rel->swap", "copy", "front gpu")
    private const val CAP = 2048
    private const val WINDOW_MS = 5_000L

    private val lock = Any()
    private val samples = Array(NAMES.size) { LongArray(CAP) }
    private val counts = IntArray(NAMES.size)
    private var windowStart = SystemClock.uptimeMillis()

    fun add(stage: Int, us: Long) {
        synchronized(lock) {
            val n = counts[stage]
            if (n < CAP) {
                samples[stage][n] = us
                counts[stage] = n + 1
            }
            val now = SystemClock.uptimeMillis()
            if (now - windowStart >= WINDOW_MS) {
                flushLocked()
                windowStart = now
            }
        }
    }

    private fun flushLocked() {
        val sb = StringBuilder("stages")
        for (i in NAMES.indices) {
            val n = counts[i]
            if (n == 0) continue
            val sorted = samples[i].copyOf(n).also { it.sort() }
            sb.append(String.format(Locale.US, " %s=%.2f/%.2f(n%d)", NAMES[i],
                sorted[n / 2] / 1000.0, sorted[minOf(n - 1, n * 95 / 100)] / 1000.0, n))
            counts[i] = 0
        }
        Log.i("SidetabStages", sb.toString())
    }
}
