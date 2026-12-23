package com.andresmarpz.sidetab

import android.app.Activity
import android.graphics.Color
import android.graphics.PixelFormat
import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLExt
import android.opengl.EGLSurface
import android.opengl.GLES20
import android.os.Bundle
import android.util.Log
import android.view.Surface
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.LinearLayout
import android.widget.TextView
import java.util.concurrent.atomic.AtomicLong

/**
 * Debug-only screen to film time-to-light: the top half draws through the front-buffer path and
 * the bottom half through the queue path, from one 60 fps clock. Each half shows a frame counter,
 * three patches and a moving bar. The patches are white on frames 0..2 of every 60.
 *
 * The halves are stacked because the panel scans along the long side: stacked halves are lit at
 * the same moment of a scan, side-by-side halves are not.
 *
 * Start: adb shell am start -S -n com.andresmarpz.sidetab/.FilmProofActivity
 */
class FilmProofActivity : Activity() {
    private val startNs = AtomicLong(0L)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        FrontBuffer.prefetch(applicationContext)
        val frontAvailable = FrontBuffer.await(2_500L) == true
        Log.i(TAG, "FILM start frontAvailable=$frontAvailable")
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.BLACK)
        }
        for (front in booleanArrayOf(true, false)) {
            column.addView(TextView(this).apply {
                text = if (front) "FRONT" else "QUEUE"
                setTextColor(Color.WHITE)
                textSize = 18f
                gravity = android.view.Gravity.CENTER
            })
            column.addView(
                half(front, frontAvailable),
                LinearLayout.LayoutParams(LinearLayout.LayoutParams.MATCH_PARENT, 0, 1f),
            )
        }
        setContentView(column)
        hideBars()
    }

    private fun hideBars() {
        if (android.os.Build.VERSION.SDK_INT >= 30) {
            window.setDecorFitsSystemWindows(false)
            window.insetsController?.hide(WindowInsets.Type.systemBars())
            window.insetsController?.systemBarsBehavior =
                WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = View.SYSTEM_UI_FLAG_FULLSCREEN or
                View.SYSTEM_UI_FLAG_HIDE_NAVIGATION or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
        }
    }

    private fun half(front: Boolean, frontAvailable: Boolean): SurfaceView = SurfaceView(this).apply {
        holder.setFormat(PixelFormat.OPAQUE)
        holder.addCallback(object : SurfaceHolder.Callback {
            private var thread: RenderThread? = null

            override fun surfaceCreated(holder: SurfaceHolder) = Unit

            override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
                thread?.shutdown()
                thread = RenderThread(holder.surface, width, height, front, frontAvailable).also { it.start() }
            }

            override fun surfaceDestroyed(holder: SurfaceHolder) {
                thread?.shutdown()
                thread = null
            }
        })
    }

    private inner class RenderThread(
        private val surface: Surface,
        private val width: Int,
        private val height: Int,
        private val front: Boolean,
        private val frontAvailable: Boolean,
    ) : Thread(if (front) "sidetab-film-front" else "sidetab-film-queue") {
        @Volatile private var running = true
        private var display: EGLDisplay = EGL14.EGL_NO_DISPLAY
        private var context: EGLContext = EGL14.EGL_NO_CONTEXT
        private var eglSurface: EGLSurface = EGL14.EGL_NO_SURFACE
        private val side = if (front) "front" else "queue"
        private var barX = 0

        fun shutdown() {
            running = false
            join(500L)
        }

        override fun run() {
            try {
                if (!setup()) {
                    Log.w(TAG, "FILM unavailable side=$side")
                    return
                }
                startNs.compareAndSet(0L, System.nanoTime() + 120_000_000L)
                var frame = -1L
                var drawn = 0
                while (running) {
                    frame = maxOf(frame + 1, (System.nanoTime() - startNs.get()) / PERIOD_NS)
                    sleepUntil(startNs.get() + frame * PERIOD_NS)
                    // The queue path gets a new buffer each time; the front buffer keeps its pixels.
                    draw(frame, full = !front || drawn < 2)
                    if (!front) EGLExt.eglPresentationTimeANDROID(display, eglSurface, System.nanoTime())
                    EGL14.eglSwapBuffers(display, eglSurface)
                    drawn++
                    if (drawn == 3) {
                        Log.i(
                            TAG,
                            "FILM running side=$side size=${width}x$height renderBuffer=0x" +
                                Integer.toHexString(FrontBuffer.renderBuffer(display, eglSurface)),
                        )
                    }
                }
            } catch (t: Throwable) {
                Log.w(TAG, "FILM render failed side=$side: ${t.message}")
            } finally {
                releaseGl()
            }
        }

        private fun sleepUntil(target: Long) {
            while (running) {
                val left = target - System.nanoTime()
                if (left <= 0L) return
                if (left > 2_000_000L) sleep(left / 1_000_000L - 1L) else yield()
            }
        }

        private fun setup(): Boolean {
            if (front && !frontAvailable) return false
            display = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
            if (display == EGL14.EGL_NO_DISPLAY) return false
            val version = IntArray(2)
            if (!EGL14.eglInitialize(display, version, 0, version, 1)) return false
            val attribs = intArrayOf(
                EGL14.EGL_RED_SIZE, 8,
                EGL14.EGL_GREEN_SIZE, 8,
                EGL14.EGL_BLUE_SIZE, 8,
                EGL14.EGL_ALPHA_SIZE, 0,
                EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
                EGL14.EGL_SURFACE_TYPE,
                EGL14.EGL_WINDOW_BIT or (if (front) FrontBuffer.MUTABLE_RENDER_BUFFER_BIT else 0),
                EGL14.EGL_NONE,
            )
            val configs = arrayOfNulls<EGLConfig>(1)
            val count = IntArray(1)
            if (!EGL14.eglChooseConfig(display, attribs, 0, configs, 0, 1, count, 0) || count[0] < 1) return false
            val config = configs[0] ?: return false
            context = EGL14.eglCreateContext(
                display, config, EGL14.EGL_NO_CONTEXT,
                intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE), 0,
            )
            if (context == EGL14.EGL_NO_CONTEXT) return false
            eglSurface = EGL14.eglCreateWindowSurface(display, config, surface, intArrayOf(EGL14.EGL_NONE), 0)
            if (eglSurface == EGL14.EGL_NO_SURFACE) return false
            if (!EGL14.eglMakeCurrent(display, eglSurface, eglSurface, context)) return false
            EGL14.eglSwapInterval(display, 0)
            return !front || FrontBuffer.apply(display, eglSurface, true)
        }

        private fun draw(frame: Long, full: Boolean) {
            GLES20.glViewport(0, 0, width, height)
            GLES20.glDisable(GLES20.GL_SCISSOR_TEST)
            if (full) {
                GLES20.glClearColor(BACK[0], BACK[1], BACK[2], 1f)
                GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            }
            GLES20.glEnable(GLES20.GL_SCISSOR_TEST)
            drawCounter(frame % 1_000_000L)

            val patchColor = if (frame % 60L < 3L) WHITE else DARK
            val patchTop = COUNTER_TOP + DIGIT_H + 40
            val patchH = height * 45 / 100
            val patchW = width / 6
            for (i in 0 until 3) {
                rect(width * (2 * i + 1) / 6 - patchW / 2, patchTop, patchW, patchH, patchColor)
            }

            val barTop = patchTop + patchH + 30
            val next = ((frame * 10L) % width).toInt()
            if (!full) rect(barX, barTop, if (next >= barX) next - barX else BAR_W, height - barTop, BACK)
            rect(next, barTop, BAR_W, height - barTop, BAR)
            barX = next
        }

        /** Seven segments per digit, each written on or off, so no clear is needed between frames. */
        private fun drawCounter(value: Long) {
            var x = (width - DIGIT_CELL * 6) / 2
            var divisor = 100_000L
            val half = DIGIT_H / 2
            val inner = DIGIT_W - 2 * STROKE
            for (i in 0 until 6) {
                val lit = SEGMENTS[((value / divisor) % 10L).toInt()]
                divisor /= 10L
                fun segment(name: Char, dx: Int, dy: Int, w: Int, h: Int) =
                    rect(x + dx, COUNTER_TOP + dy, w, h, if (name in lit) WHITE else BACK)
                segment('a', STROKE, 0, inner, STROKE)
                segment('g', STROKE, half - STROKE / 2, inner, STROKE)
                segment('d', STROKE, DIGIT_H - STROKE, inner, STROKE)
                segment('f', 0, STROKE, STROKE, half - STROKE)
                segment('b', DIGIT_W - STROKE, STROKE, STROKE, half - STROKE)
                segment('e', 0, half, STROKE, half - STROKE)
                segment('c', DIGIT_W - STROKE, half, STROKE, half - STROKE)
                x += DIGIT_CELL
            }
        }

        private fun rect(x: Int, top: Int, w: Int, h: Int, color: FloatArray) {
            if (w <= 0 || h <= 0) return
            GLES20.glScissor(x, height - (top + h), w, h)
            GLES20.glClearColor(color[0], color[1], color[2], 1f)
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
        }

        private fun releaseGl() {
            if (display == EGL14.EGL_NO_DISPLAY) return
            // Auto-refresh stays on the window after the EGL surface goes: turn it off first.
            if (front && eglSurface != EGL14.EGL_NO_SURFACE) FrontBuffer.apply(display, eglSurface, false)
            EGL14.eglMakeCurrent(display, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
            if (eglSurface != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(display, eglSurface)
            if (context != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(display, context)
            EGL14.eglReleaseThread()
            EGL14.eglTerminate(display)
            display = EGL14.EGL_NO_DISPLAY
        }
    }

    private companion object {
        const val TAG = "SidetabFilm"
        const val PERIOD_NS = 16_666_667L
        const val COUNTER_TOP = 24
        const val DIGIT_CELL = 90
        const val DIGIT_W = 66
        const val DIGIT_H = 128
        const val STROKE = 14
        const val BAR_W = 24
        val BACK = floatArrayOf(0.015f, 0.02f, 0.03f)
        val DARK = floatArrayOf(0.08f, 0.16f, 0.30f)
        val WHITE = floatArrayOf(0.98f, 0.98f, 0.98f)
        val BAR = floatArrayOf(1f, 0.15f, 0.9f)
        val SEGMENTS = arrayOf(
            "abcdef", "bc", "abged", "abgcd", "fgbc", "afgcd", "afgecd", "abc", "abcdefg", "abfgcd",
        )
    }
}
