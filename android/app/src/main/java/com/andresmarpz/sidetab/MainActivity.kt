package com.andresmarpz.sidetab

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.util.DisplayMetrics
import android.util.TypedValue
import android.view.Display
import android.view.Gravity
import android.view.Surface
import android.view.SurfaceHolder
import android.view.SurfaceView
import android.view.View
import android.view.WindowInsets
import android.view.WindowInsetsController
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import java.util.Locale
import kotlin.math.abs
import kotlin.math.roundToInt

class MainActivity : Activity(), ConnectionManager.Listener {

    private lateinit var root: FrameLayout
    private lateinit var surfaceView: SurfaceView
    private lateinit var statusPanel: LinearLayout
    private lateinit var statusTitle: TextView
    private lateinit var statusDetail: TextView
    private lateinit var statsText: TextView

    private var manager: ConnectionManager? = null
    private var decoder: VideoDecoder? = null
    private var touch: TouchInput? = null
    private var caps: DecoderProfile? = null
    private var lastConfig: VideoConfig? = null
    private var surfaceReady = false
    private var session = false
    private var statsVisible = false
    private var statusGeneration = 0
    private var lastBackPress = 0L
    private var backPressUntil = 0L
    private var pendingTitle = ""
    private var pendingDetail = ""
    private var pendingFade = false

    private val ui = Handler(Looper.getMainLooper())

    private val statsTick = object : Runnable {
        override fun run() {
            refreshStats()
            ui.postDelayed(this, 1000)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            window.attributes = window.attributes.apply {
                layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
            }
        }
        hideSystemBars()
        buildUi()
        hideSystemBars()

        manager = ConnectionManager(this, this)
        touch = TouchInput(
            send = { manager?.send(it) },
            onThreeFingerTap = { toggleStats() },
        )
        surfaceView.setOnTouchListener(touch)
        surfaceView.holder.addCallback(object : SurfaceHolder.Callback {
            override fun surfaceCreated(holder: SurfaceHolder) {
                surfaceReady = true
                startSession()
            }

            override fun surfaceChanged(holder: SurfaceHolder, format: Int, width: Int, height: Int) {
                lastConfig?.let { applyVideoLayout(it) }
            }

            override fun surfaceDestroyed(holder: SurfaceHolder) {
                surfaceReady = false
                stopSession()
            }
        })
        ui.postDelayed(statsTick, 1000)
        maybeRequestBatteryExemption()
    }

    override fun onStart() {
        super.onStart()
        if (surfaceReady) startSession()
    }

    override fun onResume() {
        super.onResume()
        hideSystemBars()
    }

    override fun onStop() {
        super.onStop()
        stopSession()
    }

    override fun onDestroy() {
        ui.removeCallbacks(statsTick)
        stopSession()
        super.onDestroy()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) hideSystemBars()
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        hideSystemBars()
        lastConfig?.let { applyVideoLayout(it) }
    }

    @Suppress("DEPRECATION")
    override fun onBackPressed() {
        val now = SystemClock.uptimeMillis()
        if (now - lastBackPress < 2000) {
            finish()
            return
        }
        lastBackPress = now
        backPressUntil = now + 2200
        setStatus("Press back again to close", "", false)
        ui.postDelayed({
            if (SystemClock.uptimeMillis() >= backPressUntil) {
                setStatus(pendingTitle, pendingDetail, pendingFade)
            }
        }, 2250)
    }

    // --- session ---

    private fun startSession() {
        val info = deviceInfo()
        if (!session) {
            session = true
            manager?.start(info)
        }
        if (decoder != null) return
        val surface = surfaceView.holder.surface
        if (surface != null && surface.isValid) {
            val created = VideoDecoder(
                surface = surface,
                decoderName = info.decoder?.name,
                vendorKeys = info.decoder?.vendorKeys == true,
            ) { manager?.send(Protocol.keyframeRequest()) }
            lastConfig?.let { created.onConfig(it) }
            decoder = created
            manager?.setSink(created)
        }
    }

    private fun stopSession() {
        if (!session) {
            manager?.setSink(null)
            return
        }
        session = false
        manager?.setSink(null)
        manager?.stop()
        decoder?.release()
        decoder = null
    }

    private fun deviceInfo(): DeviceInfo {
        val display = currentDisplay()
        val mode = display?.mode
        var width: Int
        var height: Int
        if (mode != null) {
            width = mode.physicalWidth
            height = mode.physicalHeight
        } else {
            val metrics = DisplayMetrics()
            @Suppress("DEPRECATION")
            windowManager.defaultDisplay.getRealMetrics(metrics)
            width = metrics.widthPixels
            height = metrics.heightPixels
        }
        if (width < height) {
            val swap = width
            width = height
            height = swap
        }
        val panelFps = display?.supportedModes
            ?.maxOfOrNull { it.refreshRate }
            ?.roundToInt()
            ?.coerceAtLeast(30)
            ?: 60
        val density = resources.displayMetrics.densityDpi
        val name = "${Build.MANUFACTURER} ${Build.MODEL}".replaceFirstChar { it.uppercase() }
        val profile = caps ?: DecoderCaps.probe(width, height, panelFps).also { caps = it }
        return DeviceInfo(name, width, height, density, panelFps, profile)
    }

    private fun currentDisplay(): Display? =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            display
        } else {
            @Suppress("DEPRECATION")
            windowManager.defaultDisplay
        }

    // --- video layout ---

    private fun applyVideoLayout(config: VideoConfig) {
        val viewWidth = root.width
        val viewHeight = root.height
        if (viewWidth <= 0 || viewHeight <= 0) return
        val viewAspect = viewWidth.toDouble() / viewHeight
        val videoAspect = config.widthPx.toDouble() / config.heightPx
        val sameAspect = abs(viewAspect - videoAspect) <= viewAspect * 0.005
        val params = surfaceView.layoutParams
        if (sameAspect) {
            if (params.width != FrameLayout.LayoutParams.MATCH_PARENT ||
                params.height != FrameLayout.LayoutParams.MATCH_PARENT
            ) {
                surfaceView.layoutParams = FrameLayout.LayoutParams(
                    FrameLayout.LayoutParams.MATCH_PARENT,
                    FrameLayout.LayoutParams.MATCH_PARENT,
                    Gravity.CENTER,
                )
            }
        } else {
            val scale = minOf(
                viewWidth.toFloat() / config.widthPx,
                viewHeight.toFloat() / config.heightPx,
            )
            val layoutWidth = (config.widthPx * scale).roundToInt().coerceAtLeast(1)
            val layoutHeight = (config.heightPx * scale).roundToInt().coerceAtLeast(1)
            if (params.width != layoutWidth || params.height != layoutHeight) {
                surfaceView.layoutParams = FrameLayout.LayoutParams(
                    layoutWidth,
                    layoutHeight,
                    Gravity.CENTER,
                )
            }
        }
        val holder = surfaceView.holder
        val frame = holder.surfaceFrame
        if (frame.width() != config.widthPx || frame.height() != config.heightPx) {
            @Suppress("DEPRECATION")
            holder.setFixedSize(config.widthPx, config.heightPx)
        }
    }

    private fun applyRefreshRate(fps: Int) {
        val display = currentDisplay() ?: return
        val current = display.mode ?: return
        val modes = display.supportedModes.filter {
            it.physicalWidth == current.physicalWidth &&
                it.physicalHeight == current.physicalHeight
        }
        val target = pickDisplayMode(modes, fps.coerceAtLeast(30)) ?: return
        val attributes = window.attributes
        if (attributes.preferredDisplayModeId != target.modeId) {
            attributes.preferredDisplayModeId = target.modeId
            window.attributes = attributes
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            surfaceView.holder.surface?.setFrameRate(
                fps.toFloat(),
                Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE,
            )
        }
    }

    /** Smallest mode whose refresh rate is a whole multiple of the stream rate. */
    private fun pickDisplayMode(modes: List<Display.Mode>, fps: Int): Display.Mode? {
        if (modes.isEmpty()) return null
        val multiples = modes.filter { mode ->
            val ratio = mode.refreshRate / fps
            mode.refreshRate >= fps - 0.5 && abs(ratio - ratio.roundToInt()) <= 0.02 * ratio
        }
        if (multiples.isNotEmpty()) return multiples.minBy { it.refreshRate }
        val faster = modes.filter { it.refreshRate >= fps - 0.5 }
        if (faster.isNotEmpty()) return faster.minBy { it.refreshRate }
        return modes.maxBy { it.refreshRate }
    }

    // --- ConnectionManager.Listener ---

    override fun onStatus(title: String, subtitle: String, fade: Boolean) {
        pendingTitle = title
        pendingDetail = subtitle
        pendingFade = fade
        if (SystemClock.uptimeMillis() < backPressUntil) return
        setStatus(title, subtitle, fade)
    }

    override fun onConfig(config: VideoConfig) {
        lastConfig = config
        touch?.setVideoSize(config.widthPx, config.heightPx)
        decoder?.onConfig(config)
        applyVideoLayout(config)
        applyRefreshRate(config.fps)
    }

    private fun setStatus(title: String, subtitle: String, fade: Boolean) {
        statusGeneration++
        val generation = statusGeneration
        statusPanel.animate().cancel()
        statusPanel.alpha = 1f
        statusPanel.visibility = View.VISIBLE
        statusTitle.text = title
        statusDetail.text = subtitle
        statusDetail.visibility = if (subtitle.isEmpty()) View.GONE else View.VISIBLE
        if (fade) {
            ui.postDelayed({
                if (generation != statusGeneration) return@postDelayed
                statusPanel.animate()
                    .alpha(0f)
                    .setDuration(400)
                    .withEndAction {
                        if (generation == statusGeneration) statusPanel.visibility = View.GONE
                    }
                    .start()
            }, 1200)
        }
    }

    // --- stats overlay ---

    private fun toggleStats() {
        statsVisible = !statsVisible
        statsText.visibility = if (statsVisible) View.VISIBLE else View.GONE
        refreshStats()
    }

    private fun refreshStats() {
        if (!statsVisible) return
        val stats = manager?.takeStats()
        decoder?.takeDecodedCount()
        val queue = decoder?.inFlight ?: 0
        val dropped = decoder?.dropped ?: 0
        val rtt = stats?.rttMs ?: -1.0
        val rttText = if (rtt < 0) "rtt —" else String.format(Locale.US, "rtt %.0f ms", rtt)
        val config = lastConfig
        val modeText = if (config == null) {
            "no stream"
        } else {
            "${config.widthPx}x${config.heightPx} @ ${config.fps}"
        }
        val decoderText = decoder?.activeName ?: caps?.name ?: "no decoder"
        val latency = decoder?.averageDecodeMs ?: -1.0
        val latencyText = if (latency < 0) {
            "decode —"
        } else {
            String.format(Locale.US, "decode %.1f ms", latency)
        }
        statsText.text = String.format(
            Locale.US,
            "fps %.0f · %.1f Mbps · %s · queue %d · drop %d\n%s · %s\n%s",
            stats?.fps ?: 0.0,
            stats?.mbps ?: 0.0,
            rttText,
            queue,
            dropped,
            modeText,
            decoderText,
            latencyText,
        )
    }

    // --- UI ---

    private fun buildUi() {
        root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }

        surfaceView = SurfaceView(this).apply {
            holder.setFormat(android.graphics.PixelFormat.OPAQUE)
            isFocusable = true
        }
        root.addView(
            surfaceView,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT,
                Gravity.CENTER,
            ),
        )

        statusTitle = TextView(this).apply {
            setTextColor(Color.WHITE)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 26f)
            gravity = Gravity.CENTER
        }
        statusDetail = TextView(this).apply {
            setTextColor(0xB3FFFFFF.toInt())
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            gravity = Gravity.CENTER
            setPadding(0, dp(6), 0, 0)
        }
        statusPanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(dp(28), dp(20), dp(28), dp(20))
            background = GradientDrawable().apply {
                setColor(0xC0000000.toInt())
                cornerRadius = dp(18).toFloat()
            }
            addView(statusTitle)
            addView(statusDetail)
            visibility = View.GONE
        }
        root.addView(
            statusPanel,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.CENTER,
            ),
        )

        statusDetail.visibility = View.GONE

        statsText = TextView(this).apply {
            setTextColor(0xCCFFFFFF.toInt())
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 12f)
            typeface = android.graphics.Typeface.MONOSPACE
            setBackgroundColor(0x66000000)
            setPadding(dp(10), dp(6), dp(10), dp(6))
            visibility = View.GONE
        }
        root.addView(
            statsText,
            FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.WRAP_CONTENT,
                FrameLayout.LayoutParams.WRAP_CONTENT,
                Gravity.TOP or Gravity.START,
            ).apply {
                setMargins(dp(12), dp(12), 0, 0)
            },
        )

        setContentView(root)
        setStatus("Looking for your Mac…", "Open Sidetab on your Mac, or plug in the USB cable", false)
    }

    private fun hideSystemBars() {
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            @Suppress("DEPRECATION")
            window.setDecorFitsSystemWindows(false)
            val controller = window.decorView.windowInsetsController ?: return
            controller.hide(WindowInsets.Type.systemBars())
            controller.systemBarsBehavior =
                WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        } else {
            @Suppress("DEPRECATION")
            window.decorView.systemUiVisibility = (
                View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                    or View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                    or View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                    or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                    or View.SYSTEM_UI_FLAG_FULLSCREEN
                    or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                )
        }
    }

    private fun maybeRequestBatteryExemption() {
        val prefs = getSharedPreferences("sidetab", MODE_PRIVATE)
        if (prefs.getBoolean(PREF_BATTERY_ASKED, false)) return
        prefs.edit().putBoolean(PREF_BATTERY_ASKED, true).apply()
        val power = getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
        if (power.isIgnoringBatteryOptimizations(packageName)) return
        val intent = Intent(
            Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
            Uri.parse("package:$packageName"),
        )
        try {
            startActivity(intent)
        } catch (_: ActivityNotFoundException) {
        }
    }

    private fun dp(value: Int): Int =
        (value * resources.displayMetrics.density).toInt()

    private companion object {
        const val PREF_BATTERY_ASKED = "batteryAsked"
    }
}
