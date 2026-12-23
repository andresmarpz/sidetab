package com.andresmarpz.sidetab

import android.app.Activity
import android.graphics.PixelFormat
import android.os.Handler
import android.os.Looper
import android.util.Log
import android.view.Gravity
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.widget.FrameLayout

/**
 * The duplication self-test of spec 02 §8.1. It runs with no host connection: a canvas compositor
 * on its own SurfaceView in the regions configuration, fed synthetic REGIONs through the normal
 * `submitRegion` path, one picture per step, and one `ready` log line per step for
 * `tools/frontdup_test.py` to screencap.
 */
internal class FrontDupSelfTest(
    private val activity: Activity,
    private val layer: FrameLayout,
    private val canvasW: Int,
    private val canvasH: Int,
    private val front: Boolean,
    private val copy: String,
) {
    private val ui = Handler(Looper.getMainLooper())
    private var compositor: CanvasCompositor? = null
    private var step = 0
    private var started = false
    private var finished = false
    private var watchdog: Runnable? = null

    fun start() {
        val view = SurfaceView(activity).apply {
            holder.setFormat(PixelFormat.OPAQUE)
            holder.setFixedSize(canvasW, canvasH)
        }
        view.holder.addCallback(object : SurfaceHolder.Callback {
            override fun surfaceCreated(holder: SurfaceHolder) {
                if (started || finished) return
                started = true
                createCompositor(holder)
            }

            override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) = Unit

            override fun surfaceDestroyed(holder: SurfaceHolder) = Unit
        })
        layer.addView(
            view,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.CENTER,
            ),
        )
    }

    private fun createCompositor(holder: SurfaceHolder) {
        if (!RegionCodec.available) {
            unavailable("the region decoder library is missing")
            return
        }
        if (front && FrontBuffer.await(PROBE_WAIT_MS) != true) {
            unavailable("the front-buffer probe did not pass")
            return
        }
        val created = CanvasCompositor.create(
            output = holder.surface,
            canvasW = canvasW,
            canvasH = canvasH,
            // The regions session draws one canvas; the 2x2 grid is only the reference geometry.
            tilesX = 2,
            tilesY = 2,
            nativePresent = false,
            scaledMaxW = canvasW / 2,
            scaledMaxH = canvasH / 2,
            upscale = "linear",
            front = front,
            frontCopy = copy,
            surfaceFormat = PixelFormat.OPAQUE,
            forceFront = front,
        )
        if (created == null) {
            unavailable("the canvas compositor did not start")
            return
        }
        compositor = created
        Log.i(TAG, "FRONTDUP start canvas=${canvasW}x$canvasH front=$front copy=$copy")
        ui.postDelayed({ nextStep() }, SETTLE_MS)
    }

    private fun nextStep() {
        if (finished) return
        if (step >= FrontDupFrames.STEPS) {
            Log.i(TAG, "FRONTDUP done")
            finish()
            return
        }
        val index = step
        step++
        val compositor = compositor ?: return
        val frames = FrontDupFrames.step(index, canvasW, canvasH)
        val update = try {
            Protocol.parseRegion(
                frames.payload,
                frames.payload.size,
                canvasW,
                canvasH,
                regionMaxRawBytes(canvasW, canvasH),
            )
        } catch (t: Protocol.Malformed) {
            unavailable("step $index: ${t.message}")
            return
        }
        armWatchdog(index)
        compositor.submitRegion(update, frames.payload, System.nanoTime() / 1000L) { _, _ ->
            ui.post {
                watchdog?.let { ui.removeCallbacks(it) }
                watchdog = null
                ui.postDelayed({ ready(index) }, READY_DELAY_MS)
            }
        }
    }

    private fun ready(index: Int) {
        if (finished) return
        val compositor = compositor ?: return
        Log.i(
            TAG,
            "FRONTDUP step=$index ready front=${compositor.frontActive} copy=$copy " +
                "buffer=0x${Integer.toHexString(compositor.frontRenderBuffer)}",
        )
        ui.postDelayed({ nextStep() }, HOLD_MS)
    }

    /** A decode or copy that never calls back must not leave the script waiting forever. */
    private fun armWatchdog(index: Int) {
        watchdog?.let { ui.removeCallbacks(it) }
        val runnable = Runnable {
            watchdog = null
            Log.i(TAG, "FRONTDUP step=$index failed")
            nextStep()
        }
        watchdog = runnable
        ui.postDelayed(runnable, STEP_TIMEOUT_MS)
    }

    private fun unavailable(reason: String) {
        Log.i(TAG, "FRONTDUP unavailable $reason")
        finish()
    }

    private fun finish() {
        if (finished) return
        finished = true
        watchdog?.let { ui.removeCallbacks(it) }
        watchdog = null
        compositor?.release()
        compositor = null
        ui.postDelayed({ activity.finish() }, FINISH_DELAY_MS)
    }

    private companion object {
        const val TAG = "SidetabSelfTest"
        const val SETTLE_MS = 300L
        const val READY_DELAY_MS = 100L
        const val HOLD_MS = 1_500L
        const val STEP_TIMEOUT_MS = 3_000L
        const val FINISH_DELAY_MS = 200L
        const val PROBE_WAIT_MS = 2_000L
    }
}
