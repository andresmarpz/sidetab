package com.andresmarpz.sidetab.presentlab

import android.opengl.GLES20
import android.opengl.GLES30
import android.os.Process
import android.util.Log
import android.view.Surface
import java.util.Locale

/**
 * Owns EGL and the window surface. Frames arrive as a latest-wins signal from the timer or from
 * touch input, and are drawn as soon as the signal lands rather than on the next vsync.
 */
internal class RenderThread(
    private val surface: Surface,
    private val mode: String,
    private val trigger: String,
    private val refreshRate: () -> Float,
) : Thread("present-render") {

    private val lock = Object()
    private var pending = false
    private var signalledAt = 0L
    private var touchX = 0f
    private var touchY = 0f
    private var takenAt = 0L
    private var takenX = 0f
    private var takenY = 0f

    @Volatile
    private var running = true

    fun signal(x: Float = 0f, y: Float = 0f) {
        synchronized(lock) {
            pending = true
            signalledAt = System.nanoTime()
            touchX = x
            touchY = y
            lock.notifyAll()
        }
    }

    fun shutdown() {
        running = false
        synchronized(lock) { lock.notifyAll() }
    }

    override fun run() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_DISPLAY)
        val egl = try {
            EglWindow(surface, singleBufferRequested = mode == "single")
        } catch (error: Throwable) {
            Log.e(TAG, "EGL setup failed", error)
            return
        }
        try {
            if (mode == "upload") {
                UploadBench(egl).run()
                idle()
            } else {
                val vsync = VsyncClock()
                try {
                    frameLoop(egl, vsync)
                } finally {
                    vsync.stop()
                }
            }
        } catch (error: Throwable) {
            Log.e(TAG, "render loop failed", error)
        } finally {
            egl.release()
        }
    }

    private fun frameLoop(egl: EglWindow, vsync: VsyncClock) {
        val stats = FrameStats(mode, egl, refreshRate)
        val touchMode = trigger == "touch"
        var frame = 0L
        while (true) {
            if (!take()) {
                return
            }
            val drawStart = System.nanoTime()
            draw(egl, frame, touchMode)
            val drawDone = System.nanoTime()
            val fence = GLES30.glFenceSync(GLES30.GL_SYNC_GPU_COMMANDS_COMPLETE, 0)
            if (egl.singleBuffer) {
                GLES20.glFlush()
            }
            val swapStart = System.nanoTime()
            egl.swap(if (egl.singleBuffer) null else swapStart)
            val swapReturn = System.nanoTime()
            val waited = GLES30.glClientWaitSync(fence, GLES30.GL_SYNC_FLUSH_COMMANDS_BIT, 100_000_000L)
            val gpuDone = System.nanoTime()
            GLES30.glDeleteSync(fence)
            if (waited == GLES30.GL_TIMEOUT_EXPIRED) {
                Log.w(TAG, "GPU fence not signalled in 100 ms")
            }
            if (egl.singleBuffer) {
                Log.d(TAG, String.format(Locale.US, "swap single %.3f ms", (swapReturn - swapStart) / 1e6))
            }
            stats.add(takenAt, drawStart, drawDone, swapStart, swapReturn, gpuDone, vsync.lastFrameTimeNanos)
            frame++
        }
    }

    private fun take(): Boolean {
        synchronized(lock) {
            while (running && !pending) {
                lock.wait()
            }
            if (!running) {
                return false
            }
            pending = false
            takenAt = signalledAt
            takenX = touchX
            takenY = touchY
            return true
        }
    }

    private fun idle() {
        synchronized(lock) {
            while (running) {
                lock.wait()
            }
        }
    }

    private fun draw(egl: EglWindow, frame: Long, touchMode: Boolean) {
        val width = egl.width
        val height = egl.height
        GLES20.glViewport(0, 0, width, height)
        GLES20.glEnable(GLES20.GL_SCISSOR_TEST)
        if (touchMode) {
            clearRect(0, 0, width, height, 0f, 0f, 0f)
            val centreX = (takenX - SQUARE / 2).toInt()
            val centreY = (height - takenY - SQUARE / 2).toInt()
            clearSquare(centreX, centreY, width, height, 1f, 1f, 1f)
        } else {
            clearRect(0, 0, width, height, 0.1f, 0.1f, 0.1f)
            val shade = if (frame % 2 == 0L) 1f else 0f
            clearSquare(width / 2 - SQUARE / 2, height / 2 - SQUARE / 2, width, height, shade, shade, shade)
        }
        val barWidth = (((frame % 64) + 1) * width / 64).toInt()
        clearRect(0, height - BAR_HEIGHT, barWidth, BAR_HEIGHT, 0f, 1f, 0f)
        GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
    }

    private fun clearSquare(left: Int, bottom: Int, width: Int, height: Int, r: Float, g: Float, b: Float) {
        val x0 = left.coerceIn(0, width)
        val x1 = (left + SQUARE).coerceIn(0, width)
        val y0 = bottom.coerceIn(0, height)
        val y1 = (bottom + SQUARE).coerceIn(0, height)
        clearRect(x0, y0, x1 - x0, y1 - y0, r, g, b)
    }

    private fun clearRect(x: Int, y: Int, width: Int, height: Int, r: Float, g: Float, b: Float) {
        GLES20.glScissor(x, y, width, height)
        GLES20.glClearColor(r, g, b, 1f)
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
    }

    private companion object {
        const val TAG = "PresentLab"
        const val SQUARE = 400
        const val BAR_HEIGHT = 60
    }
}
