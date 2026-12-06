package com.andresmarpz.sidetab.presentlab

import android.os.Handler
import android.os.HandlerThread
import android.view.Choreographer

/** Keeps the newest Choreographer vsync timestamp of the default display. */
internal class VsyncClock {

    @Volatile
    var lastFrameTimeNanos = 0L
        private set

    private val thread = HandlerThread("present-vsync").apply { start() }

    init {
        Handler(thread.looper).post {
            val choreographer = Choreographer.getInstance()
            val callback = object : Choreographer.FrameCallback {
                override fun doFrame(frameTimeNanos: Long) {
                    lastFrameTimeNanos = frameTimeNanos
                    choreographer.postFrameCallback(this)
                }
            }
            choreographer.postFrameCallback(callback)
        }
    }

    fun stop() {
        thread.quitSafely()
    }
}
