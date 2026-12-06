package com.andresmarpz.sidetab.presentlab

import android.app.Activity
import android.os.Bundle
import android.util.Log
import android.view.MotionEvent
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import java.util.concurrent.locks.LockSupport
import kotlin.random.Random

class MainActivity : Activity(), SurfaceHolder.Callback, View.OnTouchListener {

    private lateinit var surfaceView: SurfaceView
    private lateinit var renderThread: RenderThread
    private var mode = "double"
    private var trigger = "timer"
    private var timerThread: Thread? = null
    private var timerRunning = false

    @Suppress("DEPRECATION")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        mode = intent.getStringExtra("mode") ?: "double"
        trigger = intent.getStringExtra("trigger") ?: "timer"

        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        window.setDecorFitsSystemWindows(false)
        preferFastestDisplayMode()

        surfaceView = SurfaceView(this)
        surfaceView.holder.addCallback(this)
        if (trigger == "touch") {
            surfaceView.setOnTouchListener(this)
        }
        setContentView(surfaceView)
        window.insetsController?.apply {
            hide(WindowInsets.Type.systemBars())
            systemBarsBehavior = WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        }
        Log.i(TAG, "starting mode=$mode trigger=$trigger")
    }

    private fun preferFastestDisplayMode() {
        val display = display
        val current = display.mode
        val best = display.supportedModes
            .filter { it.physicalWidth == current.physicalWidth && it.physicalHeight == current.physicalHeight }
            .maxByOrNull { it.refreshRate }
            ?: return
        window.attributes = window.attributes.apply { preferredDisplayModeId = best.modeId }
        Log.i(TAG, "preferred display mode ${best.modeId} at ${best.refreshRate} Hz, ${best.physicalWidth}x${best.physicalHeight}")
    }

    override fun surfaceCreated(holder: SurfaceHolder) {
        renderThread = RenderThread(holder.surface, mode, trigger, refreshRate = { display.refreshRate })
        renderThread.start()
        if (trigger == "timer" && mode != "upload") {
            startTimer()
        }
    }

    override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
        Log.i(TAG, "surface ${width}x$height format=$format")
    }

    override fun surfaceDestroyed(holder: SurfaceHolder) {
        stopTimer()
        renderThread.shutdown()
        renderThread.join(3_000)
        if (renderThread.isAlive) {
            Log.w(TAG, "render thread still busy at surface destroy")
        }
    }

    private fun startTimer() {
        timerRunning = true
        val thread = Thread({
            val random = Random(System.nanoTime())
            var nominal = System.nanoTime()
            while (timerRunning) {
                nominal += FRAME_NANOS
                sleepUntil(nominal + random.nextLong(2_000_000L))
                if (timerRunning) {
                    renderThread.signal()
                }
            }
        }, "present-timer")
        timerThread = thread
        thread.start()
    }

    private fun sleepUntil(deadline: Long) {
        while (timerRunning) {
            val remaining = deadline - System.nanoTime()
            if (remaining <= 0) {
                return
            }
            LockSupport.parkNanos(remaining)
        }
    }

    private fun stopTimer() {
        timerRunning = false
        timerThread?.interrupt()
        timerThread = null
    }

    override fun onTouch(view: View, event: MotionEvent): Boolean {
        if (!::renderThread.isInitialized) {
            return true
        }
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                view.requestUnbufferedDispatch(event)
                renderThread.signal(event.x, event.y)
            }
            MotionEvent.ACTION_MOVE -> renderThread.signal(event.x, event.y)
        }
        return true
    }

    private companion object {
        const val TAG = "PresentLab"
        const val FRAME_NANOS = 16_667_000L
    }
}
