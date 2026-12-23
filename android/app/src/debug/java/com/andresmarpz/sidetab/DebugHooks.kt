package com.andresmarpz.sidetab

import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.graphics.Bitmap
import android.os.SystemClock
import android.view.InputDevice
import android.view.MotionEvent
import java.io.ByteArrayOutputStream

/** Test hooks for emulator/adb tooling. In debug and bench builds; src/release has a no-op twin. */
object DebugHooks {

    private fun allowed(context: Context): Boolean =
        (context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0 ||
            context.resources.getBoolean(R.bool.test_hooks)

    /** The `--es trace touch,sf,view` flags, or null when absent. Touch traces log positions. */
    fun traceFlags(context: Context, intent: Intent?): String? {
        if (!allowed(context)) return null
        return intent?.getStringExtra("trace")
    }

    /** Handles the debug extras (compose, usb, addHost, pairHost, activateHost, showStats, ...). */
    fun handleIntent(context: Context, intent: Intent?, initial: Boolean, actions: DebugActions) {
        if (!allowed(context)) return
        if (intent == null) return
        if (intent.hasExtra("compose")) actions.setComposeTiles(intent.getBooleanExtra("compose", true))
        if (intent.hasExtra("usb")) actions.setUsbEnabled(intent.getBooleanExtra("usb", true))
        if (intent.getBooleanExtra("cryptoBench", false)) {
            actions.runCryptoBench()
        }
        val added = intent.getStringExtra("addHost")?.let { value ->
            val address = if (value.contains(':')) value.substringBeforeLast(':') else value
            val port = if (value.contains(':')) {
                value.substringAfterLast(':').toIntOrNull() ?: 7878
            } else {
                7878
            }
            if (address.isBlank()) return@let null
            actions.addManualHost(address, port)
        }
        if (added != null && intent.getBooleanExtra("pairHost", false)) {
            actions.pairWhenReady(added)
        }
        intent.getStringExtra("activateHost")?.let(actions::activateHostNamed)
        if (intent.getBooleanExtra("showStats", false)) actions.toggleStats()
        if (intent.getBooleanExtra("showHosts", false)) actions.showHosts()
        if (intent.getBooleanExtra("hideHosts", false)) actions.hideHosts()
        if (intent.getBooleanExtra("switchNext", false)) actions.switchComputer(1)
        if (intent.getBooleanExtra("switchPrev", false)) actions.switchComputer(-1)
        if (intent.getBooleanExtra("pairAccept", false)) actions.answerPair(true)
        if (intent.getBooleanExtra("pairReject", false)) actions.answerPair(false)
        if (!initial && intent.getBooleanExtra("forgetFirst", false)) {
            actions.forgetFirstHost()
        }
        if (intent.getBooleanExtra("identityRepair", false)) {
            actions.repairIdentity()
        }
        when (intent.getStringExtra("testGesture")) {
            "scroll" -> twoFingerScroll(actions)
            "switchOverlay" -> actions.showSwitchOverlay(true)
            "hideSwitchOverlay" -> actions.showSwitchOverlay(false)
            "shapes" -> changeCursorShape(actions)
            "halfStream" -> actions.scaleCursorStream(2)
        }
        if (intent.getStringExtra("selftest") == "frontdup") {
            actions.runFrontDup(
                front = intent.getBooleanExtra("front", true),
                copy = intent.getStringExtra("frontcopy")?.takeIf { it == "full" || it == "damage" } ?: "damage",
            )
        }
    }

    /** The `--ez tiling` override, or null when absent. */
    fun tilingOverride(context: Context, intent: Intent?): Boolean? {
        if (!allowed(context)) return null
        return if (intent != null && intent.hasExtra("tiling")) {
            intent.getBooleanExtra("tiling", true)
        } else {
            null
        }
    }

    /** The `--ez hybrid false` switch; hybrid stays on unless the extra turns it off. */
    fun hybridAllowed(context: Context, intent: Intent?): Boolean {
        if (!allowed(context)) return true
        return intent?.getBooleanExtra("hybrid", true) ?: true
    }

    /** The `--ez regions false` switch; the region layer stays on unless the extra turns it off. */
    fun regionsAllowed(context: Context, intent: Intent?): Boolean {
        if (!allowed(context)) return true
        return intent?.getBooleanExtra("regions", true) ?: true
    }

    /** The `--ez regioncopy false` switch; COPY ops stay on unless the extra turns them off. */
    fun regionCopyAllowed(context: Context, intent: Intent?): Boolean {
        if (!allowed(context)) return true
        return intent?.getBooleanExtra("regioncopy", true) ?: true
    }

    /** The `--es upscale linear|catmull5` choice, or null when absent or unknown. */
    fun upscale(context: Context, intent: Intent?): String? {
        if (!allowed(context)) return null
        return intent?.getStringExtra("upscale")?.takeIf { it == "linear" || it == "catmull5" }
    }

    /** The `--ez front false` switch; front-buffer present stays offered unless it turns it off. */
    fun frontAllowed(context: Context, intent: Intent?): Boolean {
        if (!allowed(context)) return true
        return intent?.getBooleanExtra("front", true) ?: true
    }

    /** The `--es frontcopy damage|full` choice, or null when absent or unknown. */
    fun frontCopy(context: Context, intent: Intent?): String? {
        if (!allowed(context)) return null
        return intent?.getStringExtra("frontcopy")?.takeIf { it == "damage" || it == "full" }
    }

    /** The `--es forceTiles 2x2` grid, or null. */
    fun forcedTiles(context: Context, intent: Intent?): Pair<Int, Int>? {
        if (!allowed(context)) return null
        val value = intent?.getStringExtra("forceTiles") ?: return null
        val parts = value.lowercase().split("x")
        if (parts.size != 2) return null
        val tilesX = parts[0].toIntOrNull() ?: return null
        val tilesY = parts[1].toIntOrNull() ?: return null
        if (tilesX < 1 || tilesY < 1) return null
        return tilesX to tilesY
    }

    /** A large red pointer, then a larger blue one, to watch a shape change. */
    private fun changeCursorShape(actions: DebugActions) {
        fun png(size: Int, argb: Int): ByteArray {
            val bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
            bitmap.eraseColor(argb)
            val out = ByteArrayOutputStream()
            bitmap.compress(Bitmap.CompressFormat.PNG, 100, out)
            bitmap.recycle()
            return out.toByteArray()
        }
        val large = png(48, 0xFF20A0FF.toInt())
        actions.showCursorShape(2, 2, png(24, 0xFFFF2020.toInt()))
        actions.inputView().postDelayed({ actions.showCursorShape(6, 6, large) }, 2000L)
    }

    /** `adb input` has one pointer only, so a two-finger drag is dispatched here. */
    private fun twoFingerScroll(actions: DebugActions) {
        val view = actions.inputView()
        val w = view.width
        val h = view.height
        if (w <= 0 || h <= 0) return
        val downTime = SystemClock.uptimeMillis()
        val props = Array(2) {
            MotionEvent.PointerProperties().apply {
                id = it
                toolType = MotionEvent.TOOL_TYPE_FINGER
            }
        }
        val x0 = w * 0.35f
        val x1 = w * 0.65f
        val y0 = h * 0.45f
        val span = h * 0.2f
        fun send(action: Int, count: Int, y: Float, delayMs: Long) {
            view.postDelayed({
                val coords = Array(2) { index ->
                    MotionEvent.PointerCoords().apply {
                        x = if (index == 0) x0 else x1
                        this.y = y
                    }
                }
                val event = MotionEvent.obtain(
                    downTime, SystemClock.uptimeMillis(), action, count, props, coords,
                    0, 0, 1f, 1f, 0, 0, InputDevice.SOURCE_TOUCHSCREEN, 0,
                )
                view.dispatchTouchEvent(event)
                event.recycle()
            }, delayMs)
        }
        val second = 1 shl MotionEvent.ACTION_POINTER_INDEX_SHIFT
        send(MotionEvent.ACTION_DOWN, 1, y0, 0L)
        send(MotionEvent.ACTION_POINTER_DOWN or second, 2, y0, 40L)
        for (step in 1..8) {
            send(MotionEvent.ACTION_MOVE, 2, y0 + span * step / 8f, 40L + step * 16L)
        }
        send(MotionEvent.ACTION_POINTER_UP or second, 2, y0 + span, 220L)
        send(MotionEvent.ACTION_UP, 1, y0 + span, 240L)
    }
}
