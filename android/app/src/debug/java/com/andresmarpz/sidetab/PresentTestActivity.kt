package com.andresmarpz.sidetab

import android.app.Activity
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.PixelFormat
import android.opengl.EGL14
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLSurface
import android.opengl.GLES20
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.DisplayMetrics
import android.util.Log
import android.view.Gravity
import android.view.Surface
import android.view.SurfaceControl
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.FrameLayout
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Debug-only present-mode switch and overlay-layer measurements.
 *
 * Start: adb shell am start -S -n com.andresmarpz.sidetab/.PresentTestActivity --es mode switch
 */
class PresentTestActivity : Activity(), SurfaceHolder.Callback {
    private lateinit var root: FrameLayout
    private lateinit var video: SurfaceView
    private val ui = Handler(Looper.getMainLooper())
    private var compositor: CanvasCompositor? = null
    private var canvasW = 2400
    private var canvasH = 1600
    private var mode = "switch"
    private var running = false
    private var stage = 0
    private var currentStep = 0
    private var rotationLogged = false
    private var overlayControl: SurfaceControl? = null
    private var overlaySurface: Surface? = null
    private var overlayDisplay: EGLDisplay = EGL14.EGL_NO_DISPLAY
    private var overlayContext: EGLContext = EGL14.EGL_NO_CONTEXT
    private var overlayEglSurface: EGLSurface = EGL14.EGL_NO_SURFACE

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        mode = intent?.getStringExtra("mode") ?: "switch"
        val metrics = DisplayMetrics()
        @Suppress("DEPRECATION")
        windowManager.defaultDisplay.getRealMetrics(metrics)
        canvasW = maxOf(metrics.widthPixels, metrics.heightPixels)
        canvasH = minOf(metrics.widthPixels, metrics.heightPixels)
        @Suppress("DEPRECATION")
        window.addFlags(
            WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON or
                WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON or
                WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED,
        )
        if (android.os.Build.VERSION.SDK_INT >= 27) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        }
        root = FrameLayout(this).apply { setBackgroundColor(Color.rgb(0x18, 0x20, 0x28)) }
        setContentView(root)
        hideBars()
        FrontBuffer.prefetch(applicationContext)
        Log.i(TAG, "PT start mode=$mode canvas=${canvasW}x$canvasH")
        video = SurfaceView(this).apply {
            holder.setFormat(PixelFormat.OPAQUE)
            holder.setFixedSize(canvasW, canvasH)
            holder.addCallback(this@PresentTestActivity)
        }
        root.addView(
            video,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.CENTER,
            ),
        )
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

    override fun surfaceCreated(holder: SurfaceHolder) {
        Log.i(TAG, "PT surface created stage=$stage")
        if (running) return
        running = true
        when (mode) {
            "lifecycle" -> {
                if (stage == 0) {
                    createCompositor(front = true)?.let { startLifecycleInitial() }
                } else {
                    createCompositor(front = false)?.let { startLifecycleResumed() }
                }
            }
            "flip" -> createCompositor(front = false)?.let { flipSequence(0, 1) }
            "rotation" -> createCompositor(front = false)?.let { startRotationSequence() }
            "auto" -> createCompositor(front = true)?.let { autoSequence(1) }
            "overlay" -> createCompositor(front = false)?.let {
                applyChain(listOf(0, 1)) { startOverlayBench() }
            }
            else -> createCompositor(front = false)?.let { startSwitchSequence() }
        }
    }

    override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
        Log.i(TAG, "PT surface changed ${width}x$height")
    }

    override fun surfaceDestroyed(holder: SurfaceHolder) {
        Log.i(TAG, "PT surface destroyed")
        running = false
        stage++
        compositor?.release()
        compositor = null
    }

    override fun onNewIntent(intent: android.content.Intent?) {
        super.onNewIntent(intent)
        Log.i(TAG, "PT new intent")
    }

    override fun onPause() {
        super.onPause()
        Log.i(TAG, "PT pause")
    }

    override fun onResume() {
        super.onResume()
        hideBars()
        Log.i(TAG, "PT resume")
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        Log.i(TAG, "PT config orientation=${newConfig.orientation} size=${newConfig.screenWidthDp}x${newConfig.screenHeightDp}")
        if (mode == "rotation" && !rotationLogged) {
            rotationLogged = true
            ui.postDelayed({
                val c = compositor
                Log.i(TAG, "PT ready step=$currentStep phase=rotation-changed mode=${c?.frontStatus ?: "?"}")
            }, 350L)
        }
    }

    private fun createCompositor(front: Boolean): CanvasCompositor? {
        if (!RegionCodec.available) {
            Log.i(TAG, "PT unavailable region decoder missing")
            finish()
            return null
        }
        if (mode == "switch" || mode == "flip" || mode == "lifecycle" || front) {
            if (FrontBuffer.await(2_000L) != true) {
                Log.i(TAG, "PT unavailable front probe failed")
                finish()
                return null
            }
        }
        val created = CanvasCompositor.create(
            output = video.holder.surface,
            canvasW = canvasW,
            canvasH = canvasH,
            tilesX = 1,
            tilesY = 1,
            nativePresent = false,
            scaledMaxW = canvasW / 2,
            scaledMaxH = canvasH / 2,
            upscale = "linear",
            front = front,
            frontCopy = "damage",
            surfaceFormat = PixelFormat.OPAQUE,
            forceFront = mode != "auto" && (mode == "switch" || mode == "flip" || front),
        )
        if (created == null) {
            Log.i(TAG, "PT unavailable compositor create failed")
            finish()
            return null
        }
        compositor = created
        return created
    }

    private fun startSwitchSequence() {
        val c = compositor ?: return
        applyRegion(0) {
            ready(0, "queue-init") {
                applyRegion(1) {
                    ready(1, "queue-small") {
                        c.switchFront(true)
                        Log.i(TAG, "PT ready step=1 phase=front-switching mode=${c.frontStatus} at=${System.nanoTime()}")
                        waitUntil({ c.frontActive && c.frontRenderBuffer == EGL14.EGL_SINGLE_BUFFER }, 2_000L) {
                            ui.postDelayed({
                                ready(1, "front-switch") {
                                    applyRegion(2) {
                                        ready(2, "front-small") {
                                            c.switchFront(false)
                                            Log.i(TAG, "PT ready step=2 phase=queue-switching mode=${c.frontStatus} at=${System.nanoTime()}")
                                            waitUntil({ !c.frontActive && c.frontRenderBuffer == EGL14.EGL_BACK_BUFFER }, 2_000L) {
                                                ui.postDelayed({
                                                    ready(2, "queue-switch") {
                                                        applyRegion(3) {
                                                            ready(3, "queue-small2") {
                                                                c.switchFront(true)
                                                                Log.i(TAG, "PT ready step=3 phase=front-switching2 mode=${c.frontStatus} at=${System.nanoTime()}")
                                                                waitUntil({ c.frontActive && c.frontRenderBuffer == EGL14.EGL_SINGLE_BUFFER }, 2_000L) {
                                                                    ui.postDelayed({
                                                                        ready(3, "front-switch2") {
                                                                            applyRegion(4) {
                                                                                ready(4, "front-small2") {
                                                                                    switchCycles(SWITCH_CYCLES) {
                                                                                        ready(4, "cycled") { reconnectCheck() }
                                                                                    }
                                                                                }
                                                                            }
                                                                        }
                                                                    }, 60L)
                                                                }
                                                            }
                                                        }
                                                    }
                                                }, 60L)
                                            }
                                        }
                                    }
                                }
                            }, 60L)
                        }
                    }
                }
            }
        }
    }

    /**
     * New content before every present-mode switch, so an old buffer on screen is visible in a
     * recording: odd steps are drawn in queue mode and then switched to front, even steps are
     * drawn in front mode and then switched back.
     */
    private fun flipSequence(sweep: Int, step: Int) {
        val c = compositor ?: return
        if (step > FLIP_STEPS) {
            if (sweep + 1 < FLIP_SWEEPS) {
                flipSequence(sweep + 1, 1)
            } else {
                ready(FLIP_STEPS, "flipped") {
                    Log.i(TAG, "PT done")
                    finish()
                }
            }
            return
        }
        // The idle time before a switch matters: after idle the GPU is slow to finish the first copy.
        val idleMs = intent?.getIntExtra("idleMs", 0)?.toLong()?.takeIf { it > 0 } ?: FLIP_HOLD_MS
        fun apply(index: Int, next: () -> Unit) = applyRegion(index) { ui.postDelayed(next, idleMs) }
        fun switch(on: Boolean, next: () -> Unit) {
            c.switchFront(on)
            val buffer = if (on) EGL14.EGL_SINGLE_BUFFER else EGL14.EGL_BACK_BUFFER
            waitUntil({ c.frontActive == on && c.frontRenderBuffer == buffer }, 2_000L) {
                ui.postDelayed(next, FLIP_HOLD_MS)
            }
        }
        val start = { next: () -> Unit -> if (step == 1) apply(0, next) else next() }
        start {
            apply(step) {
                switch(true) {
                    apply(step + 1) {
                        switch(false) { flipSequence(sweep, step + 2) }
                    }
                }
            }
        }
    }

    /**
     * The real switching rule, with no forced switch: two small updates must reach front, and a
     * full-canvas one must go back to queue and show the right picture.
     */
    private fun autoSequence(round: Int) {
        if (round > AUTO_ROUNDS) {
            Log.i(TAG, "PT done")
            finish()
            return
        }
        applyRegion(0) {
            ready(0, "auto-large$round") {
                applyChain(listOf(1, 2)) {
                    ui.postDelayed({ ready(2, "auto-front$round") { autoSequence(round + 1) } }, FLIP_HOLD_MS)
                }
            }
        }
    }

    private fun switchCycles(left: Int, next: () -> Unit) {
        val c = compositor ?: return
        if (left == 0) {
            next()
            return
        }
        c.switchFront(false)
        waitUntil({ !c.frontActive && c.frontRenderBuffer == EGL14.EGL_BACK_BUFFER }, 2_000L) {
            ui.postDelayed({
                c.switchFront(true)
                waitUntil({ c.frontActive && c.frontRenderBuffer == EGL14.EGL_SINGLE_BUFFER }, 2_000L) {
                    ui.postDelayed({ switchCycles(left - 1, next) }, 50L)
                }
            }, 50L)
        }
    }

    private fun applyChain(steps: List<Int>, next: () -> Unit) {
        fun go(index: Int) {
            if (index >= steps.size) {
                next()
                return
            }
            applyRegion(steps[index]) { go(index + 1) }
        }
        go(0)
    }

    private fun startLifecycleInitial() {
        applyChain(listOf(0, 1, 2, 3)) {
            currentStep = 3
            ready(3, "lifecycle-start") { }
        }
    }

    private fun startLifecycleResumed() {
        applyChain(listOf(0, 1)) {
            currentStep = 1
            ready(1, "lifecycle-resumed") {
                Log.i(TAG, "PT done")
                ui.postDelayed({ finish() }, 500L)
            }
        }
    }

    private fun startRotationSequence() {
        applyChain(listOf(0, 1, 2)) {
            currentStep = 2
            ready(2, "rotation-start") { }
        }
    }

    private fun reconnectCheck() {
        val old = compositor
        compositor = null
        old?.release()
        Log.i(TAG, "PT released front compositor")
        ui.postDelayed({
            val c = createCompositor(front = false) ?: return@postDelayed
            applyRegion(0) {
                applyRegion(1) {
                    ready(1, "reconnect-queue") {
                        Log.i(TAG, "PT done")
                        ui.postDelayed({ finish() }, 400L)
                    }
                }
            }
        }, 400L)
    }

    private fun applyRegion(stepIndex: Int, next: () -> Unit) {
        val c = compositor ?: return
        val frame = FrontDupFrames.step(stepIndex, canvasW, canvasH)
        val update = try {
            Protocol.parseRegion(
                frame.payload,
                frame.payload.size,
                canvasW,
                canvasH,
                regionMaxRawBytes(canvasW, canvasH),
            )
        } catch (t: Protocol.Malformed) {
            Log.i(TAG, "PT bad region step=$stepIndex ${t.message}")
            finish()
            return
        }
        c.submitRegion(update, frame.payload, System.nanoTime() / 1_000L) { _, _ ->
            ui.post { next() }
        }
    }

    private fun ready(step: Int, phase: String, next: () -> Unit) {
        val c = compositor
        currentStep = step
        Log.i(TAG, "PT ready step=$step phase=$phase mode=${c?.frontStatus ?: "?"}")
        ui.postDelayed({ next() }, HOLD_MS)
    }

    private fun waitUntil(condition: () -> Boolean, timeoutMs: Long, next: () -> Unit) {
        val deadline = System.nanoTime() + timeoutMs * 1_000_000L
        fun poll() {
            if (condition()) {
                next()
            } else if (System.nanoTime() >= deadline) {
                Log.i(TAG, "PT timeout waiting for mode")
                next()
            } else {
                ui.postDelayed({ poll() }, 4L)
            }
        }
        ui.post { poll() }
    }

    // --- design (b) prototype: small front-buffered SurfaceControl layer over the queued picture ---

    private fun startOverlayBench() {
        try {
            val size = OVERLAY_SIZE
            var x = (canvasW - size) / 2f
            val y = (canvasH - size) / 2f
            val built = SurfaceControl.Builder()
                .setName("SidetabPresentOverlay")
                .setParent(video.surfaceControl)
                .setBufferSize(size, size)
                .setFormat(PixelFormat.TRANSLUCENT)
                .setOpaque(false)
                .build()
            SurfaceControl.Transaction()
                .setPosition(built, x, y)
                .setLayer(built, 100)
                .setVisibility(built, false)
                .apply()
            val surface = Surface(built)
            overlayControl = built
            overlaySurface = surface
            if (!setupOverlayEgl(surface, size)) {
                Log.i(TAG, "PT overlay unavailable EGL failed")
                finish()
                return
            }
            val executor = Executors.newSingleThreadExecutor()

            fun commit(label: String, change: (SurfaceControl.Transaction) -> Unit, after: () -> Unit) {
                val startNs = System.nanoTime()
                val tx = SurfaceControl.Transaction()
                change(tx)
                tx.addTransactionCommittedListener(executor, SurfaceControl.TransactionCommittedListener {
                    val dtUs = (System.nanoTime() - startNs) / 1_000L
                    Log.i(TAG, "PT overlay $label commitUs=$dtUs")
                    ui.postDelayed(after, 37L)
                })
                tx.apply()
            }

            fun moves(left: Int, after: () -> Unit) {
                if (left == 0) {
                    after()
                    return
                }
                x += if (left % 2 == 0) 64f else -64f
                commit("move", { it.setPosition(built, x, y) }) { moves(left - 1, after) }
            }

            fun cycles(left: Int, after: () -> Unit) {
                if (left == 0) {
                    after()
                    return
                }
                commit("hide", { it.setVisibility(built, false) }) {
                    commit("show", { it.setVisibility(built, true) }) { cycles(left - 1, after) }
                }
            }

            fun draws(left: Int, after: () -> Unit) {
                if (left == 0) {
                    after()
                    return
                }
                Log.i(TAG, "PT overlay drawUs=${drawOverlay(size)}")
                ui.postDelayed({ draws(left - 1, after) }, 37L)
            }

            commit("first-show", { it.setVisibility(built, true) }) {
                draws(1) {
                    Log.i(TAG, "PT ready overlay-shown")
                    ui.postDelayed({
                        draws(20) {
                            moves(20) {
                                cycles(20) {
                                    executor.shutdown()
                                    cleanupOverlay()
                                    Log.i(TAG, "PT done")
                                    finish()
                                }
                            }
                        }
                    }, HOLD_MS)
                }
            }
        } catch (t: Throwable) {
            Log.i(TAG, "PT overlay unavailable ${t.javaClass.simpleName} ${t.message}")
            finish()
        }
    }

    private fun drawOverlay(size: Int): Long {
        val startNs = System.nanoTime()
        GLES20.glViewport(0, 0, size, size)
        GLES20.glClearColor(0.95f, 0.25f, 0.2f, 1f)
        GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
        GLES20.glFinish()
        return (System.nanoTime() - startNs) / 1_000L
    }

    private fun setupOverlayEgl(surface: Surface, size: Int): Boolean {
        overlayDisplay = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        if (overlayDisplay == EGL14.EGL_NO_DISPLAY) return false
        val version = IntArray(2)
        if (!EGL14.eglInitialize(overlayDisplay, version, 0, version, 1)) return false
        val attribs = intArrayOf(
            EGL14.EGL_RED_SIZE, 8,
            EGL14.EGL_GREEN_SIZE, 8,
            EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_ALPHA_SIZE, 8,
            EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
            EGL14.EGL_SURFACE_TYPE, EGL14.EGL_WINDOW_BIT or FrontBuffer.MUTABLE_RENDER_BUFFER_BIT,
            EGL14.EGL_NONE,
        )
        val configs = arrayOfNulls<EGLConfig>(1)
        val count = IntArray(1)
        if (!EGL14.eglChooseConfig(overlayDisplay, attribs, 0, configs, 0, 1, count, 0) || count[0] < 1) return false
        val config = configs[0] ?: return false
        overlayContext = EGL14.eglCreateContext(
            overlayDisplay,
            config,
            EGL14.EGL_NO_CONTEXT,
            intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE),
            0,
        )
        if (overlayContext == EGL14.EGL_NO_CONTEXT) return false
        overlayEglSurface = EGL14.eglCreateWindowSurface(overlayDisplay, config, surface, intArrayOf(EGL14.EGL_NONE), 0)
        if (overlayEglSurface == EGL14.EGL_NO_SURFACE) return false
        if (!EGL14.eglMakeCurrent(overlayDisplay, overlayEglSurface, overlayEglSurface, overlayContext)) return false
        EGL14.eglSwapInterval(overlayDisplay, 0)
        val applied = FrontBuffer.apply(overlayDisplay, overlayEglSurface, true)
        // The render-buffer switch takes effect at the first swap.
        drawOverlay(size)
        EGL14.eglSwapBuffers(overlayDisplay, overlayEglSurface)
        GLES20.glFinish()
        Log.i(
            TAG,
            "PT overlay front applied=$applied renderBuffer=0x" +
                Integer.toHexString(FrontBuffer.renderBuffer(overlayDisplay, overlayEglSurface)),
        )
        return true
    }

    private fun cleanupOverlay() {
        overlayControl?.let { ctl ->
            try {
                val tx = SurfaceControl.Transaction()
                tx.setVisibility(ctl, false)
                tx.apply()
            } catch (_: Throwable) {
            }
        }
        overlaySurface?.release()
        overlaySurface = null
        if (overlayDisplay != EGL14.EGL_NO_DISPLAY) {
            if (overlayEglSurface != EGL14.EGL_NO_SURFACE) {
                EGL14.eglMakeCurrent(overlayDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
                EGL14.eglDestroySurface(overlayDisplay, overlayEglSurface)
            }
            if (overlayContext != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(overlayDisplay, overlayContext)
            EGL14.eglReleaseThread()
            EGL14.eglTerminate(overlayDisplay)
        }
        overlayEglSurface = EGL14.EGL_NO_SURFACE
        overlayContext = EGL14.EGL_NO_CONTEXT
        overlayDisplay = EGL14.EGL_NO_DISPLAY
        overlayControl?.release()
        overlayControl = null
    }

    override fun onDestroy() {
        compositor?.release()
        compositor = null
        if (overlayControl != null) cleanupOverlay()
        super.onDestroy()
    }

    private companion object {
        const val TAG = "SidetabPresentTest"
        const val HOLD_MS = 1_500L
        const val SWITCH_CYCLES = 20
        const val FLIP_STEPS = 12
        const val FLIP_SWEEPS = 2
        const val FLIP_HOLD_MS = 150L
        const val AUTO_ROUNDS = 3
        const val OVERLAY_SIZE = 256
    }
}
