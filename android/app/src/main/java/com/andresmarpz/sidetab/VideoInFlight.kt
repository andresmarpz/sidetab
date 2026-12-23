package com.andresmarpz.sidetab

import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Whether a video picture is on its way to SurfaceFlinger with the GPU still drawing it.
 * SurfaceFlinger takes such a buffer early only when nothing else changed in that refresh.
 */
object VideoInFlight {
    private const val STUCK_NS = 30_000_000L

    private val lock = ReentrantLock()
    private val changed = lock.newCondition()
    private var startedNs = 0L
    private var finishedNs = 0L

    /** A picture stamped [ns] (System.nanoTime) will be drawn. */
    fun started(ns: Long) = lock.withLock { if (ns > startedNs) startedNs = ns }

    /** The GPU finished every picture stamped up to [ns]. */
    fun finished(ns: Long) = lock.withLock {
        if (ns > finishedNs) finishedNs = ns
        changed.signalAll()
    }

    /** Waits up to [untilNs] for the GPU; true when no picture is in flight. */
    fun awaitClear(untilNs: Long): Boolean = lock.withLock {
        while (startedNs > finishedNs && System.nanoTime() - startedNs < STUCK_NS) {
            val left = untilNs - System.nanoTime()
            if (left <= 0L) return false
            changed.await(left, TimeUnit.NANOSECONDS)
        }
        true
    }
}
