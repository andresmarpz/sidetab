package com.andresmarpz.sidetab

import android.os.Handler
import android.os.HandlerThread
import android.os.Process
import android.os.Trace
import android.view.Choreographer
import androidx.annotation.RequiresApi
import java.util.concurrent.locks.LockSupport

/**
 * Applies the pointer at most once per panel refresh, [leadNs] before the frame deadline (about
 * when SurfaceFlinger wakes), and skips a refresh whose video picture is still on the GPU.
 *
 * Choreographer gives only the phase: Android may run its callbacks at half the panel rate, so
 * the slots step by the panel's own period.
 */
@RequiresApi(33)
class PointerPacer(
    private val leadNs: Long,
    private val periodNs: () -> Long,
    private val apply: () -> Unit,
) {
    private val thread = HandlerThread("sidetab-pointer", Process.THREAD_PRIORITY_URGENT_DISPLAY).apply { start() }
    private val handler = Handler(thread.looper)

    @Volatile private var dirty = false
    @Volatile private var running = false

    // Pointer thread only.
    private var deadlineNs = 0L
    private var lastSlotNs = 0L
    private var idleSlots = 0
    private var heldSlots = 0
    private var phaseRequested = false

    private val onVsync: Choreographer.VsyncCallback = Choreographer.VsyncCallback { data ->
        phaseRequested = false
        val first = deadlineNs == 0L
        deadlineNs = data.preferredFrameTimeline.deadlineNanos
        if (first) handler.post(step)
    }

    private val step = object : Runnable {
        override fun run() {
            if (!running) return
            idleSlots = if (dirty) 0 else idleSlots + 1
            if (idleSlots > IDLE_SLOTS) {
                running = false
                if (dirty) handler.post(start)
                return
            }
            if (!phaseRequested) requestPhase()
            val period = periodNs()
            val anchor = deadlineNs - leadNs
            val earliest = maxOf(System.nanoTime(), lastSlotNs + period / 2)
            val slot = anchor + Math.floorDiv(earliest - anchor + period - 1, period) * period
            lastSlotNs = slot
            while (true) {
                val left = slot - System.nanoTime()
                if (left <= 0L) break
                LockSupport.parkNanos(left)
            }
            if (dirty) {
                // Never hold for long: a picture that is not reported done must not freeze the pointer.
                if (VideoInFlight.awaitClear(slot + leadNs) || heldSlots >= MAX_HELD_SLOTS) {
                    heldSlots = 0
                    dirty = false
                    apply()
                } else {
                    heldSlots++
                    Trace.beginSection("pointer-held")
                    Trace.endSection()
                }
            }
            handler.post(this)
        }
    }

    private val start = Runnable {
        if (running) return@Runnable
        running = true
        idleSlots = 0
        // The phase drifts while idle, so wait for a fresh one before the first slot.
        deadlineNs = 0L
        requestPhase()
    }

    private fun requestPhase() {
        phaseRequested = true
        Choreographer.getInstance().postVsyncCallback(onVsync)
    }

    /** A new position waits; any thread. */
    fun request() {
        dirty = true
        if (!running) handler.post(start)
    }

    fun release() {
        handler.post {
            running = false
            Choreographer.getInstance().removeVsyncCallback(onVsync)
            thread.quitSafely()
        }
    }

    private companion object {
        const val IDLE_SLOTS = 24
        const val MAX_HELD_SLOTS = 2
    }
}
